# Historical channel message classification

This is the classification step, not a new simulator. The historical forwarding service annotates existing admitted batch receipts before the historical materialization and replay gate. G5 and G6 still decide what can be recorded and replayed; the annotation cannot grant replay authority or change a verdict. It stores only category codes on the existing receipt and derives counts when read, so removing a receipt also removes its contribution. No message text, prices, model output or source identifiers are copied into the new fields.

The cohort is the authorized source for the existing batch owner. One original source message counts once, regardless of repeated forwards, edits, or scenario rows. A newer unclassified edit is not given an older label. The denominator includes unclassified observations; the analysis-without-numbers ratio applies only to the observed cohort. It is not a whole-channel percentage. In an already open private study, the terminal direct Telegram branch can record a confirmed numeric-free text analysis with only necessary source/receipt identity and its enum. Generic non-signals, provider failures, malformed reads, tests, showcases, and unverified or out-of-scope forwards remain excluded. Old stored batches are not reprocessed for this change.

| Classification | Meaning in this change |
| --- | --- |
| Complete | Structured terms pass the existing semantic gate and directional level checks. G6 continues through the existing path. |
| No stated stop | The existing projection contains a priceable setup with no stop in the text. Risk is undefined; not a full-hit cohort candidate. This change does not run a target-only simulation. |
| Percentage target | Explicit percent-only target syntax is detected separately from allocation and leverage. This change does not convert it into a price. |
| Entry zone | The entry range is labeled. The existing edge-order verdict is unchanged. Three independent scenarios and a range are not added by this change. |
| Analysis without numbers | A clearly marked numeric-free text analysis is counted in the observed non-auditable analysis ratio; it gets no new simulation path. |
| Success or result claim | Recognized reported outcomes or target-hit phrasing are tracked as unverified against the original. No synthetic link or claim comparison is created. |
| Unclassified / review | Insufficient or contradictory evidence is not assigned a complete verdict. |

Follow-on work should use the existing Telegram classification decision and authorized intake-attempt boundary for non-signal observations without retaining new raw text. Percentage price targets need explicit target-distance evidence rather than close allocations, leverage, or reported returns. Target-only replay needs a defined window and explicit unknown risk. Entry-zone scenarios must use a common supported window, market and candle basis and must not replace the edge verdict or count as more messages. Compare claims only after resolving a verified original and comparable independent replay evidence. The reader can propose and explain; deterministic policy and replay own calculations, accounting and persisted outcomes.
