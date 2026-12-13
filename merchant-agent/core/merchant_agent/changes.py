# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

"""The staged-change guardrails and the in-memory ``ChangeLedger`` the example backends
build on. Guardrails run when a change is staged and again before it is applied.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime

from commerce_common.fencing import truncate_display

from .config import MerchantAgentConfig
from .types import ActorKind, ChangeItem, ChangeKind, ChangeStatus, PricingContext, StagedChange


class GuardrailViolation(ValueError):
    """The change breaks the guardrails; ``violations`` holds one message per rule."""

    def __init__(self, violations: list[str]):
        super().__init__("; ".join(violations))
        self.violations = violations


class ChangeNotApplicable(ValueError):
    """The change id is unknown or not in a state that allows the transition; backends
    also raise it for operations their systems lack. The executor relays the message."""


def check_guardrails(
    kind: ChangeKind, items: list[ChangeItem], config: MerchantAgentConfig
) -> list[str]:
    """Operator-readable messages for every guardrail the items break; empty when the
    change may proceed."""
    violations: list[str] = []
    if len(items) > config.max_items_per_change:
        violations.append(
            f"change touches {len(items)} items and the limit is "
            f"{config.max_items_per_change} per change; stage it as separate changes within "
            "the limit, each approved on its own"
        )
    protected = {name.casefold() for name in config.protected_fields}
    listing_blocked = {name.casefold() for name in config.listing_update_blocked_fields}
    price_bearing = {name.casefold() for name in config.price_bearing_fields}
    seen: set[tuple[str, str]] = set()
    for item in items:
        field = item.field.casefold()
        # The caps below are checked per item and the preview shows one line per item, so
        # a target repeated within a change would pass each cap once per repeat and apply
        # the sum.
        if (item.target, field) in seen:
            violations.append(
                f"'{item.field}' on {item.target} appears more than once in this change — "
                "stage one line per item"
            )
        seen.add((item.target, field))
        if field in protected:
            violations.append(
                f"field '{item.field}' on {item.target} is protected and cannot be "
                "changed by the assistant"
            )
        if kind is ChangeKind.LISTING_UPDATE and field in listing_blocked:
            violations.append(
                f"'{item.field}' cannot be changed through a listing update — stage it as "
                "a price update or inventory action so its own limits apply"
            )
        # A promotion's items are price moves whatever the field is called; they are
        # checked against the promotion cap, other price moves against the per-change cap.
        if field in price_bearing or kind is ChangeKind.PROMOTION:
            before = _as_price(item.before)
            after = _as_price(item.after)
            if after is not None and abs(after - round(after, 2)) > 1e-9:
                violations.append(
                    f"price for {item.target} has more than two decimals ({after}); "
                    "prices are whole cents"
                )
            if after is None:
                violations.append(f"price for {item.target} must be a positive amount")
            elif before is None:
                violations.append(
                    f"price for {item.target} has no grounded current price — "
                    "the movement cap cannot be checked"
                )
            else:
                delta_pct = abs(after - before) / before * 100
                if kind is ChangeKind.PROMOTION:
                    if delta_pct > config.max_promotion_discount_pct:
                        violations.append(
                            f"promotion move of {delta_pct:.0f}% on {item.target} exceeds "
                            f"the {config.max_promotion_discount_pct:.0f}% promotion limit"
                        )
                elif delta_pct > config.max_price_delta_pct:
                    violations.append(
                        f"price move of {delta_pct:.0f}% on {item.target} exceeds the "
                        f"{config.max_price_delta_pct:.0f}% per-change limit"
                    )
        # Any inventory action that raises the level counts as a restock.
        if kind is ChangeKind.INVENTORY_ACTION:
            added = _as_quantity(item.after) - _as_quantity(item.before)
            if added > config.max_restock_quantity:
                violations.append(
                    f"restock of {added} units on {item.target} exceeds the "
                    f"{config.max_restock_quantity}-unit per-change limit"
                )
        if kind is ChangeKind.CAMPAIGN and field == "budget":
            budget = _as_price(item.after)
            if budget is not None and budget > config.max_campaign_budget:
                violations.append(
                    f"campaign budget of {budget:.0f} exceeds the "
                    f"{config.max_campaign_budget:.0f} per-change limit"
                )
    return violations


def floor_breach_text(target: str, price: float, context: PricingContext) -> str | None:
    """The clause naming ``target``, its price, and the floor that price is under, or
    None when ``context`` reports no floor or the price clears it."""
    if context.min_price is None or price >= context.min_price:
        return None
    basis = context.min_price_basis or "store rule"
    return f"{target}: {price:.2f} is below the floor of {context.min_price:.2f} ({basis})"


def floor_notes(
    kind: ChangeKind,
    items: list[ChangeItem],
    pricing: Mapping[str, PricingContext],
    config: MerchantAgentConfig,
) -> list[str]:
    """A note for the change's ``guardrail_notes`` for each price move below the floor
    its target's pricing context reports. A promotion under the floor still stages; the
    note puts the figure on the preview card. An item whose context is absent from
    ``pricing`` or reports no floor gets no note."""
    price_bearing = {name.casefold() for name in config.price_bearing_fields}
    notes: list[str] = []
    for item in items:
        if item.field.casefold() not in price_bearing and kind is not ChangeKind.PROMOTION:
            continue
        context = pricing.get(item.target)
        after = _as_price(item.after)
        if context is None or after is None:
            continue
        if note := floor_breach_text(item.target, after, context):
            notes.append(note)
    return notes


def _stale_values(
    kind: ChangeKind,
    items: list[ChangeItem],
    live_value: Callable[[ChangeItem], object | None],
    config: MerchantAgentConfig,
) -> list[str]:
    """A message for each item whose live value, as ``live_value`` reports it, is no
    longer the ``before`` the item was staged against. The message quotes the two
    figures only when both are numbers; a text value is catalog content and stays out
    of it. Items for which ``live_value`` returns None go unchecked; a backend returns
    None for a line it applies as a delta or keeps no live value for."""
    price_bearing = {name.casefold() for name in config.price_bearing_fields}
    stale: list[str] = []
    for item in items:
        before, live = item.before, live_value(item)
        if live is None:
            continue
        priced = item.field.casefold() in price_bearing or kind is ChangeKind.PROMOTION
        numeric = all(
            isinstance(v, int | float) and not isinstance(v, bool) for v in (before, live)
        )
        if numeric:
            before, live = float(before), float(live)
            if priced:  # money compares to the cent
                before, live = round(before, 2), round(live, 2)
        if before == live:
            continue
        label = "price" if priced else item.field
        if numeric:
            whole = before.is_integer() and live.is_integer()
            figure = "{:.2f}" if priced or not whole else "{:.0f}"
            stale.append(
                f"{item.target}: staged against {figure.format(before)} but the live {label} "
                f"is {figure.format(live)} — re-stage from the current {label}"
            )
        else:
            stale.append(
                f"{item.target}: the live {label} has changed since this was staged — "
                f"re-stage from the current {label}"
            )
    return stale


def _as_price(value: object) -> float | None:
    try:
        price = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return price if price > 0 else None


def _as_quantity(value: object) -> int:
    try:
        return int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0


class ChangeLedger:
    """In-memory staged-change lifecycle a MerchantBackend can build on. ``stage`` checks
    the guardrails, records the actor, and, given the items' pricing contexts in
    ``pricing``, notes each price staged under its floor; ``apply`` and ``discard`` accept
    only changes that are currently staged; applied and discarded changes stay in the
    ledger as the audit trail."""

    def __init__(self, config: MerchantAgentConfig):
        self._config = config
        self._changes: dict[str, StagedChange] = {}
        self._sequence = 0

    def stage(
        self,
        *,
        kind: ChangeKind,
        summary: str,
        items: list[ChangeItem],
        actor: str,
        actor_kind: ActorKind = ActorKind.OPERATOR,
        currency: str | None = None,
        margin_impact: float | None = None,
        margin_before_pct: float | None = None,
        margin_after_pct: float | None = None,
        guardrail_notes: list[str] | None = None,
        pricing: Mapping[str, PricingContext] | None = None,
    ) -> StagedChange:
        violations = check_guardrails(kind, items, self._config)
        if violations:
            raise GuardrailViolation(violations)
        notes = list(guardrail_notes or [])
        if pricing:
            notes += floor_notes(kind, items, pricing, self._config)
        self._sequence += 1
        change = StagedChange(
            change_id=f"chg-{self._sequence:04d}",
            kind=kind,
            status=ChangeStatus.STAGED,
            # The summary is display text for the preview card, so an overlong one is
            # trimmed rather than refused.
            summary=truncate_display(summary, 200),
            items=items,
            created_at=datetime.now(UTC),
            created_by=actor,
            created_by_kind=actor_kind,
            guardrail_notes=notes,
            currency=currency,
            margin_impact=margin_impact,
            margin_before_pct=margin_before_pct,
            margin_after_pct=margin_after_pct,
        )
        self._changes[change.change_id] = change
        return change

    def get(self, change_id: str) -> StagedChange | None:
        return self._changes.get(change_id)

    def pending(self) -> list[StagedChange]:
        return [c for c in self._changes.values() if c.status is ChangeStatus.STAGED]

    def applied(self) -> list[StagedChange]:
        return [c for c in self._changes.values() if c.status is ChangeStatus.APPLIED]

    def resolved(self) -> list[StagedChange]:
        """Applied and discarded changes, for a portal's audit view."""
        return [c for c in self._changes.values() if c.status is not ChangeStatus.STAGED]

    def apply(
        self,
        change_id: str,
        actor: str,
        *,
        live_value: Callable[[ChangeItem], object | None] | None = None,
    ) -> StagedChange:
        """A backend passes ``live_value``, its lookup of an item's current value, so an
        approval never applies over a value the operator did not see."""
        change = self._require_staged(change_id, "apply")
        # Config may have tightened since the change was staged.
        violations = check_guardrails(change.kind, change.items, self._config)
        if violations:
            raise GuardrailViolation(violations)
        if live_value is not None:
            stale = _stale_values(change.kind, change.items, live_value, self._config)
            if stale:
                raise GuardrailViolation(stale)
        updated = change.model_copy(
            update={
                "status": ChangeStatus.APPLIED,
                "applied_at": datetime.now(UTC),
                "applied_by": actor,
            }
        )
        self._changes[change_id] = updated
        return updated

    def discard(
        self, change_id: str, actor: str, actor_kind: ActorKind = ActorKind.OPERATOR
    ) -> StagedChange:
        change = self._require_staged(change_id, "discard")
        updated = change.model_copy(
            update={
                "status": ChangeStatus.DISCARDED,
                "discarded_at": datetime.now(UTC),
                "discarded_by": actor,
                "discarded_by_kind": actor_kind,
            }
        )
        self._changes[change_id] = updated
        return updated

    def _require_staged(self, change_id: str, action: str) -> StagedChange:
        change = self._changes.get(change_id)
        if change is None:
            raise ChangeNotApplicable(f"no change with id {change_id!r} to {action}")
        if change.status is not ChangeStatus.STAGED:
            raise ChangeNotApplicable(
                f"change {change_id} is {change.status.value}, not staged — nothing to {action}"
            )
        return change
