# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

"""Grounding rules: a rule reads the user's message and names one read tool the turn
must start with, so an answer of that shape begins from a tool result. Each role lists
its rules in precedence order; the runtimes force the first rule that fires, and hosts
without tool choice prefetch it, once per input the rule returns. No rule fires for an
``append_only_history`` model, which refuses a forced call. The lexicons are config; this
module only matches.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

# A concrete money or percent figure counts as a change term on its own.
_MONEY_LITERAL = re.compile(r"\$\s?\d")
_PERCENT_LITERAL = re.compile(r"\d+\s?%")


def matches_any(text: str, needles: Sequence[str]) -> bool:
    """Case-insensitive whole-word (or whole-phrase) match; ``?`` matches literally."""
    lowered = text.lower()
    for needle in needles:
        cleaned = needle.lower().strip()
        if not cleaned:
            continue
        if cleaned == "?":
            if "?" in lowered:
                return True
        elif re.search(rf"\b{re.escape(cleaned)}\b", lowered):
            return True
    return False


def matches_terms_and_cues(
    text: str, terms: Sequence[str], cues: Sequence[str], *, numeric_literals: bool = False
) -> bool:
    """True when the text carries a term and a cue. With ``numeric_literals`` a money or
    percent figure also counts as a term. Empty text or an empty lexicon never fires."""
    if not text or not terms or not cues or not matches_any(text, cues):
        return False
    if matches_any(text, terms):
        return True
    return numeric_literals and bool(_MONEY_LITERAL.search(text) or _PERCENT_LITERAL.search(text))


def find_tokens(text: str, patterns: Sequence[str]) -> list[str]:
    """Every match of any pattern in the text, in position order, case-insensitive. A
    match that overlaps a longer one is dropped (a full id beats the sub-id a shorter
    pattern finds inside it), as is a later match that differs from an earlier one only
    in letter case."""
    spans = [
        match.span()
        for pattern in (patterns if text else ())
        for match in re.finditer(pattern, text, re.IGNORECASE)
    ]
    # One pass in position order: a span that overlaps the last kept span replaces it
    # when longer and is dropped when not, so kept spans stay disjoint and sorted.
    kept: list[tuple[int, int]] = []
    for start, end in sorted(spans, key=lambda span: (span[0], span[0] - span[1])):
        while kept and start < kept[-1][1] and end - start > kept[-1][1] - kept[-1][0]:
            kept.pop()
        if not kept or start >= kept[-1][1]:
            kept.append((start, end))
    tokens: list[str] = []
    seen: set[str] = set()
    for start, end in kept:
        token = text[start:end]
        if token.upper() not in seen:
            seen.add(token.upper())
            tokens.append(token)
    return tokens


ToolInput = dict[str, Any]
FiresFn = Callable[[Any, str, Any], "ToolInput | list[ToolInput] | None"]


@dataclass(frozen=True)
class GroundingRule:
    """``fires(config, text, state)`` returns the input for ``tool`` when the rule
    applies, or a list of inputs when the message calls for one read each, else None.
    ``prefetch_intro`` renders the line a prefetching host puts above each tool
    result; a rule without one is honored only where the runtime can force the tool,
    because its input is the model's to write."""

    name: str
    tool: str
    fires: FiresFn
    prefetch_intro: Callable[[ToolInput], str] | None = None

    def inputs(self, config: Any, text: str, state: Any) -> list[ToolInput]:
        """The inputs the rule fires with, one tool call each; empty when it does not fire."""
        if getattr(config, "append_only_history", False):
            return []
        fired = self.fires(config, text, state)
        if fired is None:
            return []
        return [fired] if isinstance(fired, dict) else list(fired)


def first_forced_tool(
    rules: Sequence[GroundingRule], config: Any, text: str, state: Any
) -> str | None:
    """The tool the turn's first iteration is pinned to, by rule precedence. Forcing
    names the tool only; with several inputs the model makes the one forced call and
    takes the other ids from the message."""
    for rule in rules:
        if rule.inputs(config, text, state):
            return rule.tool
    return None
