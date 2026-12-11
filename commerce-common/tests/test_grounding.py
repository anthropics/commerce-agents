# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

"""The matching behind the grounding rules, over stand-in lexicons."""

import pytest

from commerce_common.grounding import (
    GroundingRule,
    find_tokens,
    first_forced_tool,
    matches_terms_and_cues,
)

TERMS = ("returns", "fee", "terms")
CUES = ("?", "how", "tell me")
PATTERNS = (r"\bSKU-\d{3}\b", r"\bSKU-[A-Z]{2,4}-\d{3}(?:-[A-Z]{2})?\b")


@pytest.mark.parametrize(
    ("text", "fires"),
    [
        ("how do returns work", True),
        ("fee?", True),
        ("returns", False),  # a term without a cue
        ("how are you", False),  # a cue without a term
        ("how does this coffee taste", False),  # "fee" only inside a word
        ("what determines the price?", False),  # "terms" only inside a word
        ("", False),
    ],
)
def test_a_whole_word_term_and_a_cue_must_both_appear(text, fires):
    assert matches_terms_and_cues(text, TERMS, CUES) is fires


def test_an_empty_lexicon_never_fires():
    assert not matches_terms_and_cues("how do returns work?", (), CUES)
    assert not matches_terms_and_cues("how do returns work?", TERMS, ())


@pytest.mark.parametrize(
    ("text", "fires"),
    [
        ("take it from $29 down to $26", True),
        ("cut it by 15 % this weekend", True),
        ("it is $29 right now", False),  # an amount without a cue
        ("take the afternoon off", False),  # a cue without a term or an amount
    ],
)
def test_money_and_percent_figures_stand_in_for_a_term_when_asked(text, fires):
    assert matches_terms_and_cues(text, ("price",), ("take", "cut"), numeric_literals=True) is fires
    assert not matches_terms_and_cues(text, ("price",), ("take", "cut"))


@pytest.mark.parametrize(
    ("text", "tokens"),
    [
        ("add SKU-102 please", ["SKU-102"]),
        ("is sku-102 in stock", ["sku-102"]),
        ("transfer SKU-TIX-104-GA to me", ["SKU-TIX-104-GA"]),
        ("is SKU-102 quieter than SKU-114", ["SKU-102", "SKU-114"]),  # every mention, in order
        ("swap SKU-TIX-104-GA for SKU-102", ["SKU-TIX-104-GA", "SKU-102"]),
        ("SKU-102 or sku-102, either", ["SKU-102"]),  # one token whatever the case
        ("order SKU-10234 arrived", []),  # a longer number is a different kind of id
        ("does it charge over USB-C?", []),
        ("", []),
    ],
)
def test_find_tokens_lists_every_id_once_in_position_order(text, tokens):
    assert find_tokens(text, PATTERNS) == tokens


def test_find_tokens_without_patterns_finds_nothing():
    assert find_tokens("add SKU-102 please", ()) == []


def test_find_tokens_keeps_a_full_id_over_the_sub_id_a_shorter_pattern_finds_inside_it():
    patterns = (r"\b[A-Z]{2,4}-\d{3}\b", r"\b[A-Z]{2}-[A-Z]{2,4}-\d{3}\b")
    text = "move me from AM-PLAN-101 to PLAN-102"
    assert find_tokens(text, patterns) == ["AM-PLAN-101", "PLAN-102"]


def test_first_forced_tool_follows_rule_order_and_skips_rules_that_do_not_fire():
    rules = (
        GroundingRule(
            "terms", "read_terms", lambda config, text, state: {} if "terms" in text else None
        ),
        GroundingRule(
            "ids",
            "read_id",
            lambda config, text, state: [{"id": t} for t in text.split() if "SKU" in t] or None,
        ),
    )
    assert first_forced_tool(rules, None, "terms for SKU-1?", None) == "read_terms"
    assert first_forced_tool(rules, None, "SKU-1 or SKU-2", None) == "read_id"
    assert first_forced_tool(rules, None, "hello", None) is None


def test_a_rule_fires_with_one_input_per_call_and_an_empty_list_does_not_fire():
    single = GroundingRule("one", "read", lambda config, text, state: {})
    several = GroundingRule(
        "many", "read", lambda config, text, state: [{"id": t} for t in text.split()]
    )
    assert single.inputs(None, "a b", None) == [{}]
    assert several.inputs(None, "a b", None) == [{"id": "a"}, {"id": "b"}]
    assert several.inputs(None, "", None) == []
    assert first_forced_tool((several,), None, "", None) is None
