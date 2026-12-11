# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

"""The config fields both roles share, in the section order the role configs continue:
identity, models, budgets, capabilities, memory, caps, long sessions. Fields marked
(prompt) render into the static prompt or the tool list, so they are constant within a
deployment; the rest steer the runtimes only and never change prompt bytes.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .fencing import MAX_FENCED_CHARS

DEFAULT_MEMORY_MODEL = "claude-haiku-4-5-20251001"
# The beta name server-side context editing is under, and its tool-result clearing edit.
CONTEXT_MANAGEMENT_BETA = "context-management-2025-06-27"
CLEAR_TOOL_USES_EDIT = "clear_tool_uses_20250919"

ThinkingEffort = Literal["low", "medium", "high", "xhigh", "max"]
ThinkingMode = Literal["adaptive", "between_tools"]

# The version in a Claude model id on any platform; a snapshot date is not a minor version.
_CLAUDE_VERSION = re.compile(r"claude-[a-z]+-(\d{1,2})(?:[-.](\d{1,2}))?(?!\d)", re.IGNORECASE)


class BaseAgentConfig(BaseModel):
    # A misspelled or retired field name fails at construction instead of being ignored.
    model_config = ConfigDict(extra="forbid")

    # -- Identity (prompt) --------------------------------------------------------------
    brand_name: str = "the store"
    assistant_name: str = "the assistant"
    brand_voice: str = "plain and specific"

    # -- Models: the turn loop runs on `model`, which each role's config names, and
    # post-turn extraction on `memory_model`. The model's version picks the form of the loop
    # (`append_only_history`); when `model` does not hold a Claude id, `underlying_model`
    # names the one behind it. Every call on `model` sends `thinking_mode` thinking at
    # `thinking_effort`: `adaptive` is accepted by every current model, `between_tools` (no
    # up-front thinking, notes between tool calls kept) only by the models that document it.
    # A None effort turns thinking off, or down to `low` on an `append_only_history` model.
    # The Agent SDK runtime passes the effort to the CLI and the Managed Agents manifest
    # carries its own. `max_tokens` bounds the thinking and the reply together.
    model: str
    underlying_model: str | None = None
    memory_model: str = DEFAULT_MEMORY_MODEL
    thinking_effort: ThinkingEffort | None = None
    thinking_mode: ThinkingMode = "adaptive"

    # -- Budgets. The iteration cap is a runaway guard: a multi-part request has to finish
    # well inside it, because once the cap forces a tool-less round the model tends to
    # describe steps it never performed.
    max_tokens: int = 2048
    max_tool_iterations: int = 8
    request_timeout_s: float = 120.0

    # -- Latency. Eager dispatch starts a tool call when its content block closes, while
    # the model is still writing the round; the rolling cache turns the prior rounds'
    # messages and tool results into cache reads; eager partial frames emit a
    # ``ui_partial`` frame on every visible payload change instead of structural ones
    # only; close on presentation (prompt) puts the reply's text ahead of the components and
    # ends the turn after a round of clean presentation calls that includes
    # present_suggestions, instead of asking the model for a closing line (the Agent SDK
    # runtime ends it with a hook; the hosted path keeps its own loop). Each turns off on its
    # own, so a latency problem can be bisected. Close on presentation has no effect on an
    # `append_only_history` model: it returns text written beside a tool call as a thinking
    # block, which no host shows, so the reply needs the closing call.
    eager_tool_dispatch: bool = True
    rolling_conversation_cache: bool = True
    eager_partial_frames: bool = False
    close_on_presentation: bool = True

    # -- Capabilities. Web search adds a tool (prompt); the memory tools stay registered
    # either way and `enable_memory` switches their behavior on every path.
    enable_web_search: bool = False
    enable_memory: bool = True

    # -- Memory: facts injected per request (every constraint, then the most recent),
    # extra write-filter regexes on top of the identifier defaults (flags inline), and
    # the age past which a fact is neither injected nor recalled (None keeps facts).
    memory_tier_one_cap: int = Field(default=8, ge=0)
    memory_blocked_patterns: tuple[str, ...] = ()
    memory_retention_days: int | None = Field(default=None, ge=1)

    # -- Caps: the backend's per-request context payload (replaced by a note when over),
    # search results per call (the model's limit is clamped to it), and characters per
    # fenced tool result.
    max_context_chars: int = Field(default=2000, ge=0)
    max_search_results: int = Field(default=8, ge=1, le=25)
    max_fenced_chars: int = MAX_FENCED_CHARS

    # -- Long sessions, by prompt size in tokens; 0 never clears. On an `append_only_history`
    # model the API clears the oldest tool results from its own copy of the conversation
    # (`context_management_request_fields`) and the stored one stays as it is. It is off by
    # default because the feature is in beta; the API's own default is 100_000. On earlier
    # models the turn ends by clearing them from the stored conversation.
    clear_tool_results_above_tokens: int = Field(default=0, ge=0)
    compact_history_above_tokens: int = Field(default=100_000, ge=0)

    @property
    def append_only_history(self) -> bool:
        """True for the models after Claude 5.0. They sign their thinking over the
        conversation before it, so nothing already sent may change, and they refuse a forced
        ``tool_choice``. False when no Claude id is found."""
        found = _CLAUDE_VERSION.search(self.underlying_model or self.model)
        return found is not None and (int(found[1]), int(found[2] or 0)) > (5, 0)

    @property
    def closes_on_presentation(self) -> bool:
        return self.close_on_presentation and not self.append_only_history

    def absent_tools(self) -> frozenset[str]:
        """Names the role's `build_tools` leaves out for systems the deployment switches
        off; the executor refuses them too. A role config lists its own."""
        return frozenset()

    def context_management_request_fields(self) -> dict[str, Any]:
        """The request fields that turn on server-side tool-result clearing for the turn
        loop's calls, or none while `clear_tool_results_above_tokens` is 0: the beta name
        and one edit with its trigger, the API's defaults for the rest. The same bytes on
        every request, so the cached prefix holds until the server clears. Memory
        extraction and a delegate run short conversations of their own and never carry
        them."""
        if not self.clear_tool_results_above_tokens:
            return {}
        trigger = {"type": "input_tokens", "value": self.clear_tool_results_above_tokens}
        return {
            "betas": [CONTEXT_MANAGEMENT_BETA],
            "context_management": {"edits": [{"type": CLEAR_TOOL_USES_EDIT, "trigger": trigger}]},
        }

    def thinking_request_fields(self) -> dict[str, Any]:
        """The request fields that carry `thinking_mode` and `thinking_effort`, for every
        model call the agent makes on `model`."""
        if self.thinking_effort is None and not self.append_only_history:
            return {"thinking": {"type": "disabled"}}
        return {
            "thinking": {"type": self.thinking_mode},
            "output_config": {"effort": self.thinking_effort or "low"},
        }
