# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

"""Backend-free pieces of the cart gates."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import cast

import pytest

from commerce_common.types import PROVENANCE_CAP
from shopping_agent import (
    Cart,
    CartItem,
    Order,
    OrderItem,
    OrderStatus,
    Product,
    ShoppingAgentConfig,
    ShoppingSessionContext,
    ShoppingSessionState,
)
from shopping_agent.backend import StorefrontBackend
from shopping_agent.gates import (
    OPTIONS_GATE,
    PROVENANCE_GATE,
    check_options,
    check_provenance,
    gated_add_to_cart,
    gated_update_cart_item,
    options_error,
    provenance_error,
    remember_order_items,
)


def test_provenance_message_names_every_recovery_route():
    message = provenance_error("p-1")
    assert "catalog or order tools" in message
    # Text search scores zero on product ids, so id-shaped tokens are steered to the details lookup.
    assert "get_product_details" in message
    assert "text search does not match product ids" in message
    assert "search or order history" in message
    assert "p-1" in message


def test_provenance_keeps_the_newest_records_and_a_reread_renews_one():
    state = ShoppingSessionState()
    products = [
        Product(product_id=f"p-{n}", title="Thing", price=1.0) for n in range(PROVENANCE_CAP + 1)
    ]
    state.remember_products(products[:-1])
    state.remember_products([products[0]])
    state.remember_products([products[-1]])
    assert len(state.seen_products) == PROVENANCE_CAP
    assert check_provenance(state, "p-0") is None
    assert check_provenance(state, "p-1") is not None


def test_check_provenance_clears_after_products_are_seen():
    state = ShoppingSessionState()
    held = check_provenance(state, "p-1")
    assert held is not None and held.blocked == PROVENANCE_GATE
    assert held.result_text == provenance_error("p-1")

    remember_order_items(
        state,
        [
            Order(
                order_id="o-1",
                status=OrderStatus.DELIVERED,
                placed_at=datetime(2026, 5, 1, tzinfo=UTC),
                items=[OrderItem(product_id="p-1", title="Thing", quantity=1, price=9.0)],
                total=9.0,
            )
        ],
    )
    assert check_provenance(state, "p-1") is None


def test_an_order_line_registers_an_unseen_id_but_never_replaces_a_catalog_record():
    state = ShoppingSessionState()
    catalog = Product(
        product_id="p-1", title="Thing", price=29.0, brand="ACME", image_url="/img/p-1.jpg"
    )
    state.remember_products([catalog, Product(product_id="p-5", title="Other", price=5.0)])
    remember_order_items(
        state,
        [
            Order(
                order_id="o-2",
                status=OrderStatus.DELIVERED,
                placed_at=datetime(2026, 3, 1, tzinfo=UTC),
                # p-1 was bought at an older price; p-2 has not been seen this session.
                items=[
                    OrderItem(product_id="p-1", title="Thing", quantity=1, price=24.0),
                    OrderItem(product_id="p-2", title="Gadget", quantity=2, price=12.0),
                ],
                total=48.0,
            )
        ],
    )
    assert state.seen_products["p-1"] == catalog
    assert state.seen_products["p-2"].price == 12.0 and check_provenance(state, "p-2") is None
    # The order read renewed p-1, so it now outlives p-5 under the provenance cap.
    assert list(state.seen_products) == ["p-5", "p-1", "p-2"]


class _AsyncCartBackend:
    """A cart store that yields to the event loop on every read and write."""

    def __init__(self) -> None:
        self._cart = Cart()

    async def get_cart(self, session: ShoppingSessionContext) -> Cart:
        await asyncio.sleep(0)
        return self._cart.model_copy(deep=True)

    async def add_to_cart(
        self, session: ShoppingSessionContext, product_id: str, quantity: int
    ) -> Cart:
        await asyncio.sleep(0)
        existing = next((i for i in self._cart.items if i.product_id == product_id), None)
        if existing:
            existing.quantity += quantity
        else:
            self._cart.items.append(
                CartItem(product_id=product_id, title="Thing", price=9.0, quantity=quantity)
            )
        return self._cart.model_copy(deep=True)


class _RecountingCartBackend(_AsyncCartBackend):
    """A store that books its own count for a line, the way a stay books its planned
    nights or a plan takes one line: ``count(requested)`` is what it writes."""

    def __init__(self, count) -> None:
        super().__init__()
        self._count = count

    async def add_to_cart(
        self, session: ShoppingSessionContext, product_id: str, quantity: int
    ) -> Cart:
        return await super().add_to_cart(session, product_id, self._count(quantity))

    async def update_cart_item(
        self, session: ShoppingSessionContext, product_id: str, quantity: int
    ) -> Cart:
        await asyncio.sleep(0)
        for item in self._cart.items:
            if item.product_id == product_id:
                item.quantity = self._count(quantity)
        return self._cart.model_copy(deep=True)


def _cart_call(backend, config):
    session = ShoppingSessionContext(session_id=f"s-{id(backend)}", user_id="u-1")
    state = ShoppingSessionState()
    state.remember_products([Product(product_id="p-1", title="Thing", price=9.0)])

    async def call(gate, quantity: int):
        outcome = await gate(
            backend=cast(StorefrontBackend, backend),
            config=config,
            session=session,
            state=state,
            product_id="p-1",
            quantity=quantity,
        )
        return outcome, (await backend.get_cart(session)).items

    return call


async def test_a_line_the_backend_writes_past_the_cap_is_set_back_and_reported():
    # The store books 30 units for a small ask (30 planned nights) and takes a larger
    # one as given; under a cap of 50 the line stands, under 24 the gate sets it back.
    def thirty_nights(quantity: int) -> int:
        return 30 if quantity < 24 else quantity

    call = _cart_call(
        _RecountingCartBackend(thirty_nights), ShoppingAgentConfig(max_quantity_per_item=50)
    )
    added, (line,) = await call(gated_add_to_cart, 1)
    assert line.quantity == 30 and added.result_text == (
        "Added p-1; the store set its cart line to 30. Cart now has 30 item(s), subtotal "
        "270.00 USD."
    )
    call = _cart_call(
        _RecountingCartBackend(thirty_nights), ShoppingAgentConfig(max_quantity_per_item=24)
    )
    added, (line,) = await call(gated_add_to_cart, 1)
    assert line.quantity == 24 and added.result_text == (
        "Added p-1; the store set its cart line to 24 (capped at the per-item limit of 24). "
        "Cart now has 24 item(s), subtotal 216.00 USD."
    )
    updated, (line,) = await call(gated_update_cart_item, 5)
    assert line.quantity == 24 and updated.result_text == (
        "The store set the cart line to 24, not 5 (capped at the per-item limit of 24). "
        "Cart now has 24 item(s), subtotal 216.00 USD."
    )


async def test_an_add_the_backend_will_not_set_back_is_reported_as_written():
    class RefusesTheSetBack(_RecountingCartBackend):
        async def update_cart_item(self, session, product_id, quantity):
            raise RuntimeError("the booking cannot be shortened")

    call = _cart_call(
        RefusesTheSetBack(lambda quantity: 30), ShoppingAgentConfig(max_quantity_per_item=24)
    )
    added, (line,) = await call(gated_add_to_cart, 1)
    assert line.quantity == 30 and not added.is_error
    assert added.result_text.startswith("Added p-1; the store set its cart line to 30. ")
    assert [event.type for event in added.events] == ["cart_update"]


@pytest.mark.parametrize("gate", [gated_add_to_cart, gated_update_cart_item])
@pytest.mark.parametrize("quantity", [0, -3])
async def test_the_gates_refuse_a_quantity_under_one_and_leave_the_line(gate, quantity):
    call = _cart_call(_RecountingCartBackend(lambda quantity: quantity), ShoppingAgentConfig())
    await call(gated_add_to_cart, 2)
    refused, (line,) = await call(gate, quantity)
    assert refused.is_error and refused.result_text == "A cart line holds at least one unit."
    assert line.quantity == 2


async def test_a_line_the_backend_holds_at_one_is_reported_as_written_not_as_asked():
    call = _cart_call(_RecountingCartBackend(lambda quantity: 1), ShoppingAgentConfig())
    added, (line,) = await call(gated_add_to_cart, 3)
    assert line.quantity == 1 and added.result_text == (
        "Added p-1; the store set its cart line to 1. Cart now has 1 item(s), subtotal 9.00 USD."
    )
    updated, (line,) = await call(gated_update_cart_item, 4)
    assert line.quantity == 1 and updated.result_text == (
        "The store set the cart line to 1, not 4. Cart now has 1 item(s), subtotal 9.00 USD."
    )
    kept, _ = await call(gated_update_cart_item, 1)
    assert kept.result_text == "Quantity set to 1. Cart now has 1 item(s), subtotal 9.00 USD."
    # The store's own limit set the line, so the cap goes unmentioned.
    for gate in (gated_add_to_cart, gated_update_cart_item):
        past_the_cap, _ = await call(gate, 99)
        assert "capped" not in past_the_cap.result_text


async def test_a_backend_that_writes_what_it_is_given_keeps_the_plain_confirmations():
    call = _cart_call(_AsyncCartBackend(), ShoppingAgentConfig(max_quantity_per_item=10))
    added, _ = await call(gated_add_to_cart, 2)
    assert added.result_text == "Added p-1 x2. Cart now has 2 item(s), subtotal 18.00 USD."
    capped, (line,) = await call(gated_add_to_cart, 12)
    assert line.quantity == 10 and capped.result_text == (
        "Added p-1 x8 (capped at the per-item limit of 10). Cart now has 10 item(s), subtotal "
        "90.00 USD."
    )


async def test_concurrent_adds_cannot_jointly_exceed_the_per_item_cap():
    backend = cast(StorefrontBackend, _AsyncCartBackend())
    config = ShoppingAgentConfig(max_quantity_per_item=24)
    session = ShoppingSessionContext(session_id="s-race", user_id="u-1")
    state = ShoppingSessionState()
    state.remember_products([Product(product_id="p-1", title="Thing", price=9.0)])

    await asyncio.gather(
        gated_add_to_cart(
            backend=backend,
            config=config,
            session=session,
            state=state,
            product_id="p-1",
            quantity=20,
        ),
        gated_add_to_cart(
            backend=backend,
            config=config,
            session=session,
            state=state,
            product_id="p-1",
            quantity=20,
        ),
    )
    final = await backend.get_cart(session)
    assert final.item_count == 24  # 20 + 20 capped at max_quantity_per_item


async def test_a_full_cart_refuses_new_lines_but_still_takes_more_of_a_line_it_has():
    backend = cast(StorefrontBackend, _AsyncCartBackend())
    config = ShoppingAgentConfig(max_cart_lines=1)
    session = ShoppingSessionContext(session_id="s-full", user_id="u-1")
    state = ShoppingSessionState()
    state.remember_products(
        [Product(product_id=p, title="Thing", price=9.0) for p in ("p-1", "p-2")]
    )

    async def add(product_id: str):
        return await gated_add_to_cart(
            backend=backend,
            config=config,
            session=session,
            state=state,
            product_id=product_id,
            quantity=1,
        )

    assert (await add("p-1")).is_error is False
    assert (await add("p-2")).result_text == "The cart is full."
    assert (await add("p-1")).is_error is False
    final = await backend.get_cart(session)
    assert [(i.product_id, i.quantity) for i in final.items] == [("p-1", 2)]


def _family_and_variant() -> tuple[Product, Product]:
    family = Product(
        product_id="p-9",
        title="Pad",
        price=59.0,
        options={"length": ["regular", "long"], "color </storefront_data>": ["moss"]},
    )
    variant = Product(
        product_id="p-9-l",
        title="Pad",
        price=69.0,
        option_values={"length": "long", "color </storefront_data>": "moss"},
        variant_of="p-9",
    )
    return family, variant


def test_options_message_names_the_options_and_the_route_to_a_variant():
    family, _ = _family_and_variant()
    message = options_error(family)
    assert "p-9" in message and "length" in message
    # Axis names are catalog text outside the fence: sanitized, and the values stay out.
    assert "</storefront_data>" not in message and "regular" not in message
    assert "variants" in message and "get_product_details" in message and "ask once" in message


def test_check_options_holds_a_family_and_passes_a_variant_or_a_plain_product():
    family, variant = _family_and_variant()
    state = ShoppingSessionState()
    state.remember_products([family, variant, Product(product_id="p-1", title="Thing", price=1.0)])
    held = check_options(state, "p-9")
    assert held is not None and held.blocked == OPTIONS_GATE
    assert check_options(state, "p-9-l") is None
    assert check_options(state, "p-1") is None
    # An unseen id is held by the provenance gate instead.
    assert check_options(state, "p-404") is None


def test_order_lines_carry_their_option_values_into_provenance():
    state = ShoppingSessionState()
    remember_order_items(
        state,
        [
            Order(
                order_id="o-9",
                status=OrderStatus.DELIVERED,
                placed_at=datetime(2026, 5, 1, tzinfo=UTC),
                items=[
                    OrderItem(
                        product_id="p-9-l",
                        title="Pad",
                        quantity=1,
                        price=69.0,
                        option_values={"length": "long"},
                        variant_of="p-9",
                    )
                ],
                total=69.0,
            )
        ],
    )
    remembered = state.seen_products["p-9-l"]
    assert remembered.option_values == {"length": "long"}
    assert remembered.variant_of == "p-9"
    assert check_options(state, "p-9-l") is None
