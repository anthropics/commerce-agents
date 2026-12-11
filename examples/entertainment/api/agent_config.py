# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

"""The ACME Tickets deployment's two agent configs."""

from __future__ import annotations

from demo_common import host_approval_default
from merchant_agent import MerchantAgentConfig
from shopping_agent import ShoppingAgentConfig

_MERCHANT_DEFAULTS = MerchantAgentConfig()

# The itemized fee lines and the face value: the fee breakdown is a disclosure, and face
# value moves only through the price-update path that keeps the itemization summing to
# the sticker price.
_PROTECTED_FIELDS = (
    "service_fee_usd",
    "facility_fee_usd",
    "processing_fee_usd",
    "face_price_usd",
)


def build_shopping_config() -> ShoppingAgentConfig:
    return ShoppingAgentConfig(
        brand_name="ACME Tickets",
        assistant_name="ACME Assistant",
        brand_voice=(
            "knows the room: upfront about fees and about what is left, and never in a hurry "
            "to sell"
        ),
        domain_rules=(
            "In your text and in every component field, name only neighborhoods, "
            "landmarks, and public spaces; describe the kind of place instead of naming a "
            "real venue or business.",
            "Account values in the Session context block (tickets held, holds, waitlist "
            "places, transfers) are computed by the store's systems: report them as given, "
            "and do not promise an entitlement the context or a tool result does not state.",
        ),
        enable_disclosures=True,
        # Matches the engine's per-event hold cap.
        max_quantity_per_item=8,
    )


def build_merchant_config(store_name: str) -> MerchantAgentConfig:
    return MerchantAgentConfig(
        brand_name=store_name,
        require_host_approval=host_approval_default(),
        approval_surface="the Approve button on the change preview card",
        protected_fields=_MERCHANT_DEFAULTS.protected_fields + _PROTECTED_FIELDS,
    )
