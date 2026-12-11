# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

"""What both turn loops hold to: cache bytes, the rolling breakpoint and the context
message, an append-only conversation with its thinking blocks intact, eager dispatch,
forced text, the stop reasons that end a turn, blocked results, the records
a turn writes and reports, the session clock."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from anthropic import AsyncAnthropic
from pydantic import ValidationError

from commerce_common.config import CLEAR_TOOL_USES_EDIT, CONTEXT_MANAGEMENT_BETA
from commerce_common.testing import (
    FakeBlock,
    FakeClient,
    cleared_tool_results,
    create_response,
    text_block,
    text_message,
    tool_calls_message,
    tool_use_block,
    tool_use_message,
)
from commerce_common.turn import (
    EMPTY_REPLY_NOTICE,
    INTERRUPTED_RESULT_TEXT,
    NO_REPLY_NOTICES,
    UNREADABLE_INPUT_TEXT,
    messages_api,
    session_tag,
)
from commerce_common.types import ClockContext
from merchant_agent_runtime import MerchantAgent
from shopping_agent_runtime import ShoppingAgent


@dataclass(frozen=True)
class Loop:
    agent: type
    user_text: str
    held_call: tuple[str, dict[str, Any]]  # a write the provenance gate holds in a fresh session
    dynamic_heading: str
    read_call: tuple[
        str, dict[str, Any], str
    ]  # a read no gate holds and the backend method behind it
    # The reads a card needs, a card that enriches clean, and one that comes back with a note.
    card_reads: tuple[tuple[str, dict[str, Any]], ...]
    clean_card: tuple[str, dict[str, Any]]
    noted_card: tuple[str, dict[str, Any]]
    partial_tools: frozenset[str]  # the cards that render while they stream


CHIPS = ("present_suggestions", {"suggestions": ["Compare the top two"]})
EARLIER_MODEL = "claude-opus-5"

ROLES = {
    "shopping": Loop(
        ShoppingAgent,
        "show me lightweight tents under $200",
        ("add_to_cart", {"product_id": "p-100", "quantity": 1}),
        "# Session context",
        ("search_products", {"query": "tent"}, "search_products"),
        (("search_products", {"query": "tent"}),),
        ("present_products", {"picks": [{"product_id": "p-100"}]}),
        ("present_products", {"picks": [{"product_id": "p-100"}, {"product_id": "p-999"}]}),
        frozenset({"present_products", "present_comparison", "present_plan", "present_guide"}),
    ),
    "merchant": Loop(
        MerchantAgent,
        "Anything urgent this morning?",
        (
            "stage_inventory_action",
            {"items": [{"listing_id": "L-202", "action": "restock", "quantity": 4}]},
        ),
        "# Merchant context",
        ("get_inventory_alerts", {}, "get_inventory_alerts"),
        (("get_inventory_alerts", {}), ("get_business_snapshot", {})),
        ("present_digest", {"items": [{"kind": "note", "headline": "Two alerts open."}]}),
        ("present_metrics", {"picks": [{"metric": "sales"}, {"metric": "footfall"}]}),
        frozenset({"present_metrics", "present_digest", "present_change_preview"}),
    ),
}


@pytest.fixture(params=list(ROLES))
def role(request) -> str:
    return request.param


@pytest.fixture
def loop(role) -> Loop:
    return ROLES[role]


@pytest.fixture
def turn(loop, backend, skills, config, state):
    """``turn(text or messages, responses, session=..., chunks=..., **config_updates)`` ->
    (model calls, events); a messages list passed in is extended in place."""

    async def _turn(text: Any, responses: list, *, session: Any, chunks=None, **updates: Any):
        client = FakeClient(responses, chunks)
        agent = loop.agent(
            backend=backend, skills=skills, config=config.model_copy(update=updates), client=client
        )
        messages = text if isinstance(text, list) else [{"role": "user", "content": text}]
        events = [event async for event in agent.stream_turn(messages, session, state)]
        return client.calls, events

    return _turn


@pytest.fixture
def run(turn):
    async def _run(
        text: str, responses: list, *, session: Any, **updates: Any
    ) -> list[dict[str, Any]]:
        calls, _ = await turn(text, responses, session=session, **updates)
        return calls

    return _run


def _cached_bytes(call: dict[str, Any]) -> tuple[str, str]:
    return json.dumps(call["system"], sort_keys=True, default=str), json.dumps(
        call["tools"], sort_keys=True
    )


def _context_block(call: dict[str, Any]) -> str:
    """The per-request context: the newest system-role message of the request, which
    follows a user message; the system prompt itself is the one marked static block."""
    (static,) = call["system"]
    assert "cache_control" in static
    messages = call["messages"]
    newest = max(i for i, m in enumerate(messages) if m["role"] == "system")
    assert messages[newest - 1]["role"] == "user"
    (block,) = messages[newest]["content"]
    return block["text"]


def _marked_blocks(call: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        block
        for message in call["messages"]
        for block in (message["content"] if isinstance(message["content"], list) else [])
        if isinstance(block, dict) and "cache_control" in block
    ]


async def test_rounds_run_on_auto_and_the_capped_round_forces_text(loop, run, session):
    (only,) = await run(loop.user_text, [text_message("Here you go.")], session=session)
    assert only["tool_choice"] == {"type": "auto"}
    (capped,) = await run(
        loop.user_text, [text_message("...")], session=session, max_tool_iterations=0
    )
    assert capped["tool_choice"] == {"type": "none"}


async def test_a_held_call_streams_as_a_blocked_result_and_an_answered_one_as_ok(
    loop, turn, session
):
    tool, args = loop.held_call
    script = [tool_use_message(tool, args), text_message("Let me look that up first.")]
    _, events = await turn(loop.user_text, script, session=session)
    (held,) = [event.data for event in events if event.type == "tool_result"]
    assert (
        held["status"] == "blocked" and held["reason"] == "provenance" and held["is_error"] is False
    )
    assert held["summary"]
    read_tool, read_input, _ = loop.read_call
    script = [tool_use_message(read_tool, read_input), text_message("Done.")]
    _, events = await turn(loop.user_text, script, session=session)
    (answered,) = [event.data for event in events if event.type == "tool_result"]
    assert answered["status"] == "ok" and "reason" not in answered
    assert events[-1].type == "turn_complete"


async def test_thinking_follows_the_configured_mode_and_effort(loop, run, session):
    (default,) = await run(loop.user_text, [text_message("Here you go.")], session=session)
    assert default["thinking"] == {"type": "adaptive"}
    assert default["output_config"] == {"effort": "low"}
    (between,) = await run(
        loop.user_text, [text_message("Ok.")], session=session, thinking_mode="between_tools"
    )
    assert between["thinking"] == {"type": "between_tools"}
    assert between["output_config"] == {"effort": "low"}
    (least,) = await run(
        loop.user_text, [text_message("Here you go.")], session=session, thinking_effort=None
    )
    assert least == default  # the 5.5 models reject thinking "disabled"


async def test_tool_result_clearing_is_asked_of_the_server_only_when_configured(loop, run, session):
    (off,) = await run(loop.user_text, [text_message("Here you go.")], session=session)
    assert "context_management" not in off and "betas" not in off
    tool, args, _ = loop.read_call
    first, second = await run(
        loop.user_text,
        [tool_use_message(tool, args), text_message("Done.")],
        session=session,
        clear_tool_results_above_tokens=50_000,
    )
    assert first["betas"] == second["betas"] == [CONTEXT_MANAGEMENT_BETA]
    edit = {"type": CLEAR_TOOL_USES_EDIT, "trigger": {"type": "input_tokens", "value": 50_000}}
    assert first["context_management"] == second["context_management"] == {"edits": [edit]}
    # Nothing else about the request changes, so the cached prefix is the same either way.
    # The default request fits the plain Messages call and goes there; the configured one
    # names a beta and goes through the SDK's beta namespace, whose call accepts its keys.
    assert _cached_bytes(first) == _cached_bytes(off)
    sdk = AsyncAnthropic(api_key="stub")
    assert set(off) <= set(inspect.signature(sdk.messages.stream).parameters)
    assert set(first) <= set(inspect.signature(sdk.beta.messages.stream).parameters)
    assert messages_api(sdk, off) is sdk.messages and messages_api(sdk, first) is sdk.beta.messages


# -- closing on a presentation round --------------------------------------------------------


async def test_the_reply_text_comes_in_the_round_after_the_card_and_the_chips(loop, turn, session):
    """A note the 5.5 models write beside a tool call comes back as a thinking block with no
    text, so the loop asks for the round that carries the reply."""
    reads = [tool_use_message(*read) for read in loop.card_reads]
    script = [*reads, tool_calls_message(loop.clean_card, CHIPS), text_message("Here is why.")]
    calls, events = await turn(loop.user_text, script, session=session)
    assert len(calls) == len(script)
    shown = [e.type for e in events if e.type in ("ui", "text_delta")]
    assert shown == ["ui", "ui", "text_delta"]
    assert events[-1].type == "turn_complete" and events[-1].data["stop_reason"] == "end_turn"


async def test_on_an_earlier_model_a_clean_card_round_with_the_chips_call_ends_the_turn(
    loop, turn, session
):
    reads = [tool_use_message(*read) for read in loop.card_reads]
    messages: list[dict[str, Any]] = [{"role": "user", "content": loop.user_text}]
    script = [*reads, tool_calls_message(loop.clean_card, CHIPS)]
    calls, events = await turn(messages, script, session=session, model=EARLIER_MODEL)
    assert len(calls) == len(reads) + 1
    assert events[-1].type == "turn_complete" and events[-1].data["stop_reason"] == "end_turn"
    assert [event.type for event in events[-2:]] == ["tool_result", "turn_complete"]
    assert [e.data["component"] for e in events if e.type == "ui"][-1] == "suggestions"
    assert messages[-1]["role"] == "user" and messages[-1]["content"][0]["type"] == "tool_result"
    # The next turn's first request folds the customer's message into that one.
    messages.append({"role": "user", "content": "thanks"})
    calls, _ = await turn(messages, [text_message("Any time.")], session=session)
    content = calls[0]["messages"][-2]["content"]
    assert [block["type"] for block in content] == ["tool_result", "tool_result", "text"]


async def test_the_request_marks_the_streaming_cards_for_eager_input(loop, run, session):
    (call,) = await run(loop.user_text, [text_message("Here you go.")], session=session)
    eager = {tool["name"] for tool in call["tools"] if tool.get("eager_input_streaming")}
    assert eager == loop.partial_tools
    assert ["cache_control" in tool for tool in call["tools"]].count(True) == 1
    assert "cache_control" in call["tools"][-1]


async def test_on_an_earlier_model_other_rounds_get_a_closing_call(loop, run, session):
    earlier = {"session": session, "model": EARLIER_MODEL}
    reads = [tool_use_message(*read) for read in loop.card_reads]
    chipless = [*reads, tool_use_message(*loop.clean_card), tool_use_message(*CHIPS)]
    assert len(await run(loop.user_text, chipless, **earlier)) == len(chipless)
    noted = [*reads, tool_calls_message(loop.noted_card, CHIPS), text_message("One was not found.")]
    assert len(await run(loop.user_text, noted, **earlier)) == len(noted)
    bare_chips = [tool_use_message(*CHIPS), text_message("Thirty days.")]
    assert len(await run(loop.user_text, bare_chips, **earlier)) == len(bare_chips)
    script = [*reads, tool_calls_message(loop.clean_card, CHIPS), text_message(".")]
    off = await run(loop.user_text, script, **earlier, close_on_presentation=False)
    assert len(off) == len(script)


# -- the rolling breakpoint and the context block -------------------------------------------


async def test_the_marker_rolls_on_auto_rounds_and_skips_bare_and_capped_ones(loop, run, session):
    tool, args, _ = loop.read_call
    script = [tool_use_message(tool, args), text_message("Done.")]
    bare, grown = await run(loop.user_text, script, session=session)
    # The first call is auto but carries no reply yet: nothing to roll over.
    assert bare["tool_choice"] == {"type": "auto"} and _marked_blocks(bare) == []
    # The second call's marker sits on the newest persisted block, and the system and
    # tools are the same bytes as the first call's, so the round reads the first call's
    # span.
    content = grown["messages"][-1]["content"]
    assert _marked_blocks(grown) == [content[-1]]
    assert content[-1]["type"] == "tool_result"
    assert _cached_bytes(grown) == _cached_bytes(bare)
    assert _context_block(grown).startswith(loop.dynamic_heading)

    # The capped round keys the messages span differently, so it writes no marker.
    script = [tool_use_message(tool, args), text_message("Done.")]
    _, capped = await run(loop.user_text, script, session=session, max_tool_iterations=1)
    assert capped["tool_choice"] == {"type": "none"} and _marked_blocks(capped) == []


async def test_rolling_cache_off_sends_unmarked_requests(loop, run, session):
    calls = await run(
        loop.user_text,
        [text_message("Nothing urgent.")],
        session=session,
        rolling_conversation_cache=False,
    )
    assert _marked_blocks(calls[0]) == []
    assert _context_block(calls[0]).startswith(loop.dynamic_heading)


async def test_the_system_prompt_is_static_and_the_context_is_a_message_the_history_keeps(
    loop, turn, session
):
    tool, args, _ = loop.read_call
    messages: list[dict[str, Any]] = [{"role": "user", "content": loop.user_text}]
    calls, _ = await turn(
        messages, [tool_use_message(tool, args), text_message("Done.")], session=session
    )
    # The system prompt is the one marked static block and carries no per-request bytes.
    (static,) = calls[0]["system"]
    assert static["cache_control"] == {"type": "ephemeral"}
    assert loop.dynamic_heading not in static["text"]
    # The context went out as a system-role message right after the customer's, the same
    # on both calls, and the persisted history keeps it there, unmarked.
    assert _context_block(calls[0]) == _context_block(calls[1])
    assert _context_block(calls[0]).startswith(loop.dynamic_heading)
    assert messages[0] == {"role": "user", "content": loop.user_text}
    assert [m["role"] for m in messages] == ["user", "system", "assistant", "user", "assistant"]
    assert messages[1]["content"][0]["text"] == _context_block(calls[0])
    for message in messages:
        content = message["content"]
        if isinstance(content, list):
            assert all("cache_control" not in b for b in content if isinstance(b, dict))


async def test_each_turn_appends_its_context_and_the_next_request_extends_the_last(
    loop, turn, session
):
    """The conversation is append-only: turn two's request begins with turn one's
    persisted messages byte for byte (its context message included), then the new user
    message and the new context; nothing earlier is edited, so the signed thinking blocks
    in it stay valid and the whole prefix is a cache read."""
    tool, args, _ = loop.read_call
    thinking = FakeBlock(type="thinking", thinking="", signature="sig-turn-1")
    first_round = create_response(thinking, tool_use_block(tool, args))
    messages: list[dict[str, Any]] = [{"role": "user", "content": loop.user_text}]
    calls, _ = await turn(messages, [first_round, text_message("Done.")], session=session)
    after_turn_one = json.loads(json.dumps(messages))
    assert [m["role"] for m in after_turn_one] == [
        "user",
        "system",
        "assistant",
        "user",
        "assistant",
    ]
    # The thinking block went back as it arrived, empty text and signature included, on
    # the turn's second call and in the stored conversation.
    kept = {"type": "thinking", "thinking": "", "signature": "sig-turn-1"}
    assert after_turn_one[2]["content"][0] == kept
    assert calls[1]["messages"][2]["content"][0] == kept

    messages.append({"role": "user", "content": "and the second one?"})
    calls, _ = await turn(messages, [text_message("Here.")], session=session)
    (request,) = calls
    sent = request["messages"]
    assert json.loads(json.dumps(sent[: len(after_turn_one)])) == after_turn_one
    assert sent[len(after_turn_one)] == {"role": "user", "content": "and the second one?"}
    assert sent[-1]["role"] == "system" and len(sent) == len(after_turn_one) + 2
    assert _context_block(request).startswith(loop.dynamic_heading)
    (block,) = sent[-1]["content"]
    assert block["cache_control"] == {"type": "ephemeral"}  # the rolling marker, request only
    assert "cache_control" not in messages[-2]["content"][0]
    assert len(request["system"]) == 1


# -- stop reasons that end the turn --------------------------------------------------------


async def test_a_declined_round_ends_the_turn_with_a_notice_and_the_next_turn_still_goes_out(
    loop, turn, session, caplog
):
    declined = create_response(stop_reason="refusal")
    declined.stop_details = FakeBlock(type="refusal", category="cyber", explanation="not logged")
    messages: list[dict[str, Any]] = [{"role": "user", "content": loop.user_text}]
    with caplog.at_level(logging.WARNING):
        calls, events = await turn(messages, [declined], session=session)
    assert len(calls) == 1
    assert [e.type for e in events[-2:]] == ["error", "turn_complete"]
    assert events[-2].data["message"] == NO_REPLY_NOTICES["refusal"]
    assert events[-1].data["stop_reason"] == "refusal"
    (record,) = [r for r in caplog.records if "turn ended by the model" in r.getMessage()]
    assert "stop=refusal category=cyber" in record.getMessage()
    assert "not logged" not in caplog.text and record.name == loop.agent.__module__
    # Nothing came back, so the history is the customer's message and the turn's context;
    # the next request leaves that context out (the API takes a system-role message only
    # ahead of a reply or at the end) and folds the two customer messages into one.
    assert [m["role"] for m in messages] == ["user", "system"]
    messages.append({"role": "user", "content": "hello?"})
    calls, events = await turn(messages, [text_message("Hi.")], session=session)
    assert [m["role"] for m in calls[0]["messages"]] == ["user", "system"]
    assert [b["text"] for b in calls[0]["messages"][0]["content"]] == [loop.user_text, "hello?"]
    assert not [e for e in events if e.type == "error"]

    overflow = create_response(text_block("So far"), stop_reason="model_context_window_exceeded")
    _, events = await turn(loop.user_text, [overflow], session=session)
    assert events[-2].data["message"] == NO_REPLY_NOTICES["model_context_window_exceeded"]


async def test_a_turn_that_shows_nothing_ends_with_a_notice_instead_of_silence(
    loop, turn, session, caplog
):
    """A round can come back with no content at all; the person gets a line to act on
    and the log says so."""
    with caplog.at_level(logging.WARNING):
        calls, events = await turn(
            loop.user_text, [create_response(stop_reason="end_turn")], session=session
        )
    assert len(calls) == 1 and [e.type for e in events] == ["error", "turn_complete"]
    assert events[0].data["message"] == EMPTY_REPLY_NOTICE
    # Chips with no text after them answer nothing either.
    script = [tool_calls_message(CHIPS), create_response(stop_reason="end_turn")]
    _, events = await turn(loop.user_text, script, session=session)
    assert [e.data["component"] for e in events if e.type == "ui"] == ["suggestions"]
    assert events[-2].type == "error" and events[-2].data["message"] == EMPTY_REPLY_NOTICE
    assert any("turn ended with nothing shown" in r.getMessage() for r in caplog.records)
    # A reply of any kind, text or a component, is not followed by the notice.
    _, events = await turn(loop.user_text, [text_message("Here.")], session=session)
    assert "error" not in [e.type for e in events]


async def test_a_declined_round_keeps_the_outcome_of_a_call_that_already_ran(loop, turn, session):
    """Eager dispatch runs a call as soon as its block closes. When that same round then
    ends on a decline, the call's real result reaches the host and the transcript, so the
    next turn does not repeat a write that finished; a call that never started would be
    closed as not run instead."""
    tool, args, _ = loop.read_call
    declined = create_response(tool_use_block(tool, args), stop_reason="refusal")
    declined.stop_details = FakeBlock(type="refusal", category="cyber", explanation="x")
    messages: list[dict[str, Any]] = [{"role": "user", "content": loop.user_text}]
    calls, events = await turn(messages, [declined], session=session)
    assert len(calls) == 1
    assert [e.type for e in events].count("tool_call") == 1
    assert [e.type for e in events].count("tool_result") == 1
    assert [e.type for e in events[-2:]] == ["error", "turn_complete"]
    assert [m["role"] for m in messages] == ["user", "system", "assistant", "user"]
    (result,) = messages[-1]["content"]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "tu-1"
    assert not result.get("is_error")
    assert INTERRUPTED_RESULT_TEXT not in json.dumps(result)


async def test_a_host_that_stops_at_the_first_result_still_stores_every_finished_call(
    loop, backend, skills, config, state, session
):
    tool, args, _ = loop.read_call
    blocks = [tool_use_block(tool, args, f"tu-{n}") for n in (1, 2)]
    client = FakeClient([create_response(*blocks, stop_reason="refusal")])
    agent = loop.agent(backend=backend, skills=skills, config=config, client=client)
    messages: list[dict[str, Any]] = [{"role": "user", "content": loop.user_text}]
    events = agent.stream_turn(messages, session, state)
    async for event in events:
        if event.type == "tool_result":
            break
    await events.aclose()
    assert [r["tool_use_id"] for r in messages[-1]["content"]] == ["tu-1", "tu-2"]
    assert INTERRUPTED_RESULT_TEXT not in json.dumps(messages)


async def test_output_cut_off_by_the_token_limit_is_not_run_or_sent_back(loop, turn, session):
    tool, args, _ = loop.read_call
    unsigned = FakeBlock(type="thinking", thinking="", signature="")
    cut = create_response(unsigned, tool_use_block(tool, args), stop_reason="max_tokens")
    calls, events = await turn(loop.user_text, [cut, text_message("Again.")], session=session)
    (result,) = [e.data for e in events if e.type == "tool_result"]
    assert result["is_error"] and [e.type for e in events].count("tool_call") == 1
    assistant, results = calls[1]["messages"][-2:]
    assert [block["type"] for block in assistant["content"]] == ["tool_use"]
    assert results["content"][0]["content"] == UNREADABLE_INPUT_TEXT


# -- eager dispatch ------------------------------------------------------------------------


class GateStream:
    """Wraps a scripted stream and refuses to end until released, so a test can assert a
    tool started executing while the model was still writing."""

    def __init__(self, inner: Any, release: asyncio.Event) -> None:
        self._inner = inner
        self._release = release

    async def __aenter__(self) -> GateStream:
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return await self._inner.__aexit__(*exc)

    def __aiter__(self):
        return self._inner.__aiter__()

    async def get_final_message(self):
        await self._release.wait()
        return await self._inner.get_final_message()


async def test_eager_dispatch_executes_while_the_stream_is_still_open(
    loop, backend, skills, config, state, session, monkeypatch
):
    tool, args, backend_method = loop.read_call
    client = FakeClient([tool_use_message(tool, args), text_message("Done.")])
    release = asyncio.Event()
    original_stream = client.messages.stream
    gated = iter([True])

    def gate_first(**kwargs: Any):
        stream = original_stream(**kwargs)
        return GateStream(stream, release) if next(gated, False) else stream

    client.messages.stream = gate_first
    client.beta.messages.stream = gate_first

    started = asyncio.Event()
    original_read = getattr(backend, backend_method)

    async def observed(*call_args: Any, **call_kwargs: Any):
        started.set()
        return await original_read(*call_args, **call_kwargs)

    monkeypatch.setattr(backend, backend_method, observed)
    agent = loop.agent(backend=backend, skills=skills, config=config, client=client)

    async def consume():
        messages = [{"role": "user", "content": loop.user_text}]
        return [event async for event in agent.stream_turn(messages, session, state)]

    turn_task = asyncio.create_task(consume())
    # The read must begin while get_final_message is still blocked — that overlap is
    # the whole point of eager dispatch.
    await asyncio.wait_for(started.wait(), timeout=2)
    assert not release.is_set()
    release.set()
    events = await turn_task

    # Announced once mid-stream, executed once: one tool_call, one tool_result.
    assert len([e for e in events if e.type == "tool_call"]) == 1
    assert len([e for e in events if e.type == "tool_result"]) == 1


# -- the status line ---------------------------------------------------------------------

STATUS_IN = "Looking\u200b through   what came back " + "x" * 60
STATUS_OUT_PREFIX = "Looking through what came back"


async def test_the_status_line_reaches_the_host_and_never_the_tool(
    loop, backend, state, turn, session, monkeypatch
):
    tool, args, backend_method = loop.read_call
    seen: list[Any] = []
    original = getattr(backend, backend_method)

    async def observed(*call_args: Any, **call_kwargs: Any):
        seen.append((call_args, call_kwargs))
        return await original(*call_args, **call_kwargs)

    monkeypatch.setattr(backend, backend_method, observed)
    messages = [{"role": "user", "content": loop.user_text}]
    script = [tool_use_message(tool, {"status": STATUS_IN, **args}), text_message("Done.")]
    _, events = await turn(messages, script, session=session)

    (call,) = [e for e in events if e.type == "tool_call"]
    label = call.data["label"]
    # Sanitized like any display string and cut to the cap.
    assert label.startswith(STATUS_OUT_PREFIX) and "\u200b" not in label and len(label) <= 60
    assert call.data["input"] == args
    # Executed once, without the line; nothing the backend or the state holds carries it.
    assert len(seen) == 1 and STATUS_OUT_PREFIX not in json.dumps(seen, default=str)
    assert STATUS_OUT_PREFIX not in state.model_dump_json()
    (result,) = [e for e in events if e.type == "tool_result"]
    assert result.data["status"] == "ok"
    # The conversation keeps what the model wrote; only the tool never sees it.
    (recorded,) = [block for block in messages[2]["content"] if block.get("type") == "tool_use"]
    assert recorded["input"]["status"] == STATUS_IN


async def test_a_presentation_call_is_not_stripped(loop, turn, session):
    """Only the tools that declare the line lose it; a card's arguments pass whole and
    its payload model drops what it does not declare."""
    reads = [tool_use_message(*read) for read in loop.card_reads]
    name, payload = loop.clean_card
    card = tool_calls_message((name, payload | {"status": "x"}), CHIPS)
    calls, events = await turn(loop.user_text, [*reads, card, text_message(".")], session=session)
    (card_call,) = [e for e in events if e.type == "tool_call" and e.data["tool"] == name]
    assert card_call.data["input"]["status"] == "x" and "label" not in card_call.data
    assert len(calls) == len(reads) + 2  # the card rendered clean; the reply closed the turn


# -- tool input that never became JSON -----------------------------------------------------

SENTINEL = "words the customer typed SENTINEL-7d1"


async def test_tool_input_the_accumulator_rejects_comes_back_as_an_error_and_the_turn_goes_on(
    loop, turn, session, caplog
):
    """A streamed card whose input arrives as text that is not JSON: the SDK raises while
    the block is open, the round keeps what streamed before it, the call is answered as an
    error without running, the model's next round lands, and no log line carries the
    input."""
    card, payload = loop.clean_card
    encoded = json.dumps(payload)
    rejected = ValueError(f"Unable to parse tool parameter JSON: {encoded[:9]}{SENTINEL}")
    reads = [(name, args, f"tu-read-{i}") for i, (name, args) in enumerate(loop.card_reads)]
    # Round one: a line of text, the reads the card needs, then the card, cut short.
    first = tool_calls_message(*reads, (card, payload, "tu-card"))
    first.content.insert(0, text_block("Here is what fits."))
    retry = tool_calls_message((card, payload, "tu-again"), CHIPS)
    chunks = {1 + len(reads): [encoded[:9], rejected]}
    messages: list[dict[str, Any]] = [{"role": "user", "content": loop.user_text}]
    with caplog.at_level(logging.INFO):
        script = [first, retry, text_message("That is the one.")]
        calls, events = await turn(messages, script, session=session, chunks=chunks)

    assert events[-1].type == "turn_complete" and events[-1].data["stop_reason"] == "end_turn"
    assert not [e for e in events if e.type == "error"] and len(calls) == 3
    # The abandoned round counts toward the turn's usage and writes its model-call record.
    assert events[-1].data["usage"]["input_tokens"] == 3
    calls = [r.getMessage() for r in caplog.records if r.getMessage().startswith("model call")]
    assert len(calls) == 3 and "stop=abandoned" in calls[0]
    results = {e.data["id"]: e.data for e in events if e.type == "tool_result"}
    assert results["tu-card"]["is_error"] and results["tu-card"]["summary"] == UNREADABLE_INPUT_TEXT
    assert all(results[read[2]]["status"] == "ok" for read in reads)
    # The unreadable call is announced with no input, so its result has a call in the trace.
    announced = {e.data["id"]: e.data for e in events if e.type == "tool_call"}
    assert announced["tu-card"]["input"] == {} and set(announced) == set(results)
    # The salvaged round is in the conversation: the text, the reads, the card with no input.
    salvaged = messages[2]["content"]
    assert salvaged[0] == {"type": "text", "text": "Here is what fits."}
    assert [block.get("id") for block in salvaged[1:]] == [*(r[2] for r in reads), "tu-card"]
    assert salvaged[-1]["input"] == {}
    assert [b["tool_use_id"] for b in messages[3]["content"]] == [*(r[2] for r in reads), "tu-card"]
    # The next round's card and its chips rendered.
    rendered = [e.data for e in events if e.type == "ui"]
    assert [ui.get("stream_id") for ui in rendered[-2:]] == ["tu-again", "tu-2"]
    (record,) = [r for r in caplog.records if r.getMessage().startswith("tool input unreadable")]
    assert f"tool={card} id=tu-card chars=9" in record.getMessage()
    assert SENTINEL not in caplog.text and record.exc_info is None


async def test_only_the_accumulators_value_error_is_salvaged(
    loop, backend, skills, config, state, session
):
    """One raised outside an open tool block, or by a partial hook while a block is open,
    is a bug to surface, not a round to rebuild."""

    class Failing(FakeClient):
        def _stream(self, **kwargs: Any) -> Any:
            raise ValueError("client misconfigured")

    agent = loop.agent(backend=backend, skills=skills, config=config, client=Failing([]))
    messages = [{"role": "user", "content": loop.user_text}]
    with pytest.raises(ValueError, match="client misconfigured"):
        _ = [e async for e in agent.stream_turn(messages, session, state)]

    def broken(_data: dict, _state: Any) -> dict:
        raise ValueError("hook bug")

    card, payload = loop.clean_card
    reads = [tool_use_message(*read) for read in loop.card_reads]
    client = FakeClient([*reads, tool_calls_message((card, payload), CHIPS)])
    agent = loop.agent(backend=backend, skills=skills, config=config, client=client)
    agent._specs[card] = dataclasses.replace(agent._specs[card], enrich_partial=broken)
    with pytest.raises(ValueError, match="hook bug"):
        _ = [e async for e in agent.stream_turn(messages, session, state)]


async def test_eager_dispatch_off_runs_the_tool_once_and_no_status_line_means_no_label(
    loop, turn, session
):
    tool, args, _ = loop.read_call
    script = [tool_use_message(tool, args), text_message("Done.")]
    _, events = await turn(loop.user_text, script, session=session, eager_tool_dispatch=False)
    (call,) = [e for e in events if e.type == "tool_call"]
    assert "label" not in call.data and call.data["input"] == args
    (result,) = [e for e in events if e.type == "tool_result"]
    assert result.data["status"] == "ok" and not result.data["is_error"]
    kinds = [e.type for e in events]
    assert kinds.index("tool_call") < kinds.index("tool_result") < kinds.index("turn_complete")


async def test_a_turn_reports_its_usage_and_tags_its_model_call_record(loop, turn, session, caplog):
    with caplog.at_level(logging.INFO):
        _, events = await turn(loop.user_text, [text_message("Still here.")], session=session)
    done = events[-1].data
    assert set(done) == {"stop_reason", "usage", "elapsed_ms", "results_cleared"}
    assert set(done["usage"]) == {
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    }
    assert isinstance(done["elapsed_ms"], int)
    lines = [(record.name, record.getMessage()) for record in caplog.records]
    (call_line,) = [line for name, line in lines if name == loop.agent.__module__]
    assert f"model call session={session_tag(session.session_id)} round=0" in call_line
    assert session.session_id not in call_line


async def test_what_the_server_cleared_is_a_record_next_to_the_calls(loop, turn, session, caplog):
    final = cleared_tool_results(text_message("Still here."), tool_uses=4, tokens=61_000)
    with caplog.at_level(logging.INFO):
        _, events = await turn(
            loop.user_text, [final], session=session, clear_tool_results_above_tokens=50_000
        )
    assert events[-1].data["results_cleared"] == 0  # the stored conversation is unchanged
    lines = [r.getMessage() for r in caplog.records if r.name == loop.agent.__module__]
    (edit_line,) = [line for line in lines if line.startswith("context edited")]
    assert f"session={session_tag(session.session_id)} round=0" in edit_line
    assert "cleared_tool_uses=4 cleared_input=61000" in edit_line


async def test_local_time_renders_only_from_the_sessions_own_clock(run, session):
    (bare,) = await run("hello", [text_message("hi")], session=session)
    assert "local_time" not in _context_block(bare)

    zoned = session.model_validate(session.model_dump() | {"timezone": "Europe/Lisbon"})
    (call,) = await run("hello", [text_message("hi")], session=zoned)
    offset = datetime.now(ZoneInfo("Europe/Lisbon")).strftime("%z")
    assert f"{offset[:3]}:{offset[3:]}" in _context_block(call)

    fixed = datetime(2026, 5, 30, 10, 0, tzinfo=ZoneInfo("Europe/Lisbon"))
    pinned = session.model_validate(
        session.model_dump() | {"timezone": "America/New_York", "now": fixed}
    )
    (call,) = await run("hello", [text_message("hi")], session=pinned)
    assert "2026-05-30T10:00" in _context_block(call)


def test_clock_context_prefers_an_explicit_now_and_rejects_unknown_zones():
    assert ClockContext().local_now() is None
    assert ClockContext(timezone="Europe/Lisbon").local_now().tzinfo == ZoneInfo("Europe/Lisbon")
    fixed = datetime(2026, 5, 30, 10, 0, tzinfo=ZoneInfo("Europe/Lisbon"))
    assert ClockContext(timezone="America/New_York", now=fixed).local_now() is fixed
    with pytest.raises(ValidationError):
        ClockContext(timezone="Mars/Olympus_Mons")
