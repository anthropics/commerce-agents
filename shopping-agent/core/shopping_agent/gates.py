# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

"""The cart gates. A cart write accepts only product ids that catalog or order tools
returned this session (or lines already in the cart), holds an add of a product that
still has options to choose and points at its variants, refuses a quantity under one,
caps the resulting line at the config's limit even when the backend counts the quantity
its own way (nights, seats), and confirms from the line the backend wrote; writes for one
session are serialized because a turn's tool calls run concurrently.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Sequence

from commerce_common.streaming import AgentEvent, ToolOutcome

from .backend import StorefrontBackend
from .config import ShoppingAgentConfig
from .fencing import STOREFRONT_FENCE
from .serialization import cart_payload, cart_summary
from .types import (
    Cart,
    CartItem,
    Order,
    Product,
    ShoppingSessionContext,
    ShoppingSessionState,
)

logger = logging.getLogger(__name__)

PROVENANCE_GATE = "provenance"
OPTIONS_GATE = "options"


def provenance_error(product_id: str) -> str:
    # get_product_details comes first in the hint: text search does not match ids, and
    # an empty search reads to the model as proof the product does not exist.
    return (
        f"product_id {product_id} was not returned by catalog or order tools in this "
        "session. Resolve it first: call get_product_details with this exact id (text "
        "search does not match product ids), or find it via search or order history, "
        "then add it using a product_id from those results."
    )


def check_provenance(state: ShoppingSessionState, product_id: str) -> ToolOutcome | None:
    """The held outcome when ``product_id`` has no session provenance, else None."""
    if product_id in state.seen_products:
        return None
    return ToolOutcome.held(PROVENANCE_GATE, provenance_error(product_id))


def options_error(product: Product) -> str:
    # Option names are catalog text arriving outside the fence: sanitized and kept
    # short. The values themselves are in the fenced record the model already holds.
    names = STOREFRONT_FENCE.sanitize_text(", ".join(product.options), max_chars=60)
    return (
        f"product_id {product.product_id} has options still to choose ({names}), so the "
        "cart takes one of its variants. Settle each option from what the customer said "
        "or the customer's profile, ask once with the values as chips when one is still "
        "open, then add the matching variant's product_id from the variants "
        "get_product_details returns for this id."
    )


def check_options(state: ShoppingSessionState, product_id: str) -> ToolOutcome | None:
    """The held outcome when the record for ``product_id`` is a family with options
    still to choose; its variants are what the cart takes."""
    product = state.seen_products.get(product_id)
    if product is None or not product.has_options:
        return None
    return ToolOutcome.held(OPTIONS_GATE, options_error(product))


def remember_order_items(state: ShoppingSessionState, orders: Sequence[Order]) -> None:
    """Items on the customer's own orders count as provenance, so a reorder needs no
    search. An order line is a snapshot at purchase time (its price then, no image or
    stock): it registers an id the session has not seen and renews one it has, but never
    replaces the catalog record already held, which is what cards render from."""
    state.remember_products(
        [
            state.seen_products.get(item.product_id)
            or Product(
                product_id=item.product_id,
                title=item.title,
                price=item.price,
                option_values=item.option_values,
                variant_of=item.variant_of,
            )
            for order in orders
            for item in order.items
        ]
    )


# The gates read the cart, compute, then write; a second mutation for the same session
# in the same gather must not interleave with that. Locks live only while held.
_cart_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


def _cart_lock(session: ShoppingSessionContext) -> asyncio.Lock:
    lock = _cart_locks.get(session.session_id)
    if lock is None:
        lock = _cart_locks[session.session_id] = asyncio.Lock()
    return lock


def _written(text: str, cart: Cart) -> ToolOutcome:
    return ToolOutcome(
        f"{text} Cart now has {cart_summary(cart)}.", [AgentEvent.cart_update(cart_payload(cart))]
    )


def _line(cart: Cart, product_id: str) -> CartItem | None:
    return next((item for item in cart.items if item.product_id == product_id), None)


def _check_floor(quantity: int) -> ToolOutcome | None:
    return ToolOutcome.error("A cart line holds at least one unit.") if quantity < 1 else None


def _capped(held_back: bool, line: CartItem | None, max_quantity: int) -> str:
    """The clause naming the cap, when the cap is what set the line."""
    if not held_back or (line is not None and line.quantity != max_quantity):
        return ""
    return f" (capped at the per-item limit of {max_quantity})"


async def _line_within_cap(
    backend: StorefrontBackend,
    session: ShoppingSessionContext,
    cart: Cart,
    product_id: str,
    max_quantity: int,
) -> tuple[Cart, CartItem | None, bool]:
    """The line the backend wrote for ``product_id``, set back to ``max_quantity`` when
    the backend's own reading of the quantity (nights, seats) took it past the cap; the
    flag says the gate set it back and the backend kept to that. The first write stands
    when the backend refuses the second, so the line comes back as written."""
    line = _line(cart, product_id)
    if line is None or line.quantity <= max_quantity:
        return cart, line, False
    try:
        cart = await backend.update_cart_item(session, product_id, max_quantity)
    except Exception:
        logger.warning("the cart line for %s stays past the cap", product_id, exc_info=True)
        return cart, line, False
    line = _line(cart, product_id)
    return cart, line, line is not None and line.quantity <= max_quantity


async def gated_add_to_cart(
    *,
    backend: StorefrontBackend,
    config: ShoppingAgentConfig,
    session: ShoppingSessionContext,
    state: ShoppingSessionState,
    product_id: str,
    quantity: int,
) -> ToolOutcome:
    if held := (
        _check_floor(quantity)
        or check_provenance(state, product_id)
        or check_options(state, product_id)
    ):
        return held
    max_quantity = config.max_quantity_per_item
    async with _cart_lock(session):
        current = await backend.get_cart(session)
        existing = _line(current, product_id)
        if existing is None and len(current.items) >= config.max_cart_lines:
            return ToolOutcome.error("The cart is full.")
        before = existing.quantity if existing else 0
        allowed = min(quantity, max(0, max_quantity - before))
        if allowed <= 0:
            return ToolOutcome.error(
                f"This item is already at the per-item limit of {max_quantity}."
            )
        cart = await backend.add_to_cart(session, product_id, allowed)
        cart, line, set_back = await _line_within_cap(
            backend, session, cart, product_id, max_quantity
        )
    capped = _capped(allowed < quantity or set_back, line, max_quantity)
    # The confirmation names the id only: titles are catalog text and stay inside fences.
    # It quotes the line the backend wrote, which may count the add its own way.
    if line is None or line.quantity == before + allowed:
        return _written(f"Added {product_id} x{allowed}{capped}.", cart)
    return _written(
        f"Added {product_id}; the store set its cart line to {line.quantity}{capped}.", cart
    )


async def gated_update_cart_item(
    *,
    backend: StorefrontBackend,
    config: ShoppingAgentConfig,
    session: ShoppingSessionContext,
    state: ShoppingSessionState,
    product_id: str,
    quantity: int,
) -> ToolOutcome:
    if refused := _check_floor(quantity):
        return refused
    max_quantity = config.max_quantity_per_item
    applied = min(quantity, max_quantity)
    async with _cart_lock(session):
        if held := await _check_provenance_or_cart(backend, session, state, product_id):
            return held
        cart = await backend.update_cart_item(session, product_id, applied)
        cart, line, set_back = await _line_within_cap(
            backend, session, cart, product_id, max_quantity
        )
    if line is None:
        return ToolOutcome.error(f"{product_id} is not in the cart; there is no line to update.")
    capped = _capped(applied < quantity or set_back, line, max_quantity)
    if line.quantity == applied:
        return _written(f"Quantity set to {applied}{capped}.", cart)
    return _written(f"The store set the cart line to {line.quantity}, not {applied}{capped}.", cart)


async def gated_remove_from_cart(
    *,
    backend: StorefrontBackend,
    session: ShoppingSessionContext,
    state: ShoppingSessionState,
    product_id: str,
) -> ToolOutcome:
    async with _cart_lock(session):
        if held := await _check_provenance_or_cart(backend, session, state, product_id):
            return held
        cart = await backend.remove_from_cart(session, product_id)
    return _written("Removed.", cart)


async def _check_provenance_or_cart(
    backend: StorefrontBackend,
    session: ShoppingSessionContext,
    state: ShoppingSessionState,
    product_id: str,
) -> ToolOutcome | None:
    """Update and remove also accept a line already in the cart, which may predate the
    session; the cart is fetched only when provenance alone does not pass."""
    if check_provenance(state, product_id) is None:
        return None
    current = await backend.get_cart(session)
    if any(item.product_id == product_id for item in current.items):
        return None
    return ToolOutcome.held(PROVENANCE_GATE, provenance_error(product_id))
