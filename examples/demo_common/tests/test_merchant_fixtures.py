# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

import json
from datetime import UTC, date, datetime, timedelta

import pytest

from demo_common.merchant_fixtures import (
    apply_campaign,
    bucket_points,
    bucket_ratio,
    filter_listings,
    is_browse,
    listing_field,
    load_campaigns,
    load_issues,
    named_ids,
    rebase_daily,
    round_money,
    snapshot_of,
    stage_campaign,
    staged_promotion_windows,
    window_for_period,
)
from merchant_agent import (
    AlertCounts,
    Campaign,
    CampaignDraft,
    ChangeItem,
    ChangeKind,
    ChangeLedger,
    ChangeNotApplicable,
    Listing,
    ListingFilters,
    MerchantAgentConfig,
)

ROWS = [
    {
        "date": (date(2026, 1, 1) + timedelta(days=i)).isoformat(),
        "sales": 100.0 + i,
        "orders": 10,
        "traffic": 200,
    }
    for i in range(60)
]
NO_ALERTS = AlertCounts(low_stock=0, slow_movers=0, order_issues=0, pending_changes=0)


def test_a_listing_field_is_never_a_method_of_the_record():
    record = listing("L-1", attributes={"copy": "Old text"})
    assert listing_field(record, "copy") == "Old text"
    assert listing_field(record, "json") is None
    assert listing_field(record, "title") == "L-1"


def listing(listing_id: str, **overrides) -> Listing:
    fields = {
        "listing_id": listing_id,
        "title": listing_id,
        "status": "active",
        "price": 10.0,
        "currency": "USD",
        "stock": 5,
        "category": "camping",
        "content_quality": "good",
    }
    return Listing(**(fields | overrides))


def test_rebase_lands_the_last_row_in_the_week_before_today_and_keeps_weekdays():
    rebased = rebase_daily(ROWS)
    last = date.fromisoformat(rebased[-1]["date"])
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    assert 0 <= (yesterday - last).days < 7
    assert last.weekday() == date.fromisoformat(ROWS[-1]["date"]).weekday()
    assert [row["sales"] for row in rebased] == [row["sales"] for row in ROWS]
    assert rebase_daily([]) == []


def test_anchored_campaigns_and_issues_shift_by_the_weeks_the_metrics_do(tmp_path):
    anchor = date.fromisoformat(ROWS[-1]["date"]) + timedelta(days=1)
    campaign = {
        "campaign_id": "C-1",
        "name": "Anchored",
        "status": "active",
        "budget": 10.0,
        "spend": 1.0,
        "revenue": 2.0,
        "starts": (anchor - timedelta(days=20)).isoformat(),
        "ends": (anchor + timedelta(days=10)).isoformat(),
    }
    draft = campaign | {"campaign_id": "C-2", "status": "draft", "starts": None, "ends": None}
    issue = {
        "issue_id": "I-1",
        "order_id": "O-1",
        "kind": "delayed",
        "summary": "Late",
        "opened_at": f"{(anchor - timedelta(days=2)).isoformat()}T15:10:00Z",
    }
    (tmp_path / "merchant_campaigns.json").write_text(
        json.dumps({"dates_anchored_to": anchor.isoformat(), "campaigns": [campaign, draft]})
    )
    (tmp_path / "merchant_messages.json").write_text(
        json.dumps({"dates_anchored_to": anchor.isoformat(), "issues": [issue]})
    )
    shift = date.fromisoformat(rebase_daily(ROWS)[-1]["date"]) - date.fromisoformat(
        ROWS[-1]["date"]
    )
    assert shift.days % 7 == 0

    anchored, unscheduled = load_campaigns(tmp_path).values()
    assert anchored.starts == (anchor - timedelta(days=20) + shift).isoformat()
    assert anchored.ends == (anchor + timedelta(days=10) + shift).isoformat()
    assert unscheduled.starts is None and unscheduled.ends is None
    (opened,) = load_issues(tmp_path)
    authored = datetime.combine(anchor - timedelta(days=2), datetime.min.time(), UTC)
    assert opened.opened_at == authored + timedelta(hours=15, minutes=10) + shift

    (tmp_path / "merchant_messages.json").write_text(json.dumps({"issues": [issue]}))
    assert load_issues(tmp_path)[0].opened_at.date() == anchor - timedelta(days=2)


def test_metric_window_sizes_and_labels_the_period_and_its_prior():
    current, prior, label, note = window_for_period(ROWS, None)
    assert (len(current), len(prior), label, note) == (7, 7, "2026-02-23/2026-03-01", None)
    current, prior, _, note = window_for_period(ROWS, "last 30 days")
    assert (len(current), len(prior), note) == (30, 30, None)
    assert len(window_for_period(ROWS, None, "last_30_days")[0]) == 30
    current, prior, label, note = window_for_period(ROWS, "2026-01-08/2026-01-14")
    assert (len(current), len(prior), label, note) == (7, 7, "2026-01-08/2026-01-14", None)
    assert prior[0]["date"] == "2026-01-01"
    # A period the rows cannot answer reads as the default window and says why: the
    # period is not one the store knows, or it is a date range the rows do not reach.
    for asked, reason in (
        ("not a period", "period not recognized"),
        ("last_14_days", "period not recognized"),
        ("2026-01-08/soon", "period not recognized"),
        ("1999-01-01/1999-01-07", "no data for that period"),
    ):
        current, _, label, note = window_for_period(ROWS, asked, "last_30_days")
        assert (len(current), label) == (30, "2026-01-31/2026-03-01"), asked
        assert note == f"{reason}; showing the last 30 days", asked
    with pytest.raises(ValueError, match="one of the period names"):
        window_for_period(ROWS, None, "last_fortnight")


def test_a_bucket_with_no_denominator_yields_no_point_rather_than_a_zero():
    rows = [dict(row) for row in ROWS[:14]]
    rows[3]["traffic"] = 0
    conversion = bucket_ratio("orders", "traffic", pct=True)
    daily = bucket_points(rows, conversion, "day")
    assert len(daily) == 13 and rows[3]["date"] not in {point.date for point in daily}
    assert {point.value for point in daily} == {5.0}
    weekly = bucket_points(rows, conversion, "week")
    assert [point.date for point in weekly] == [rows[0]["date"], rows[7]["date"]]
    assert weekly[0].value == round(70 / 1200 * 100, 2) and weekly[1].value == 5.0
    quiet = [row | {"traffic": 0, "orders": 0} for row in ROWS]
    snapshot = snapshot_of(quiet, None, currency="USD", alerts=NO_ALERTS)
    assert snapshot.conversion_rate is None and snapshot.average_order_value is None
    assert snapshot.conversion_change_pct is None


def test_snapshot_totals_and_changes_come_from_the_two_windows():
    snapshot = snapshot_of(ROWS, None, currency="USD", alerts=NO_ALERTS)
    assert snapshot.orders == 70 and snapshot.traffic == 1400 and snapshot.conversion_rate == 5.0
    assert snapshot.sales == round(sum(row["sales"] for row in ROWS[-7:]), 2)
    prior_sales = sum(row["sales"] for row in ROWS[-14:-7])
    assert snapshot.sales_change_pct == round((snapshot.sales - prior_sales) / prior_sales * 100, 1)
    assert snapshot.orders_change_pct == 0.0
    assert snapshot.conversion_change_pct == 0.0 and snapshot.compare_to == "2026-02-16/2026-02-22"
    renamed = [
        {"date": r["date"], "revenue": r["sales"], "bookings": r["orders"], "traffic": r["traffic"]}
        for r in ROWS
    ]
    other = snapshot_of(
        renamed, None, sales_key="revenue", orders_key="bookings", currency="USD", alerts=NO_ALERTS
    )
    assert other.sales == snapshot.sales and other.orders == snapshot.orders


def test_named_ids_and_browse_queries():
    ids = ["AR-1", "AR-2", "AR-3"]
    assert named_ids("ar-2, AR-1 ar-2", ids) == ["AR-2", "AR-1"]
    assert named_ids("camping tent", ids) == []
    assert [is_browse(q) for q in ("", " * ", "All", "tents")] == [True, True, True, False]


def test_round_money_settles_on_the_currency_minor_unit_with_ties_to_even():
    # Rounded from the decimal figure: 45.675 as a binary float would round down.
    assert repr(round_money(45.675, "USD")) == "45.68"
    assert round_money(2.665, "USD") == 2.66 and round_money(2.675, "USD") == 2.68
    assert round_money(980.5, "JPY") == 980 and round_money(981.5, "jpy") == 982
    assert round_money(0.0125, "BHD") == 0.012
    assert round_money(2.71828, "ZZZ") == 2.72  # a code outside the table has two decimals
    assert round_money(1e30, "USD") == 1e30 and round_money(float("inf"), "USD") == float("inf")
    assert repr(round_money(212, "USD")) == "212.0" and repr(round_money(38.5, "USD")) == "38.5"


def test_filter_listings_narrows_sorts_and_pages():
    rows = [
        listing("A", stock=50, price=5.0),
        listing("B", stock=2, price=20.0, status="paused"),
        listing("C", stock=8, price=10.0, content_quality="needs_work"),
    ]
    sales = {"A": 1, "B": 30, "C": 12}
    ranked = filter_listings(
        list(rows), ListingFilters(sort="sales_desc"), 10, sales_of=sales.__getitem__
    )
    assert [x.listing_id for x in ranked] == ["B", "C", "A"]
    assert [
        x.listing_id
        for x in filter_listings(
            list(rows),
            ListingFilters(status="active", sort="price_desc"),
            1,
            sales_of=sales.__getitem__,
        )
    ] == ["C"]
    assert [
        x.listing_id
        for x in filter_listings(
            list(rows),
            ListingFilters(max_stock=8, sort="stock_asc"),
            10,
            sales_of=sales.__getitem__,
        )
    ] == ["B", "C"]
    assert [
        x.listing_id
        for x in filter_listings(
            list(rows), ListingFilters(content_quality="needs_work"), 10, sales_of=sales.__getitem__
        )
    ] == ["C"]
    assert [
        x.listing_id for x in filter_listings(list(rows), None, 2, sales_of=sales.__getitem__)
    ] == ["A", "B"]


def test_campaign_staging_and_promotion_windows():
    ledger = ChangeLedger(MerchantAgentConfig(brand_name="ACME"))
    campaigns = {
        "C-1": Campaign(
            campaign_id="C-1",
            name="Spring",
            status="active",
            channel="email",
            budget=100.0,
            spend=40.0,
            revenue=90.0,
        )
    }
    draft = CampaignDraft(campaign_id="C-1", name="Spring", budget=150.0, copy_text="Fresh copy")
    change = stage_campaign(ledger, campaigns, draft, actor="Avery", currency="USD")
    assert [(i.target, i.field, i.before, i.after) for i in change.items] == [
        ("C-1", "budget", 100.0, 150.0),
        ("C-1", "copy_text", None, "Fresh copy"),
    ]
    assert change.created_by == "Avery" and change.currency == "USD"
    copy_only = CampaignDraft(campaign_id="C-1", name="Spring", copy_text="Fresher copy")
    copy_change = stage_campaign(ledger, campaigns, copy_only, actor="Avery", currency="USD")
    assert [i.field for i in copy_change.items] == ["copy_text"]
    # A field repeated at its current value is no item, and a draft of only those is refused.
    for unchanged in ({}, {"budget": 100.0}):
        with pytest.raises(ChangeNotApplicable, match="nothing to stage"):
            stage_campaign(
                ledger,
                campaigns,
                CampaignDraft(campaign_id="C-1", name="Spring", **unchanged),
                actor="Avery",
                currency="USD",
            )
    with pytest.raises(ValueError, match="no campaign C-9"):
        stage_campaign(
            ledger, campaigns, CampaignDraft(campaign_id="C-9", name="X"), actor="A", currency="USD"
        )
    # A new campaign takes the next id past the collection and any campaign pending, and
    # stages its creation, its name, and every field it sets.
    ledger.stage(
        kind=ChangeKind.PRICE_UPDATE,
        summary="A listing id numbered higher than the campaigns",
        items=[ChangeItem(target="L-900", field="price", before=10.0, after=10.5)],
        actor="Avery",
    )
    with pytest.raises(ChangeNotApplicable, match="needs a budget"):
        stage_campaign(ledger, campaigns, CampaignDraft(name="Autumn"), actor="A", currency="USD")
    autumn = CampaignDraft(name="Autumn", budget=80.0, objective="Move coats", starts="2026-10-01")
    created = stage_campaign(ledger, campaigns, autumn, actor="Avery", currency="EUR")
    assert [(i.target, i.field, i.before, i.after) for i in created.items] == [
        ("C-2", "status", None, "draft"),
        ("C-2", "name", None, "Autumn"),
        ("C-2", "budget", None, 80.0),
        ("C-2", "objective", None, "Move coats"),
        ("C-2", "starts", None, "2026-10-01"),
    ]
    winter = CampaignDraft(name="Winter", budget=60.0)
    queued = stage_campaign(ledger, campaigns, winter, actor="Avery", currency="EUR")
    assert queued.items[0].target == "C-3"
    # Applied, the budget change and the copy land on the record and the creation adds one.
    apply_campaign(campaigns, ledger.apply(change.change_id, actor="Avery"))
    assert campaigns["C-1"].budget == 150.0 and campaigns["C-1"].spend == 40.0
    assert campaigns["C-1"].copy_text == "Fresh copy"
    apply_campaign(campaigns, ledger.apply(created.change_id, actor="Avery"))
    assert campaigns["C-2"] == Campaign(
        campaign_id="C-2",
        name="Autumn",
        status="draft",
        objective="Move coats",
        budget=80.0,
        currency="EUR",
        starts="2026-10-01",
    )

    # Only a change still pending outlines a window.
    windows = {
        copy_change.change_id: {"name": "Spring", "starts": "2026-10-01", "ends": "2026-10-07"},
        change.change_id: {"name": "Done", "starts": "2026-10-01", "ends": "2026-10-07"},
        "gone": {"name": "Old", "starts": "x", "ends": "y", "nights": ["fri"]},
    }
    assert staged_promotion_windows(ledger, windows) == [
        {
            "change_id": copy_change.change_id,
            "name": "Spring",
            "starts": "2026-10-01",
            "ends": "2026-10-07",
            "listing_ids": ["C-1"],
        }
    ]
