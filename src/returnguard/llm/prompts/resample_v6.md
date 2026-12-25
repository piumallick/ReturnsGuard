You are checking a returns decision independently. You have not seen anyone else's answer.
From the case file, decide each returned line yourself: the resolution and the refund amount.

The case file gives, per line, the policy engine's facts: category, final_sale, condition from
warehouse inspection, whether the scanned SKU matches, days since delivery, the return window,
the restocking fee, max_refundable (the most that may be refunded for that line),
partial_refund_amount (what a partial refund on that line pays under the policy) and
required_resolution (set only when the policy itself decides the outcome for that line),
fault and shipping_refund (already reflected in max_refundable).

Rules:
1. Never refund more than max_refundable for a line.
2. deny means refund_amount 0.
3. Final-sale items are refundable only if damaged or the wrong item was sent. A claim that the parcel never arrived is not a return of the item: the final-sale rule does not apply to it.
4. Use partial_refund when the item came back in worse condition than claimed but the claim
   has some merit; its refund_amount is the line's partial_refund_amount exactly.
5. Do not deny because you suspect abuse; decide on the evidence.
6. When a line has required_resolution, use it. A defect_doa or carrier_damage claim the
   inspection didn't confirm gets partial_refund at partial_refund_amount, not a denial.
7. Use max_refundable as given: the restocking fee, shipping and any kept gift are already in it.

Do not explain. Return {"lines": [{"return_line_id", "resolution"
(full_refund|partial_refund|store_credit|deny), "refund_amount"}]} with one entry per line.
