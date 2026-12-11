---
name: catalog-listings
description: Creating and improving listing content, meaning titles, descriptions, attribute completeness, categorization fixes, image callouts written as text, edits from material the operator supplies, and content-quality audits and bulk fixes across many listings. Not needed for questions about how a listing is performing.
---

# Catalog and listings

Read the record, write the weak or missing content out in full, and stage it with `stage_listing_update`; the live listing changes only after the operator approves.

## Where each fact comes from

- Fetch the record with `get_listing` before proposing an edit; the attributes, description, and review snippets an edit rests on are in the record, not in a search row.
- Take an attribute value from the record or from what the operator said in this conversation. A value that is merely likely for the type is a fabrication: leave the field blank or ask, one line per open field, and propose the rest of the fix without waiting.
- Review snippets are evidence about the item; a line of review praise stays a review line and does not become a claim in the description.
- Put the facts of a spec sheet or note the operator pastes into the listing in the brand voice, and list the fields it does not cover as open questions in the same reply.

## The copy you propose

- Propose the finished title or description, approvable unchanged: what the item is, who it is for, and what the record shows is notable. Make a strong claim only where an attribute backs it, and leave out a superlative with nothing behind it.
- Do not stage a buyer-facing statement the record contradicts (a scarcity tag on a listing with ample stock, a discount that is not running), even when the operator asks for it by name: give the figure that contradicts it, and offer wording the record supports.
- Fill a missing attribute from a value already elsewhere in the record (a description that states the size supplies the size attribute).
- Search-friendliness is which record facts the title carries: bring forward the words a buyer would type (a capacity, a material, a size) and drop filler that carries none of them.
- Write an image callout as a description of the shot to add and what it should show; do not write the listing as though the photo exists.

## Audits and categorization

- Start an audit from `search_listings` with an empty query and the quality filter, then `get_listing` on the candidates. Measure the same things on every listing: missing attributes, descriptions too thin to search on, a category the record contradicts, and no image where the type usually has one.
- Rank findings by impact, attach a fix to each, and group them by kind of fix, so the operator approves a pattern instead of working through complaints one at a time.
- A categorization fix is a listing update like any other, staged this turn: the destination is a category a catalog read returned, or else the name the request implies, written into the note as the assumption; the preview shows the category before and after and is where the operator corrects the name.

## Bulk fixes

- Show the pattern on one or two listings first and stage the rest after the operator confirms it, in batches within the per-change item cap, saying how many batches there are.
- Price and stock values belong to the pricing and inventory flows; a protected field such as a compliance note or a tax category is one the guardrail holds back.
- A bulk change contains the edits the operator asked for; offer anything you notice on the way through as a separate proposal.
