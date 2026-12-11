# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

"""The shopping agent's grounding rules, in precedence order: a store-terms question
starts from search_policies, a post-purchase question from get_orders, and a mention of
unseen product ids from get_product_details, one read per id. A rule whose system the
config switches off never fires."""

from __future__ import annotations

from typing import Any

from commerce_common.grounding import GroundingRule, find_tokens, matches_terms_and_cues

from .config import ShoppingAgentConfig
from .types import ShoppingSessionState


def _policy(
    config: ShoppingAgentConfig, text: str, _: ShoppingSessionState
) -> dict[str, Any] | None:
    fires = (
        config.enable_policies
        and config.policy_grounding_gate
        and matches_terms_and_cues(text, config.policy_intent_terms, config.policy_intent_cues)
    )
    return {} if fires else None


def _orders(
    config: ShoppingAgentConfig, text: str, _: ShoppingSessionState
) -> dict[str, Any] | None:
    fires = (
        config.enable_orders
        and config.order_grounding_gate
        and matches_terms_and_cues(text, config.order_intent_terms, config.order_intent_cues)
    )
    return {} if fires else None


def _prefix(product_id: str) -> str:
    return product_id.upper().split("-", 1)[0]


def _catalog(
    config: ShoppingAgentConfig, text: str, state: ShoppingSessionState
) -> list[dict[str, Any]] | None:
    if not config.catalog_grounding_gate:
        return None
    # An id the session already resolved needs no forced re-read; ids compare case-insensitively.
    seen = {pid.upper() for pid in state.seen_products}
    tokens = find_tokens(text, config.product_id_patterns)
    unseen = [t for t in tokens if t.upper() not in seen]
    if len(unseen) < len(tokens):
        # Beside an id the session knows, a token under a prefix none of its products carry
        # is a promo code or a spec name.
        prefixes = {_prefix(pid) for pid in seen}
        unseen = [t for t in unseen if _prefix(t) in prefixes]
    # Past the cap the longest ids are read, so spec names and codes a short pattern also
    # matches do not crowd out a full id; the reads keep the message's order.
    kept = set(sorted(unseen, key=len, reverse=True)[: config.max_grounded_product_ids])
    return [{"product_id": t} for t in unseen if t in kept] or None


GROUNDING_RULES: tuple[GroundingRule, ...] = (
    GroundingRule("policy", "search_policies", _policy),
    GroundingRule(
        "orders",
        "get_orders",
        _orders,
        prefetch_intro=lambda _: (
            "Recent orders for this turn, fetched by the host (the same data a get_orders "
            "call returns):"
        ),
    ),
    GroundingRule(
        "catalog",
        "get_product_details",
        _catalog,
        prefetch_intro=lambda args: (
            f"Catalog record for {args['product_id']}, fetched by the host (the same data a "
            "get_product_details call returns):"
        ),
    ),
)
