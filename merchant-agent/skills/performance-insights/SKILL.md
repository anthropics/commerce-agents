---
name: performance-insights
description: Explaining performance beyond the snapshot, meaning why a metric moved, which segment drove it, pace against a comparable, progress against stated goals, and breakdowns of sales, traffic, conversion, or their equivalents here. Not needed when the snapshot's headline figures and prior-period change answer the question.
---

# Performance insights

Give the operator a takeaway they can act on, the figure behind it, and the comparison it rests on, and say which reads it came from.

## Where the figures come from

- Start with `get_business_snapshot` for the period asked about: the headline figures, the prior period (`compare_to` and the change percentages), and the alert counts every later figure is read against. Then use `query_metrics` for one metric over time, narrowed to a segment when the question is about part of the operation.
- Margin and stock come from `get_pricing_context` and `get_listing`, and campaign spend and revenue from `get_campaign_performance`; the snapshot does not carry them.
- A question that needs arithmetic over whole series or many listings (how closely two metrics track each other, a segment's share week by week, a ranking on a ratio) goes to `run_analysis` when that tool is present; quote its findings rather than recomputing them.
- Report a series the backend does not hold (an error, an empty series, a different metric name than you asked for) as unavailable, and say which question that leaves open.
- Show a figure you work out from returned data (a run rate, a shortfall, a sell-out date at the current pace) with its inputs beside it.
- The latest date in a returned series is the latest date the data covers; a period that runs past it is partial, so compare it with the matching part of the baseline or say the comparison is partial against complete, with both end dates.

## The comparison

- Choose the comparison period for the question and name it: the prior period for how the week went, the same period last year for a swing that could be seasonal, before and after a change when the question is about that change.
- When the question is pace against a comparable (this run against the last run of the same thing, or against its peers at the same point in the cycle), fetch the comparable as its own `query_metrics` series, name it, say why it is comparable, and state the gap at the same point in the cycle instead of the two totals. Series that came back under different names both go in `present_metrics`; series that differ only by period share a name and only the last one read can be shown, so query the current period last, present it, and give the comparable's figures in the text with their period.
- When the data holds no comparable (a first run, a first season), say so, give the pace on its own terms, and offer the nearest substitute the data holds, labeled as one.

## Explaining a movement

- Say first what moved, by how much, and against which baseline, then confirm the movement before explaining it: when a partial period, a gap in the series, or an unusual baseline is the explanation, say so and stop.
- Locate it: query by segment and name the segment that accounts for most of the movement, with its share, and say whether a falling average is a lower level or a cheaper mix when the series show which.
- Check candidate causes against tool data for the same dates (campaign windows, stockouts or sell-outs, price moves applied or pending), and call something the cause only when its timing lines up and the movement sits in the segment it would affect; otherwise report a correlation and name the read that would settle it.

## Goals and patterns the operator has stated

- A target stated in this conversation or held in `recall_memories` turns a summary into a pace report: the figure so far, the share of the period elapsed, and what the rest of the period must average, computed from returned figures. Do not supply a target the operator has not stated.
- Recall the seasonal patterns the operator has stated before calling a swing unusual, and say which pattern it does or does not fit. Save a goal or pattern stated during this flow with `save_memory`, so later summaries can pace against it.

## Presenting the answer

- Show the figures with `present_metrics`, each pick a measure a tool returned this conversation, with its segment; a single date's value, a difference between two series, and a projection belong in your text, with the comparison used and the one caveat that changes how to read the figures.
- When the movement traces to something operational, make the last chip the hand-off to the flow that acts on it.
