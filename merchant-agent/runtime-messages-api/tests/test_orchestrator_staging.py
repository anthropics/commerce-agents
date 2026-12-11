# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

"""A staging turn on the orchestrator, driven against a scripted model client."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from commerce_common.testing import (
    FakeClient,
    text_message,
    tool_calls_message,
    tool_use_message,
)
from merchant_agent_runtime import MerchantAgent


async def run_turn(agent: MerchantAgent, text: str, session, state) -> list:
    messages = [{"role": "user", "content": text}]
    events = []
    async for event in agent.stream_turn(messages, session, state):
        events.append(event)
    return events


@pytest.fixture
def make_agent(backend, skills):
    def _make(responses: list[SimpleNamespace], **config_updates: Any) -> MerchantAgent:
        client = FakeClient(responses)
        agent = MerchantAgent(backend=backend, skills=skills, client=client)
        if config_updates:
            agent.config = agent.config.model_copy(update=config_updates)
        return agent

    return _make


async def test_a_stage_call_shows_the_preview_and_the_text_after_the_chips_ends_the_turn(
    make_agent, session, state
):
    """The staging turn as the prompt has it: read, stage (the change_update and the card
    reach the host in that round), the chips, then the text that closes the turn."""
    restock = {"items": [{"listing_id": "L-202", "action": "restock", "quantity": 24}]}
    chips = ("present_suggestions", {"suggestions": ["Make it 40 instead", "What else is low?"]})
    agent = make_agent(
        [
            tool_use_message("search_listings", {"query": "planter"}),
            tool_calls_message(("stage_inventory_action", restock, "tu-stage")),
            tool_calls_message(chips),
            text_message("Staged; approve it on the preview card."),
        ]
    )
    events = await run_turn(agent, "Restock the planter by 24", session, state)
    assert len(agent.client.calls) == 4
    kinds = [(e.type, e.data.get("component")) for e in events if e.type in ("ui", "change_update")]
    assert kinds == [("change_update", None), ("ui", "change_preview"), ("ui", "suggestions")]
    preview = next(e for e in events if e.data.get("component") == "change_preview")
    change_id = next(iter(state.seen_changes))
    assert preview.data["stream_id"] == "tu-stage"
    assert preview.data["payload"]["change_id"] == change_id
    assert state.seen_changes[change_id].status.value == "staged"
    assert not state.approved_change_ids
    assert events[-1].type == "turn_complete" and events[-1].data["stop_reason"] == "end_turn"
    # With the flag off the stage shows nothing, and a stage call beside the chips leaves
    # the reply to the model even where a round of components would close the turn.
    agent = make_agent(
        [
            tool_use_message("search_listings", {"query": "planter"}),
            tool_calls_message(("stage_inventory_action", restock), chips),
            text_message("Staged; review it on the preview card."),
        ],
        stage_shows_preview=False,
        model="claude-opus-5",
    )
    events = await run_turn(agent, "Restock the planter by 24", session, state)
    assert len(agent.client.calls) == 3
    assert [e.data.get("component") for e in events if e.type == "ui"] == ["suggestions"]
