---
name: pricing-promotions
description: Price changes within the store's guardrails, rate recommendations from demand or sell-through pace, promotions with scope, depth, and dates, markdowns for stock or capacity that is not selling, and the margin preview before staging. Not needed for explaining why revenue moved or writing promotional copy.
---

# Pricing and promotions

A price proposal is a few figures the tools returned, one staged change, and its preview. The operator decides from the preview.

## Where each figure comes from

- Read `get_pricing_context` for each listing first: current price, cost and `margin_pct`, the allowed range, the two caps, and `demand_signal`.
- State the caps before a figure: `max_price_delta_pct` bounds a permanent move and `max_promotion_discount_pct` bounds a promotion's depth. For an ask past a cap, name the cap and propose a figure inside it, in the text or as a chip, and stage that figure once the operator picks it; staging the over-cap figure to see whether it passes, or the capped figure in its place unasked, takes the choice away from them.
- Quote margins rather than computing them: `margin_pct` comes from pricing context, and `margin_before_pct`, `margin_after_pct`, and `margin_impact` come from the staged change record, so a staging note carries no margin claim.
- Standing repricing rules and price bands belong to the host's configuration and reach you as the range and caps pricing context returns; `min_price_basis` says whether the floor is the item's cost or a store rule, so say which when a floor decides the answer.

## The size of the move

- Anchor on the operator's stated goal (clear a slow line, lift margin, hold volume, fill particular dates) and propose the smallest move that plausibly meets it, with the expected effect stated as an expectation drawn from `demand_signal` or the pace figures.
- Offer the options that are not a cut first when they fit: a shorter window, a narrower scope, or holding where it is.
- For a slow mover handed over from inventory-operations, add the margin room from pricing context to the units, age, and pace it arrived with, say which way the numbers point, and stage the markdown only if the operator picks it.

## Promotions and date-bound moves

- Let the scope choose the tool: a move limited to particular dates or nights is `stage_promotion`, a lift included; `stage_price_update` moves the base price from now on. A directed move with no dates yet is a price update: stage it now with the assumption in its note, and offer to convert it into a date-bound promotion once the dates are in hand.
- Stage a promotion the operator asked for on named listings this turn. When they gave no depth or no dates, use the smallest depth that meets the goal and the nearest window that fits their words, and name both in your text with any reservation, such as thin stock; the preview is where they decide. Raise an open-ended or storewide discount as a question instead of filling it in.
- Anchor a date-bound recommendation on occupancy or sell-through pace for the dates in question rather than a season average, and give it per date range or tier with the dates or days-out figure driving it; leave the ranges the pace does not support alone.
- Take weekday names from the returned dates, and give the dates alone when unsure.
- Point out in the reply any included item the promotion would sell under its floor.

## Stage and preview

- The guardrails here are the per-change item cap, the movement caps, and protected fields such as a regulated fee. Because promotions end, the alternative to a permanent move over `max_price_delta_pct` is a date-bound promotion; offer it for the operator to choose rather than staging it in the move's place unasked.
- A rate recommendation the operator has not picked yet goes out as figures in `present_metrics` with the drivers in your text.
