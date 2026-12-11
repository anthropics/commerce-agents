# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

"""The ACME Mobile deployment's two agent configs."""

from __future__ import annotations

from demo_common import host_approval_default
from merchant_agent import MerchantAgentConfig
from shopping_agent import ShoppingAgentConfig

_MERCHANT_DEFAULTS = MerchantAgentConfig()

# Regulated line items the assistant may never stage an edit to. The guardrail matches
# field names exactly, so each item's _usd spelling is listed as well.
_PROTECTED_FIELDS = (
    "activation_fee",
    "activation_fee_usd",
    "network_compliance_surcharge",
    "network_compliance_surcharge_usd",
    "regulatory_fee",
    "regulatory_fee_usd",
    "price_guarantee",
)


def build_shopping_config() -> ShoppingAgentConfig:
    return ShoppingAgentConfig(
        brand_name="ACME Mobile",
        assistant_name="ACME Assistant",
        brand_voice=(
            "plainspoken and precise — explains the bill like a good engineer, allergic to "
            "fine-print surprises"
        ),
        enable_disclosures=True,
        # The lineup is small and plan comparisons need every plan in one search.
        max_search_results=25,
    )


def build_merchant_config(store_name: str) -> MerchantAgentConfig:
    return MerchantAgentConfig(
        brand_name=store_name,
        require_host_approval=host_approval_default(),
        approval_surface="the Approve button on the change preview card",
        protected_fields=_MERCHANT_DEFAULTS.protected_fields + _PROTECTED_FIELDS,
    )
