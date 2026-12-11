# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

"""The turn loop for a deployment that pins a model before 5.5, and a stored conversation
that moves between the two loops."""

from __future__ import annotations

import json
from typing import Any

import pytest

from commerce_common.config import BaseAgentConfig
from commerce_common.testing import FakeClient, text_message, tool_use_message
from commerce_common.turn import CLEARED_RESULT
from merchant_agent_runtime import MerchantAgent
from shopping_agent_runtime import ShoppingAgent

EARLIER = {"shopping": "claude-sonnet-5", "merchant": "claude-opus-5"}
AGENTS = {"shopping": ShoppingAgent, "merchant": MerchantAgent}
# A message a grounding rule answers with a forced read, and the read.
GATED = {
    "shopping": ("How do returns work?", "search_policies", {"query": "returns"}),
    "merchant": ("How were sales last week?", "get_business_snapshot", {}),
}


@pytest.fixture(params=list(AGENTS))
def role(request) -> str:
    return request.param


@pytest.fixture
def turn(role, backend, skills, config, state, session):
    async def _turn(messages: list[dict[str, Any]], responses: list, **updates: Any):
        client = FakeClient(responses)
        agent = AGENTS[role](
            backend=backend,
            skills=skills,
            config=config.model_copy(update={"model": EARLIER[role], **updates}),
            client=client,
        )
        events = [event async for event in agent.stream_turn(messages, session, state)]
        return client.calls, events

    return _turn


def ask(text: str) -> list[dict[str, Any]]:
    return [{"role": "user", "content": text}]


@pytest.mark.parametrize(
    ("model", "append_only"),
    [
        ("claude-sonnet-5-5", True),
        ("us.anthropic.claude-opus-5-5-v1:0", True),
        ("claude-opus-5", False),
        ("claude-opus-5@20260101", False),
        ("claude-haiku-4-5-20251001", False),
        ("claude-opus-4-20250514", False),
        ("claude-3-5-haiku-20241022", False),
        ("gateway", False),
    ],
)
def test_the_model_id_picks_the_loop(model, append_only):
    config = BaseAgentConfig(model=model)
    assert config.append_only_history is append_only
    assert config.closes_on_presentation is not append_only
    off = {"type": "adaptive" if append_only else "disabled"}
    assert config.thinking_request_fields()["thinking"] == off


def test_a_name_without_a_claude_id_can_say_which_model_is_behind_it():
    config = BaseAgentConfig(model="gateway", underlying_model="claude-opus-5-5")
    assert config.append_only_history


async def test_the_context_is_a_system_block_and_the_stored_conversation_has_none(role, turn):
    messages = ask("hello")
    (call,), _ = await turn(messages, [text_message("Hi.")])
    static, context = call["system"]
    assert "cache_control" in static and "cache_control" not in context
    assert "_data>" in context["text"]
    assert [m["role"] for m in messages] == ["user", "assistant"]


async def test_a_conversation_moves_to_the_new_model_and_back(role, turn, config):
    messages = ask("hello")
    await turn(messages, [text_message("Hi.")])
    messages += ask("and now?")
    (new,), _ = await turn(messages, [text_message("Still here.")], model=config.model)
    assert [m["role"] for m in new["messages"]] == ["user", "assistant", "user", "system"]
    assert len(new["system"]) == 1
    messages += ask("once more")
    (old,), _ = await turn(messages, [text_message("Here.")])
    # The stored context message stays; the earlier model's request leaves it out.
    assert "system" in [m["role"] for m in messages]
    assert [m["role"] for m in old["messages"]] == ["user", "assistant"] * 2 + ["user"]


async def test_a_grounding_rule_forces_the_first_call_only_on_these_models(role, turn, config):
    text, tool, args = GATED[role]
    script = [tool_use_message(tool, args), text_message("Done.")]
    (first, second), _ = await turn(ask(text), script)
    assert first["tool_choice"] == {"type": "tool", "name": tool}
    assert second["tool_choice"] == {"type": "auto"}
    assert "cache_control" not in json.dumps(first["messages"])
    script = [tool_use_message(tool, args), text_message("Done.")]
    calls, _ = await turn(ask(text), script, model=config.model)
    assert [call["tool_choice"] for call in calls] == [{"type": "auto"}] * 2


async def test_the_prompt_places_the_text_where_the_loop_shows_it(role, turn, config):
    (old,), _ = await turn(ask("hello"), [text_message("Hi.")])
    (new,), _ = await turn(ask("hello"), [text_message("Hi.")], model=config.model)
    assert "before the call" in old["system"][0]["text"]
    assert "closing text" not in old["system"][0]["text"] + json.dumps(old["tools"])
    assert "closing text" in new["system"][0]["text"]


async def test_a_long_conversation_is_compacted_only_on_these_models(turn, config):
    def long() -> list[dict[str, Any]]:
        result = {"type": "tool_result", "tool_use_id": "t1", "content": "x" * 5000}
        use = {"type": "tool_use", "id": "t1", "name": "x", "input": {}}
        return [
            *ask("first"),
            {"role": "assistant", "content": [use]},
            {"role": "user", "content": [result]},
            {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
            *ask("next"),
        ]

    messages = long()
    _, events = await turn(messages, [text_message("Hi.")], compact_history_above_tokens=1)
    assert events[-1].data["results_cleared"] == 1
    assert messages[2]["content"][0]["content"] == CLEARED_RESULT
    messages = long()
    _, events = await turn(
        messages, [text_message("Hi.")], compact_history_above_tokens=1, model=config.model
    )
    assert events[-1].data["results_cleared"] == 0
    assert messages[2]["content"][0]["content"] == "x" * 5000
