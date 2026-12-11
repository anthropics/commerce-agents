# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

"""Which read the shopping grounding rules pin a turn to, under the default lexicons."""

import pytest

from commerce_common.grounding import first_forced_tool
from shopping_agent import Product, ShoppingAgentConfig, ShoppingSessionState
from shopping_agent.grounding import GROUNDING_RULES

MODEL = "claude-sonnet-5"  # the rules stay off on the models that refuse a forced call
CATALOG_RULE = next(rule for rule in GROUNDING_RULES if rule.name == "catalog")


def forced(text: str, config: ShoppingAgentConfig | None = None, state=None) -> str | None:
    return first_forced_tool(
        GROUNDING_RULES,
        config or ShoppingAgentConfig(model=MODEL),
        text,
        state or ShoppingSessionState(),
    )


def grounded_ids(text: str, seen: tuple[str, ...] = ()) -> list[str]:
    """The product ids the catalog rule asks to read, in order, given ids already seen."""
    state = ShoppingSessionState()
    state.remember_products([Product(product_id=pid, title="Item", price=1.0) for pid in seen])
    config = ShoppingAgentConfig(model=MODEL)
    return [args["product_id"] for args in CATALOG_RULE.inputs(config, text, state)]


@pytest.mark.parametrize(
    ("text", "tool"),
    [
        ("How do returns work for opened items?", "search_policies"),
        ("Is there a restocking fee if I send the blender back?", "search_policies"),
        ("Where's my order?", "get_orders"),
        ("Just cancel the dog bed order, I'm done waiting.", "get_orders"),
        ("Add AR-1602 to my cart.", "get_product_details"),
        ("is AL-STAY-101 available in June?", "get_product_details"),
        ("transfer AT-TIX-104-GAF to my sister", "get_product_details"),
    ],
)
def test_terms_questions_order_asks_and_unseen_ids_each_force_their_read(text, tool):
    assert forced(text) == tool


@pytest.mark.parametrize(
    "text",
    [
        "show me lightweight tents under $200",
        "let's return to the tent options",  # a policy term without a question cue
        "add two of the camp mugs to my cart",
    ],
)
def test_shopping_turns_are_not_pinned(text):
    assert forced(text) is None


def test_five_digit_order_ids_are_not_product_ids():
    orders_off = ShoppingAgentConfig(model=MODEL, order_grounding_gate=False)
    assert forced("What's the status of order AR-78214?", orders_off) is None


def test_precedence_runs_terms_then_orders_then_catalog():
    assert forced("Can I return my order?") == "search_policies"
    assert forced("What's the status of my order for AR-1602?") == "get_orders"


def test_an_id_the_session_already_saw_is_not_re_read():
    state = ShoppingSessionState()
    state.remember_products([Product(product_id="AR-1602", title="Lantern", price=39.0)])
    assert forced("add ar-1602 to my cart", state=state) is None
    assert forced("add AR-1603 to my cart", state=state) == "get_product_details"


def test_every_unseen_id_in_the_message_is_read_in_mention_order():
    text = "Is AR-1001 quieter than AR-1014?"
    assert grounded_ids(text) == ["AR-1001", "AR-1014"]
    # A seen id ahead of an unseen one does not stop the read of the unseen one.
    assert grounded_ids(text, seen=("AR-1001",)) == ["AR-1014"]
    assert grounded_ids(text, seen=("ar-1001", "AR-1014")) == []


def test_a_code_beside_a_seen_id_is_not_read_as_a_product():
    assert grounded_ids("add AR-1001, my code is SV-2024", seen=("AR-1001",)) == []
    assert grounded_ids("AR-1001 or AB-2000?", seen=("AR-1001", "AB-1000")) == ["AB-2000"]
    assert grounded_ids("do you carry AB-2000?", seen=("AR-1001",)) == ["AB-2000"]


def test_a_full_id_is_read_once_and_a_repeat_in_other_letter_case_is_skipped():
    # The short pattern finds PLAN-101 inside AM-PLAN-101; the full id is the one read.
    assert grounded_ids("switch me to AM-PLAN-101") == ["AM-PLAN-101"]
    assert grounded_ids("is AR-1602 the same as ar-1602?") == ["AR-1602"]


def test_a_full_id_is_read_ahead_of_shorter_tokens_when_they_pass_the_cap():
    text = "Is it USB-3000, ISO-9001 or RJ-450 rated? I mean AB-LMP-3300."
    assert grounded_ids(text) == ["USB-3000", "ISO-9001", "AB-LMP-3300"]


def test_ids_past_the_cap_are_left_for_the_model_to_read():
    cap = ShoppingAgentConfig().max_grounded_product_ids
    ids = [f"AR-{1001 + n}" for n in range(cap + 2)]
    assert grounded_ids("compare " + ", ".join(ids)) == ids[:cap]


@pytest.mark.parametrize(
    ("setting", "text"),
    [
        ("policy_grounding_gate", "How do returns work?"),
        ("order_grounding_gate", "Where's my order?"),
        ("catalog_grounding_gate", "Add AR-1602 to my cart."),
    ],
)
def test_each_rule_has_a_config_switch(setting, text):
    assert forced(text) is not None
    assert forced(text, ShoppingAgentConfig(model=MODEL, **{setting: False})) is None


def test_a_deployment_extends_the_terms_lexicon():
    text = "how do data overage charges work on my plan?"
    assert forced(text) is None
    extended = ShoppingAgentConfig(
        model=MODEL, policy_intent_terms=(*ShoppingAgentConfig().policy_intent_terms, "overage")
    )
    assert forced(text, extended) == "search_policies"
