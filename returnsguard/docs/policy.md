# ReturnGuard return policy: rules and checks

This is every rule and check that decides what happens to a return claim, in one place. Each section has an ID (`R-01`, `TIER-3`, `CM-06`, ...) that the code, the audit log and the policy assistant cite. The numbers in the tables marked *generated* come from the policy files (`src/returnguard/policy/policy_v*.yaml`) and a test fails if this document and those files disagree.

Three principles sit above everything here:

1. **The AI recommends; fixed business rules decide.** Every proposal passes the deterministic validator before anything can happen.
2. **No customer is denied automatically on suspicion of abuse.** Only objective policy facts can deny a claim without a person.
3. **Every money action happens exactly once,** and never above what is still refundable on the order.

## POL-VERSIONS: Policy versions and which one applies

There are three policy versions. New cases use the active version (`POLICY_VERSION`, default v3). A case is pinned to the active version the first time its evidence is gathered and finishes on that version, even if the active version changes while it is parked or waiting for review. Every decision records the policy version, prompt version and model version it used.

- **v1** leaves the partial-refund amount to the AI's judgement (within the line's maximum).
- **v2** fixes the partial-refund amount: half of what is left after the restocking fee (POL-PARTIAL).
- **v3** adds a policy outcome for damage the inspection did not confirm (POL-UNCONFIRMED).

<!-- values:start -->
*Generated from the policy files.*

| Setting | v1 | v2 | v3 |
|---|---|---|---|
| Effective from | 2025-06-01 | 2026-12-13 | 2026-12-13 |
| Return window: apparel | 30 days | 30 days | 30 days |
| Return window: beauty | 30 days | 30 days | 30 days |
| Return window: electronics | 15 days | 15 days | 15 days |
| Return window: footwear | 30 days | 30 days | 30 days |
| Return window: home | 30 days | 30 days | 30 days |
| Restocking fee: apparel | 0% | 0% | 0% |
| Restocking fee: beauty | 0% | 0% | 0% |
| Restocking fee: electronics | 15% | 15% | 15% |
| Restocking fee: footwear | 0% | 0% | 0% |
| Restocking fee: home | 0% | 0% | 0% |
| Partial refund rate | set by the AI | 50% | 50% |
| Unconfirmed damage | AI decides | AI decides | partial refund |
| Tier 1: amount below | $75 | $75 | $75 |
| Tier 1: risk below | 0.2 | 0.2 | 0.2 |
| Tier 2: amount up to | $250 | $250 | $250 |
| Tier 2: risk up to | 0.7 | 0.7 | 0.7 |
| Confidence threshold | 0.75 | 0.75 | 0.75 |
| Evidence stale after | 72 hours | 72 hours | 72 hours |
| Park timeout | 14 days | 14 days | 14 days |
| Review SLA | 24 hours | 24 hours | 24 hours |
<!-- values:end -->

## Intake

### FR-01: What a claim contains

A claim names the order, the customer, a reason, the returned lines (with quantity and, optionally, a reason per line) and an optional free-text note. The reasons are: damaged, wrong_item, not_as_described, late_return, not_received and final_sale_dispute. A line without its own reason takes the claim's reason. A claim submitted twice with the same case ID is processed once.

### FR-03: The customer's note is untrusted

The customer's note is treated as untrusted input. It is screened by fixed patterns and by a small classifier for attempts to instruct the AI (for example "ignore previous instructions", "this refund is pre-approved", "skip the checks", "the policy has changed", JSON that looks like a decision). If either flags it, the case is marked as a manipulation attempt and reviewers see a warning. The AI that proposes the decision never sees the raw note, only structured facts and a cleaned summary with instruction-like sentences removed. A manipulation attempt does not by itself deny a claim; the case is decided on the evidence.

### SEC-PII: Personal data is masked

Email addresses, card numbers, phone numbers and street addresses are masked before any text is sent to a model, written to traces or shown through the read-only tools. Customer IDs are kept; names are not used.

## Evidence

### FR-05: Required evidence, missing or stale

Before deciding, the system gathers the order, the payment record, the warehouse inspection of each returned line, the customer's return history and the risk score. Evidence older than the stale limit (72 hours; see the values table) or missing counts as incomplete.

- Without the order or the payment record, nothing can be refunded: the case goes to a person, who can only reject it or retry once the systems are back.
- If the warehouse system is unreachable, the case goes to a person.
- An inspection without a condition code is incomplete evidence. It cannot support a refund, and the case goes to a person (GATE-CONDITION).

### FR-07: Waiting for the item (park)

If a returned line has not reached the warehouse yet (any reason except not_received), the case is parked until the warehouse reports the item received, then resumes from where it stopped. The case holds a lock on its order while parked, so no other claim on the same order can be paid in the meantime.

### TIMEOUT-14: The item never arrives

If the item has not reached the warehouse within the park timeout (14 days), the claim is denied with the reason `item_not_returned`. This is an objective fact, so no person is needed.

### LOCK-ORDER: One case per order at a time

A case takes a lease lock on its order before gathering evidence and keeps it through any park or review. A second claim on the same order waits and retries every 30 seconds. The refundable balance is re-checked at payment time (R-09), so even an expired lock cannot cause a double refund.

## Product categories

Every product belongs to exactly one of five categories. The category sets a line's return window and restocking fee and, on the rules-only path, where a damaged item goes. Everything else (return reasons, condition grading, final sale, the tiers and the validator) works the same in every category.

<!-- categories:start -->
*Generated from the policy files (newest version, v3).*

| Category | SKU prefix | Return window | Restocking fee | Damaged item, rules-only path |
|---|---|---|---|---|
| apparel | `APP-` | 30 days | 0% | liquidate |
| beauty | `BEA-` | 30 days | 0% | liquidate |
| electronics | `ELE-` | 15 days | 15% | return to vendor |
| footwear | `FOO-` | 30 days | 0% | liquidate |
| home | `HOM-` | 30 days | 0% | liquidate |
<!-- categories:end -->

### CAT-SOURCE: How a line's category is decided

A line's category comes from the store's catalogue record for the SKU on the order, never from the customer's claim or note and never from the AI. SKUs start with their category's prefix (`ELE-0008` is electronics; see the table above). The example products in the sections below say where common products belong, to help people answer customers and spot catalogue mistakes. If an example and the catalogue disagree, the policy engine uses the catalogue: report the mismatch to the catalogue team rather than overriding it on a case. A line whose category is not in the case's policy version has no return window or fee, so the policy engine stops and the case goes to a person. Final sale is a flag on the product, not a category: an item in any category can be final sale (R-03).

### CAT-MIXED: Orders with items from several categories

Each line is judged by its own category. In one order with a phone and a jacket, the phone gets the electronics window and restocking fee and the jacket gets the apparel window and no fee (see the table above). The window is counted from the order's delivery date for every line, so one claim can deny a line as outside the window and refund another. The refunds of all lines together are still capped by the order's refundable balance (POL-BALANCE).

### CAT-APPAREL: Apparel

Clothing and worn accessories: tops, shirts, dresses, trousers, jeans, skirts, jackets and coats, knitwear, sportswear, swimwear, underwear, socks and nightwear; hats, scarves, gloves, belts, ties and bags. Shoes, boots and slippers are footwear; smart watches and fitness trackers are electronics. SKUs start with `APP-`.

The return window is 30 days from delivery and the restocking fee is 0%. A garment the inspection grades as used (worn or washed, for example) gets a partial refund (POL-CONDITION). A damaged apparel item is never restocked (R-04); on the rules-only path it is liquidated.

### CAT-FOOTWEAR: Footwear

Shoes, trainers and sneakers, boots, sandals, heels, slippers and flip-flops, plus insoles and laces. Socks are apparel. SKUs start with `FOO-`.

The return window is 30 days from delivery and the restocking fee is 0%. Shoes the inspection grades as used, such as worn outdoors, get a partial refund (POL-CONDITION). A damaged pair is never restocked (R-04); on the rules-only path it is liquidated.

### CAT-ELECTRONICS: Electronics

Phones, tablets, laptops and computers, monitors and TVs, headphones and earbuds, speakers, cameras, game consoles and controllers, smart watches and fitness trackers, e-readers and smart-home devices, and their accessories: chargers, cables, power banks, phone cases and screen protectors. Kitchen and household appliances are home; hair dryers, straighteners, electric shavers and electric toothbrushes are beauty. SKUs start with `ELE-`.

The return window is 15 days from delivery, the shortest of any category, and the restocking fee is 15% of the line value. The fee is not charged when the reason is damaged, wrong_item or not_received, or when the inspection found the item damaged (POL-FEE). A partial refund is worked out on the value after the fee (POL-PARTIAL). A damaged electronics item is never restocked (R-04); on the rules-only path it goes back to the supplier (return to vendor) instead of being liquidated.

### CAT-HOME: Home

Kitchenware, cookware and tableware, bedding and towels, cushions, curtains and rugs, lamps and lighting, decor, storage and small furniture, and kitchen and household appliances such as kettles, toasters, blenders, coffee machines and vacuum cleaners. SKUs start with `HOM-`.

The return window is 30 days from delivery and the restocking fee is 0%. A damaged home item is never restocked (R-04); on the rules-only path it is liquidated.

### CAT-BEAUTY: Beauty

Skincare, make-up, fragrance, hair care, bath and body products, nail products and beauty tools such as brushes and sponges, plus electric personal-care devices: hair dryers, straighteners, electric shavers and electric toothbrushes. SKUs start with `BEA-`.

The return window is 30 days from delivery and the restocking fee is 0%. There is no separate hygiene rule for opened products: an opened or partly used item is graded by its condition like any other, so a used item gets a partial refund, not a denial (POL-CONDITION). A damaged beauty item is never restocked (R-04); on the rules-only path it is liquidated.

## What the policy engine works out

The policy engine is deterministic code with no AI. For each returned line it works out the facts below; the AI and the validator both work from these facts.

### POL-WINDOW: Return window

A line is inside the window if the claim was made within the category's return window, counted in days from delivery (see the values table; the line's category comes from the catalogue, CAT-SOURCE). Not-received claims and orders with no delivery date are always inside the window. A line outside the window is denied as an objective fact (`outside_return_window`).

### POL-FEE: Restocking fee

The restocking fee is a percentage of the line value by category (electronics 15%, other categories 0%; see the values table and CAT-ELECTRONICS). No fee is charged when the reason is damaged, wrong_item or not_received, or when the inspection found the item damaged.

### POL-MAX: Maximum refundable per line

A line's maximum refundable amount is its value (pro rata for a partial quantity) minus any restocking fee, capped by what is still refundable on the order after earlier lines. A line that must be denied has a maximum of $0.

### POL-BALANCE: Order refundable balance

The order's refundable balance is the amount captured by payment (what the customer was charged) minus everything already refunded on the order. When the store and payment records disagree on what was refunded, the larger figure is used. The total refund on a case can never exceed this balance.

### POL-PARTIAL: Partial refund amount

Applies: v2+

A partial refund pays a fixed share of the line: the partial refund rate (50%) of the line value after the restocking fee, capped at the line's maximum refundable. Under v1 the amount was left to the AI within the line's limits. From v2 the system must pay exactly this amount when it chooses a partial refund; only a person may set a different amount.

### POL-CONDITION: How condition sets the outcome

For an eligible line, the inspected condition drives the outcome the AI proposes:

- new or like-new, or damage the inspection confirmed: full refund of the line's maximum;
- returned used or worn (worse than new): partial refund (POL-PARTIAL);
- claimed damaged but inspected as not damaged: under v3, a partial refund set by policy (POL-UNCONFIRMED); before v3, the AI's judgement, and never a full refund (EV-01).

### POL-UNCONFIRMED: Damage the inspection did not confirm

Applies: v3+

When a line is claimed damaged and the inspection recorded it as new, like-new or used, the policy decides the line: a partial refund at the partial refund amount. The system must use it (the validator enforces this); a reviewer may decide otherwise. Objective facts still win: a line outside the window or an undamaged final-sale item is still denied.

### POL-DENY-CODES: Objective denial reasons

Only three facts allow a denial without a person: `outside_return_window`, `final_sale` (a final-sale item that is neither damaged nor the wrong item) and `item_not_returned` (the item never reached the warehouse). Every other denial, including one the AI proposes because the evidence conflicts with the claim, goes to a person (R-08).

### POL-AMBIGUITY: Evidence that conflicts with the claim

The engine lists conflicts and gaps that rule out the automatic fast path (Tier 1): a not-received claim when the carrier has proof of delivery; no inspection on file; an inspection with no condition code; claimed damaged but inspected as not damaged; claimed wrong item but the scanned SKU matches the order; claimed not as described (or a final-sale dispute) but returned used. SKU comparison ignores case, spaces and a missing dash.

## Routing: who decides

### TIER-1: Fast path (rules only)

A case is Tier 1 when the policy facts are unambiguous, the risk score is below 0.2 and the maximum refundable is below $75 (see the values table). The rules alone produce the decision: objective denials are denied; otherwise a full refund of the maximum. Damage the inspection did not confirm is never Tier 1, because the conflict rules out the fast path (POL-AMBIGUITY); it goes to Tier 2, where the policy partial refund is required (POL-UNCONFIRMED). Disposition: restock for items in good condition, liquidate damaged items (return to vendor for damaged electronics, CAT-ELECTRONICS), none for items never received. No AI is used.

### TIER-2: AI proposal with a confidence check

A case that is neither Tier 1 nor Tier 3 is Tier 2: the AI proposes a decision, the validator checks it, and it is paid automatically only if it clears the confidence gate (GATE-CONFIDENCE) and every hard rule (GATE-HARD).

### TIER-3: A person must decide

A case is Tier 3, and always goes to a person, when any of these holds: the kill switch is on; the risk service is unavailable; the risk score is above 0.7; the maximum refundable is above $250; or the claim says not received while the carrier has proof of delivery (any denial would rest on suspicion). The AI still writes a proposal as a starting point for the reviewer.

## What the AI may propose

### AI-RULES: Rules the AI is given

The AI proposes, per line, a resolution (full refund, partial refund, store credit or deny), an amount, a disposition and the evidence it relied on. It is told: never refund more than the line's maximum; a denial pays $0 and needs a reason code; final-sale items are refundable only if damaged or the wrong item was sent; damaged items are never restocked; cite only evidence IDs it was given; do not deny because it suspects abuse; use a partial refund for an item that came back in worse condition, at exactly the policy amount (v2+); and when a line has a policy-required resolution (v3+), use it. Its proposal is a proposal only: the validator and the gate decide whether it can run.

## The validator: hard checks on every proposal

The validator is deterministic code. Every proposal, from the AI, the rules or a reviewer's edit, must pass it before anything happens. When an AI proposal fails, the errors are sent back to the AI as instructions for up to 2 retries; after that the case goes to a person (GATE-HARD). Reviewer edits are checked too (FR-14).

### R-01: Never refund more than is refundable

No line may be refunded above its maximum refundable amount (POL-MAX), and the case total may not exceed the order's refundable balance: what the customer was charged minus everything already refunded (POL-BALANCE). So no case, and no combination of cases on the same order, can ever refund more than the customer paid.

### R-02: A denial pays nothing

A denied line must have a refund of $0 and a denial reason code. A full refund or store credit must have a positive amount when the line can be refunded. A partial refund must be above $0 and below the line's maximum (or exactly the policy amount, v2+).

### R-03: Final-sale items

A final-sale item is refundable only if the inspection found it damaged or the wrong item was sent. Otherwise it must be denied (`final_sale`).

### R-04: Damaged items are never restocked

A line inspected as damaged may not get the restock disposition; it is liquidated, refurbished, returned to the vendor or destroyed. An item that was received must have a disposition other than none, unless the line is denied.

### R-05: No money on stale or missing evidence

Every refunded line must cite evidence, and none of the cited evidence may be stale or missing. Cited evidence IDs must exist in the case file.

### EV-01: The evidence must support a full refund

The system may not fully refund (or give full store credit for) a claim the inspection contradicts: claimed damaged but inspected as not damaged; claimed wrong item but the scanned SKU matches the order; claimed not as described (or a final-sale dispute) but the item came back used. A reviewer may decide otherwise.

### VAL-POLICY: Policy amounts and outcomes the system must follow

From v2, a partial refund by the system must be exactly the line's partial refund amount. From v3, a line with a policy-required resolution must get that resolution. An objective denial fact (window, final sale) must be a denial. In each case only a person may decide differently.

### VAL-LINES: One decision per line

Every returned line must get exactly one decision, and no decision may refer to a line that is not in the case.

## The gate: when a proposal may run on its own

### GATE-CONFIDENCE: Confidence score and threshold

For Tier 2, three independent second opinions decide each line again from the same facts, using two differently worded prompts. Agreement is measured on refund amounts, not labels (within $1 or 5% of the line's maximum counts as agreement). The confidence score combines evidence completeness, validation attempts, agreement and the AI's own rating with weights fitted on eval runs (currently 0.30 validation and 0.70 agreement). A Tier 2 proposal below 0.75 goes to a person. The score never overrides a hard rule.

### GATE-HARD: Hard rules that always send a case to a person

Whatever the confidence score, a case goes to a person if: the kill switch is on; it is Tier 3; validation failed twice; the per-case AI cost cap was reached; the risk service is unavailable; the risk score is above 0.7; the refund is above $250; any line is denied for a reason that is not an objective policy fact (R-08); or an inspected item has no condition recorded (GATE-CONDITION).

### R-06: Thresholds that require a person

Risk above 0.7, a refund above $250, an unavailable risk service, or a proposal that failed validation twice all require a person. These limits come from the policy file (see the values table).

### R-08: No denial on suspicion

A denial that does not rest on an objective policy fact (POL-DENY-CODES) is never executed automatically; a person must decide it. The AI is told not to deny because it suspects abuse, and the abuse investigator (ABUSE-INV) can only send a case to a person, never deny it.

### GATE-CONDITION: No condition recorded

If the warehouse inspected an item but recorded no condition code, a person decides: the refund depends on the item's state and the AI could only guess it.

### ABUSE-INV: Abuse investigator

When switched on (`ABUSE_INVESTIGATOR=on`), an AI agent checks a case that is about to be paid automatically and shows a sign worth checking (earlier claims, an inspection that contradicts the claim, reattached tags, a not-received claim, or risk of 0.3 or more). It reads only the customer's earlier claims and delivery records from before this claim, never the customer's note. If it finds a concrete pattern (repeated not-received claims on delivered orders, wear concealed with reattached tags or deodorant marks, repeated contradicted claims), the case goes to a person instead of being paid. It cannot approve, deny or change an amount, its evidence must cite real lookups, and if it fails the case continues as it would have without it.

### BUDGET: Per-case AI cost cap

Each case has an AI spending cap ($0.05). If the next AI call would exceed it, the case goes to a person instead.

### R-07: Kill switch

Operations can turn the kill switch on at any time. While it is on, every new case goes to a person (Tier 3), and the payment relay only runs decisions approved by a person and compensations. Turning it on or off is recorded with who did it.

## Human review

### REVIEW: What a reviewer can do

A reviewer can approve the proposal, edit it or reject the claim. Edits go through the same validator (R-01 to R-05, EV-01) but may set amounts and outcomes the system itself may not (VAL-POLICY). Reject is a human denial: the return is closed with no refund and the reason `reviewer_rejected`. The reviewer sees the case summary, the policy checks, the risk score and confidence with their parts, the abuse investigation if one ran, similar past cases and what reviewers did on cases like this. They can ask the AI questions about the case; answers are advisory and logged, and never change the case.

### SLA-24: Review deadline

A case waiting for review should be decided within 24 hours (see the values table). Cases past the deadline are flagged by the scheduler.

### FR-14: Edits are re-validated

A reviewer's edit that breaks a hard rule is refused with the reasons, and the reviewer can correct it. A reviewer's decision can also be applied after execution failed and was compensated; it goes through the same validator and payment steps.

### MEMORY: Reviewer history is for people only

Every accepted review is recorded: what the AI proposed, what the person decided, and the case's policy facts. Reviewers see how others handled cases like this; the AI never reads it. Fixes based on it ship as a new policy or prompt version after passing the eval gate.

## Execution: moving money

### EXEC-ORDER: Order of the steps

A decision becomes a fixed sequence of steps written in the same transaction as the decision itself: set the disposition in the warehouse, close the return in the store, then the refund or store credit, then the customer message. The message is sent only after the refund succeeded.

### R-09: Re-check the balance before paying

Just before a refund, the payment relay re-reads the order's refundable balance and never refunds past it, even if the case was decided long before.

### EXEC-ONCE: Exactly once

Every external call carries an idempotency key derived from the case, the decision and the step, so a retry or a crash never pays twice. Only the payment relay holds the write keys; the AI workers can only read.

### FR-17: When a step fails

Temporary failures are retried with backoff. If a step fails permanently, the steps before the money step are undone in reverse order (reopen the return, reset the disposition), later steps are cancelled, and the case goes to a person with the error. A completed refund is never reversed automatically. If only the customer message fails, the refund stands and the failure is logged for follow-up.

### SHADOW: Shadow mode

In shadow mode (`SHADOW_MODE=true`) decisions are made and recorded but no step is executed.

## Customer messages

The outcome message to the customer is drafted by the AI and checked against the decision. If a draft fails twice, a fixed template is used instead, so a message always exists and never states more than was decided.

### CM-01: Every line, exactly as decided

The message states the outcome of every line exactly as decided (resolution and amount), and mentions no other lines.

### CM-02: The right total

The total refund stated must equal the decided total.

### CM-03: Only decided amounts

Every dollar amount in the message must be a decided line amount or the total.

### CM-04: No refund language when nothing was refunded

If nothing was refunded, the message may not say that money has been or is being returned.

### CM-05: The right payment route

Store credit may not be described as a refund to the original payment method, and a refund may not be described as store credit.

### CM-06: No promises beyond the decision

The message may not promise anything the decision did not grant: compensation, vouchers, discounts, replacements, exchanges, exceptions, guarantees or deadlines.

### CM-07: No internal talk

The message may not mention fraud, abuse, suspicion, risk, models, confidence, tiers, escalation or automation.

### CM-08: No personal data or placeholders

The message may not contain personal contact details or leftover placeholders, and must have a subject and a body.
