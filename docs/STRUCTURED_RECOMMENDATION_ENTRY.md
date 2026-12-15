# Structured recommendation entry and evidence

Status: the editor, canonical terms, order evaluation and the recommendation writer have local and synthetic database coverage. Live source admission and publication are not enabled by this change.

## One creation path

1. The existing Telegram preview owns `entry_terms`, the stop timeframe, and any field that the reader could not establish. Its one reply updates the same preview. The historical forwarded card is a separate existing review surface and must retain its current restrictions; it is never a source of live acceptance.
2. `canonical_entry_plan_from_preview` maps a representable creation preview to the Core `EntryPlan`. It does not approve the preview. A future qualified acceptance must carry those exact terms and review revision into the existing `CreationService.create_and_publish_recommendation_async` when that writer can bind the approved evidence owner. The scalar writer currently refuses a structured payload and the preview keeps unsupported approvals disabled. There is no new route, writer or acceptance token.
3. The accepted recommendation is the only owner of `entry_plan_terms`. The nullable field is additive. No old `entry`, result, or event is backfilled. Structured effects are staged through `LifecycleService.stage_native_stage_b` under its existing acceptance-cut validation and recommendation row lock. An earlier uncommitted cut cannot authorize an effect. Ordered fill, target/partial and final-close events persist the authorized basis. UI and result code must never use the written scalar as a substitute for these fills.

## Evidence and accounting

- A verified target before an unfilled entry cancels that leg. Target allocation is a share of the actually filled quantity; it cannot reverse the cancellation or refund an unfilled leg into the result.
- A continuous deep stop with two ordered fills closes the full proven size. A jump that does not establish the second fill, a conflicting order, or a missing market window does not write an exit or advance a checkpoint. The recorded progress reason is diagnostic only.
- A range is one order at the first proven edge. A CMP reference is display evidence, not the price paid in the paper calculation. Its modeled fill needs the first qualified point after an accepted source cut.
- The existing Binance candle reader can carry its provider close timestamp without an extra fetch. That timestamp by itself does not establish finality. The plan evaluator also requires the exact venue, symbol, timeframe, sealed ordered trades around every due UTC close, and agreement between the candle's close and the final trade inside that candle. It refuses a partial bar, a missing earlier bar and an unorderable tie.

## What still gates live effects

Core does not yet receive qualified accepted live plan terms and the sealed trade/candle pair. The existing generic live recovery callback cannot provide this on construction; the dedicated Spot paper scope is not acceptance for an ordinary plan. Any future connection must use the existing venue intake and bounded evidence owner, not extra polling, a second subscriber, or scalar fallback. Producer identity, acceptance order, capacity and restart replay must be proved before enabling acceptance.

Until the follower and channel contracts consume confirmed plan terms and entry basis, existing follower creation and both publication paths refuse a structured row rather than producing a misleading scalar position or card. The lifecycle writer also refuses a structured row if a prior follower or publication already exists. These are safety fences, not evidence of a live release or a redesign of the ordinary card.
