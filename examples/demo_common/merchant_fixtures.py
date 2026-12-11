# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

"""Helpers the mock merchant backends share: fixture loading, the daily-metrics window
arithmetic, listing lookup and filtering, campaign changes, and the promotion-window
bookkeeping the portals chart. Vertical arithmetic (what a restock or a promotion means
for stock, rooms, lines, or seats) stays in each mock."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Context, Decimal
from pathlib import Path
from typing import Any

from merchant_agent import (
    ActorKind,
    AlertCounts,
    BusinessSnapshot,
    Campaign,
    CampaignDraft,
    ChangeItem,
    ChangeKind,
    ChangeLedger,
    ChangeNotApplicable,
    ChangeStatus,
    GuardrailViolation,
    InventoryAlert,
    Listing,
    ListingDetails,
    ListingFilters,
    MerchantAgentConfig,
    MetricPoint,
    OrderIssue,
    PricingContext,
    StagedChange,
)
from merchant_agent.changes import floor_breach_text
from shopping_agent import ProductDetails

from .storefront_fixtures import anchored_shift, load_json, weeks_since

DailyRows = list[dict[str, Any]]
# A metric's value over one bucket of daily rows (a single day, or a week of them); None
# when the bucket gives it no value, such as a ratio over a zero total.
BucketValue = Callable[[DailyRows], float | None]

_ID_SEPARATORS = re.compile(r"[\s,;]+")
_BROWSE_QUERIES = {"", "*", "all"}
_LISTING_SORTS: dict[str, Callable[[Listing], Any]] = {
    "stock_asc": lambda listing: listing.stock,
    "price_desc": lambda listing: -listing.price,
    "price_asc": lambda listing: listing.price,
}
# The period names a snapshot or a series answers to, beside an ISO date range.
_PERIOD_DAYS = {
    "last_7_days": 7,
    "last 7 days": 7,
    "7d": 7,
    "last_30_days": 30,
    "last 30 days": 30,
    "30d": 30,
    "last_90_days": 90,
    "last 90 days": 90,
    "90d": 90,
    "quarter": 90,
}
# The draft fields a campaign change carries as items, after status and name on a new one.
_CAMPAIGN_DRAFT_FIELDS = ("budget", "objective", "audience", "copy_text", "starts", "ends")
# The listing statuses that follow the stock level rather than an operator's action.
_STOCK_STATUSES = frozenset({"active", "out_of_stock"})
# Enough digits to round any finite float at a currency's minor unit.
_MONEY_CONTEXT = Context(prec=320, rounding=ROUND_HALF_EVEN)
# Minor-unit exponents from ISO 4217 for the currencies whose exponent is not 2.
_CURRENCIES_BY_EXPONENT = {
    0: "BIF CLP DJF GNF ISK JPY KMF KRW PYG RWF UGX UYI VND VUV XAF XOF XPF",
    3: "BHD IQD JOD KWD LYD OMR TND",
    4: "CLF UYW",
}
_MINOR_UNIT_EXPONENTS = {
    code: exponent for exponent, codes in _CURRENCIES_BY_EXPONENT.items() for code in codes.split()
}


def _shift_day(day: str, delta: timedelta) -> str:
    return (date.fromisoformat(day) + delta).isoformat()


def load_campaigns(data_dir: Path) -> dict[str, Campaign]:
    raw = load_json(data_dir, "merchant_campaigns.json")
    delta = anchored_shift(raw)
    campaigns = {}
    for row in raw["campaigns"]:
        shifted = {key: _shift_day(row[key], delta) for key in ("starts", "ends") if row.get(key)}
        campaigns[row["campaign_id"]] = Campaign.model_validate(row | shifted)
    return campaigns


def load_issues(data_dir: Path) -> list[OrderIssue]:
    raw = load_json(data_dir, "merchant_messages.json")
    delta = anchored_shift(raw)
    issues = []
    for row in raw["issues"]:
        issue = OrderIssue.model_validate(row)
        if issue.opened_at is not None:
            issue = issue.model_copy(update={"opened_at": issue.opened_at + delta})
        issues.append(issue)
    return issues


def _rebase(rows: DailyRows, key: str) -> DailyRows:
    """A dated series shifted so its last row lands in the week before today; the
    series was written as if the day after its last row were today."""
    if not rows:
        return rows
    delta = weeks_since(date.fromisoformat(rows[-1][key]) + timedelta(days=1))
    if not delta:
        return rows
    return [{**row, key: _shift_day(row[key], delta)} for row in rows]


def rebase_daily(rows: DailyRows) -> DailyRows:
    return _rebase(rows, "date")


def rebase_weeks(rows: DailyRows) -> DailyRows:
    return _rebase(rows, "week_start")


def window_for_period(
    rows: DailyRows, period: str | None, default: str = "last_7_days"
) -> tuple[DailyRows, DailyRows, str, str | None]:
    """The rows for a period (7, 30, or 90 days by name, or an ISO date range the rows
    cover) plus the prior window of the same length, the period's label, and a note. A
    period the rows cannot answer falls back to ``default``, one of the period names,
    and the note says whether the period went unrecognized or the rows hold no data for
    it; the note is None otherwise, and when no period was asked for."""
    if default not in _PERIOD_DAYS:
        raise ValueError(f"default must be one of the period names, not {default!r}")
    fallback = f"showing the last {_PERIOD_DAYS[default]} days"
    cleaned = (period or "").strip().lower()
    note = None
    if "/" in cleaned:
        try:
            start_text, end_text = cleaned.split("/", 1)
            start = date.fromisoformat(start_text.strip())
            end = date.fromisoformat(end_text.strip())
        except ValueError:
            pass
        else:
            selected = [r for r in rows if start <= date.fromisoformat(r["date"]) <= end]
            if selected:
                days = len(selected)
                end_index = rows.index(selected[-1]) + 1
                prior = rows[max(0, end_index - 2 * days) : end_index - days]
                return selected, prior, f"{selected[0]['date']}/{selected[-1]['date']}", None
            note = f"no data for that period; {fallback}"
    if note is None and cleaned and cleaned not in _PERIOD_DAYS:
        note = f"period not recognized; {fallback}"
    days = min(_PERIOD_DAYS.get(cleaned, _PERIOD_DAYS[default]), len(rows))
    current = rows[-days:]
    prior = rows[-2 * days : -days]
    return current, prior, f"{current[0]['date']}/{current[-1]['date']}", note


def metric_window(rows: DailyRows, period: str | None) -> tuple[DailyRows, DailyRows, str]:
    """:func:`window_for_period` without its note, falling back to the last 7 days."""
    current, prior, label, _ = window_for_period(rows, period)
    return current, prior, label


def change_pct(current: float, prior: float) -> float | None:
    if prior <= 0:
        return None
    return round((current - prior) / prior * 100, 1)


def bucket_total(column: str) -> BucketValue:
    """A metric read as one column's total over the bucket, to two decimals."""
    return lambda rows: round(sum(row[column] for row in rows), 2)


def bucket_ratio(numerator: str, denominator: str, *, pct: bool = False) -> BucketValue:
    """A metric recomputed from two column totals over the bucket rather than averaged
    across its days; None when the denominator totals zero."""

    def value(rows: DailyRows) -> float | None:
        over = sum(row[denominator] for row in rows)
        if not over:
            return None
        ratio = sum(row[numerator] for row in rows) / over
        return round(ratio * 100, 2) if pct else round(ratio, 2)

    return value


def bucket_points(rows: DailyRows, value_for: BucketValue, granularity: str) -> list[MetricPoint]:
    """One point per day, or per seven rows when ``granularity`` is week, dated by the
    bucket's first row. A bucket the metric has no value for is left out rather than
    pointed at zero."""
    size = 7 if granularity == "week" else 1
    points = []
    for start in range(0, len(rows), size):
        bucket = rows[start : start + size]
        if (value := value_for(bucket)) is not None:
            points.append(MetricPoint(date=bucket[0]["date"], value=value))
    return points


def untracked_note(metric_known: bool, segment: str | None, segment_known: bool) -> str | None:
    """The note ``query_metrics`` puts on an empty series in place of a stand-in figure:
    the metric is not one the store tracks, or the segment is not one it breaks that
    metric out by. None when the store can answer."""
    if not metric_known:
        return "the store does not report this metric"
    if segment is not None and not segment_known:
        return "the store does not report this metric by that segment"
    return None


def daily_series(
    rows: DailyRows,
    value_for: BucketValue | None,
    granularity: str,
    *,
    segment: str | None = None,
    by_segment: BucketValue | None = None,
) -> tuple[list[MetricPoint], str | None]:
    """The points ``query_metrics`` answers from daily rows and the note that stands in
    for them. ``value_for`` reads the metric (None for one the store does not track);
    ``by_segment`` reads the one series the rows split that metric out by, and is None
    when ``segment`` names a split the rows lack. The points are empty whenever there
    is a note."""
    note = untracked_note(value_for is not None, segment, by_segment is not None)
    reader = by_segment or value_for
    points = [] if reader is None or note else bucket_points(rows, reader, granularity)
    return points, note


def margin_pct(price: float, unit_cost: float) -> float:
    return round((price - unit_cost) / price * 100, 1)


def round_money(amount: float, currency: str) -> float:
    """``amount`` at the currency's minor unit (two decimals for a code the table lacks),
    ties to the even digit, so a price derived from a percentage stages at the precision
    the currency settles in. An infinite amount comes back as is, for the range check to
    refuse."""
    if not math.isfinite(amount):
        return amount
    quantum = Decimal(1).scaleb(-_MINOR_UNIT_EXPONENTS.get(currency.upper(), 2))
    return float(Decimal(str(amount)).quantize(quantum, context=_MONEY_CONTEXT))


def alert_counts(
    alerts: Iterable[InventoryAlert], issues: list[Any], ledger: ChangeLedger
) -> AlertCounts:
    alerts = list(alerts)
    return AlertCounts(
        low_stock=sum(1 for alert in alerts if alert.kind == "low_stock"),
        slow_movers=sum(1 for alert in alerts if alert.kind == "slow_mover"),
        order_issues=len(issues),
        pending_changes=len(ledger.pending()),
    )


def snapshot_of(
    rows: DailyRows,
    period: str | None,
    *,
    sales_key: str = "sales",
    orders_key: str = "orders",
    currency: str,
    alerts: AlertCounts,
) -> BusinessSnapshot:
    """The period's totals and their change against the prior window, from daily rows
    carrying a sales figure, an order count, and traffic under the given keys."""
    current, prior, label, note = window_for_period(rows, period)
    sales = round(sum(r[sales_key] for r in current), 2)
    orders = sum(r[orders_key] for r in current)
    traffic = sum(r["traffic"] for r in current)
    prior_sales = round(sum(r[sales_key] for r in prior), 2) if prior else 0.0
    prior_orders = sum(r[orders_key] for r in prior) if prior else 0
    prior_traffic = sum(r["traffic"] for r in prior) if prior else 0
    conversion = round(orders / traffic * 100, 2) if traffic else None
    prior_conversion = round(prior_orders / prior_traffic * 100, 2) if prior_traffic else None
    return BusinessSnapshot(
        period=label,
        compare_to=f"{prior[0]['date']}/{prior[-1]['date']}" if prior else None,
        sales=sales,
        orders=orders,
        traffic=traffic,
        conversion_rate=conversion,
        average_order_value=round(sales / orders, 2) if orders else None,
        sales_change_pct=change_pct(sales, prior_sales),
        orders_change_pct=change_pct(orders, prior_orders),
        traffic_change_pct=change_pct(traffic, prior_traffic),
        conversion_change_pct=change_pct(conversion, prior_conversion)
        if conversion is not None and prior_conversion
        else None,
        currency=currency,
        alerts=alerts,
        note=note,
    )


def promotion_targets(products: Iterable[ProductDetails]) -> list[ProductDetails]:
    """The records a promotion prices: each plain product, and every variant of a family,
    once each, in the order named."""
    targets: list[ProductDetails] = []
    for product in products:
        for target in product.variants or [product]:
            if target not in targets:
                targets.append(target)
    return targets


def family_pricing_context(
    family: ProductDetails, variants: list[PricingContext], config: MerchantAgentConfig
) -> PricingContext:
    """A family's pricing context: the caps and the lowest variant price on the family row,
    one context per variant beneath it. Cost and margin live on the variants."""
    return PricingContext(
        listing_id=family.product_id,
        current_price=min((v.current_price for v in variants), default=family.price),
        currency=family.currency,
        max_price_delta_pct=config.max_price_delta_pct,
        max_promotion_discount_pct=config.max_promotion_discount_pct,
        variants=variants,
    )


# Content a variant shares with its family in these catalogs; an edit to it names the family.
FAMILY_CONTENT_FIELDS = frozenset({"title", "short_description", "long_description", "category"})


def refuse_outside_range(listing_id: str, new_price: float, context: PricingContext) -> None:
    """Raise when a new price falls outside the range ``get_pricing_context`` reported; the
    percentage caps are the guardrail's, the floor and ceiling are the backend's."""
    if under := floor_breach_text(listing_id, new_price, context):
        raise ChangeNotApplicable(f"{under}.")
    if context.max_price is not None and new_price > context.max_price:
        raise ChangeNotApplicable(
            f"{listing_id}: {new_price:.2f} is above the ceiling of {context.max_price:.2f}."
        )


def listing_field(listing: ListingDetails, name: str) -> Any:
    """The value a listing update to ``name`` would replace: the listing's own field of
    that name, or else its attribute. ``stage_listing_update`` stages it as the item's
    ``before`` and ``apply_change`` reads it again as the live value."""
    if name in type(listing).model_fields:
        return getattr(listing, name)
    return listing.attributes.get(name)


def live_item_value(
    item: ChangeItem,
    *,
    campaigns: Mapping[str, Campaign],
    listing: Callable[[str], ListingDetails | None],
    delta_fields: Collection[str],
    price_fields: Collection[str] = (),
) -> Any:
    """The value ``apply_change`` checks an item against. A campaign line reads the
    campaign record; a line in ``delta_fields`` (stock, rooms, seats) is applied as a
    delta and reads as None, so it applies unchecked; a line in ``price_fields`` reads
    the listing's live price under whatever name the vertical stages it; any other line
    reads the listing field it was staged from, except that a status only stock has moved
    reads as None. A target that is neither a campaign nor a listing (a campaign not yet
    created) reads as None."""
    if (campaign := campaigns.get(item.target)) is not None:
        return getattr(campaign, item.field, None)
    if item.field in delta_fields or (details := listing(item.target)) is None:
        return None
    if item.field == "status" and {item.before, details.status} <= _STOCK_STATUSES:
        return None
    return details.price if item.field in price_fields else listing_field(details, item.field)


def refuse_shared_content(listing: Listing, fields: Mapping[str, Any]) -> None:
    """Raise when a content edit names a variant for a field its family owns."""
    if listing.variant_of and (shared := set(fields) & FAMILY_CONTENT_FIELDS):
        raise ChangeNotApplicable(
            f"{', '.join(sorted(shared))} is shared by every variant of "
            f"{listing.variant_of}; stage the edit against {listing.variant_of}."
        )


def share_content(product: ProductDetails, field: str, value: Any) -> None:
    """Set a content field on a record and, for a family, on each of its variants, which
    carry the family's content fields in these catalogs."""
    for record in (product, *product.variants):
        setattr(record, field, value)


def named_ids(query: str, ids: Iterable[str]) -> list[str]:
    """The listing ids a query names outright, in query order. A query naming ids is a
    lookup: text scoring would rank a raw id poorly and leave it out of the session's
    provenance even though the operator named it."""
    by_fold = {listing_id.casefold(): listing_id for listing_id in ids}
    found = (by_fold.get(token.casefold()) for token in _ID_SEPARATORS.split(query.strip()))
    return list(dict.fromkeys(listing_id for listing_id in found if listing_id))


def is_browse(query: str) -> bool:
    return query.strip().lower() in _BROWSE_QUERIES


def filter_listings(
    listings: list[Listing],
    filters: ListingFilters | None,
    limit: int,
    *,
    sales_of: Callable[[str], float],
) -> list[Listing]:
    """Apply the shared listing filters and sort, then cut to ``limit``. ``sales_of``
    supplies the trailing sales figure the ``sales_desc`` sort ranks by."""
    if filters is None:
        return listings[:limit]
    if filters.status:
        listings = [listing for listing in listings if listing.status == filters.status]
    if filters.category:
        wanted = filters.category.lower()
        listings = [listing for listing in listings if wanted in (listing.category or "").lower()]
    if filters.max_stock is not None:
        listings = [listing for listing in listings if listing.stock <= filters.max_stock]
    if filters.content_quality:
        listings = [
            listing for listing in listings if listing.content_quality == filters.content_quality
        ]
    if filters.sort == "sales_desc":
        listings.sort(key=lambda listing: -sales_of(listing.listing_id))
    elif filters.sort in _LISTING_SORTS:
        listings.sort(key=_LISTING_SORTS[filters.sort])
    return listings[:limit]


def _next_campaign_id(taken: Iterable[str]) -> str:
    """Campaign ids in these fixtures end in a number within a prefix (C-201, TC-301);
    a new campaign takes the number after the highest."""
    numbered = [
        (int(campaign_id[len(head) :]), head)
        for campaign_id in taken
        if (head := campaign_id.rstrip("0123456789")) != campaign_id
    ]
    number, head = max(numbered, default=(0, "C-"))
    return f"{head}{number + 1}"


def stage_campaign(
    ledger: ChangeLedger,
    campaigns: Mapping[str, Campaign],
    draft: CampaignDraft,
    *,
    actor: str,
    currency: str,
) -> StagedChange:
    """A campaign draft as change items, one per field it sets. A new campaign is staged
    under the next free id with a status item (it is created as a draft), its name, and
    its fields, and needs a budget. A change to an existing campaign stages each field
    that differs beside the current value; the name only titles the change. A draft that
    would change nothing, or would leave the campaign ending before it starts, is refused,
    and an id the collection lacks raises ValueError as an unknown listing id does."""
    fields: dict[str, Any] = {name: getattr(draft, name) for name in _CAMPAIGN_DRAFT_FIELDS}
    if draft.campaign_id:
        existing = campaigns.get(draft.campaign_id)
        if existing is None:
            raise ValueError(f"no campaign {draft.campaign_id}")
        target, current = existing.campaign_id, existing.model_dump()
    else:
        if draft.budget is None:
            raise ChangeNotApplicable(f"{draft.name}: a new campaign needs a budget.")
        pending = (
            item.target
            for change in ledger.pending()
            if change.kind is ChangeKind.CAMPAIGN
            for item in change.items
        )
        target, current = _next_campaign_id([*campaigns, *pending]), {}
        fields = {"status": "draft", "name": draft.name} | fields
    items = [
        ChangeItem(target=target, field=name, before=current.get(name), after=value)
        for name, value in fields.items()
        if value is not None and value != current.get(name)
    ]
    if not items:
        raise ChangeNotApplicable(
            f"{target}: nothing in the draft differs from the campaign, so there is "
            "nothing to stage."
        )
    starts, ends = (fields[name] or current.get(name) for name in ("starts", "ends"))
    if (draft.starts or draft.ends) and starts and ends and ends < starts:
        raise ChangeNotApplicable(
            f"{target}: the campaign would end on {ends}, before it starts on {starts}."
        )
    return ledger.stage(
        kind=ChangeKind.CAMPAIGN,
        summary=f"Campaign draft: {draft.name}",
        items=items,
        actor=actor,
        actor_kind=ActorKind.AGENT,
        currency=currency,
    )


def refuse_reversed_campaign(
    campaigns: Mapping[str, Campaign], change: StagedChange | None
) -> None:
    """Raise when a staged campaign change would leave the campaign ending before it
    starts. Two date edits can each pass at staging and cross once both apply, so
    ``apply_change`` reads the window again."""
    if (
        change is None
        or change.kind is not ChangeKind.CAMPAIGN
        or change.status is not ChangeStatus.STAGED
        or (existing := campaigns.get(change.items[0].target)) is None
    ):
        return
    moved = {item.field: item.after for item in change.items if item.field in ("starts", "ends")}
    starts, ends = moved.get("starts", existing.starts), moved.get("ends", existing.ends)
    if moved and starts and ends and ends < starts:
        raise GuardrailViolation(
            [
                f"{existing.campaign_id}: the campaign would end on {ends}, before it starts "
                f"on {starts} — re-stage from the current dates"
            ]
        )


def apply_campaign_item(campaigns: dict[str, Campaign], item: ChangeItem) -> None:
    """The budget of one applied item on a campaign the collection holds; every other field
    and a new campaign need :func:`apply_campaign`."""
    existing = campaigns.get(item.target)
    if existing is not None and item.field == "budget" and item.after is not None:
        campaigns[item.target] = existing.model_copy(update={"budget": float(item.after)})


def apply_campaign(campaigns: dict[str, Campaign], change: StagedChange) -> None:
    """Write an applied campaign change into the collection: items on a campaign it holds
    update that record, and items under a new id create it. A campaign change names one
    campaign, so every item shares the first item's target."""
    target = change.items[0].target
    existing = campaigns.get(target)
    base = (
        existing.model_dump()
        if existing is not None
        else {"campaign_id": target, "currency": change.currency}
    )
    written = {item.field: item.after for item in change.items}
    campaigns[target] = Campaign.model_validate(base | written)


def staged_promotion_windows(
    ledger: ChangeLedger, windows: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """The date windows of promotions still pending, keyed by the listings they touch,
    for the portal views that outline where an approved move would land."""
    pending = {change.change_id: change for change in ledger.pending()}
    result = []
    for change_id, window in windows.items():
        change = pending.get(change_id)
        if change is None:
            continue
        entry: dict[str, Any] = {
            "change_id": change_id,
            "name": window.get("name"),
            "starts": window.get("starts"),
            "ends": window.get("ends"),
        }
        if "nights" in window:
            entry["nights"] = window["nights"]
        entry["listing_ids"] = sorted({item.target for item in change.items})
        result.append(entry)
    return result
