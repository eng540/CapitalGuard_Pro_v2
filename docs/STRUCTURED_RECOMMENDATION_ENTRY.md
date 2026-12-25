# Structured recommendation entry and evidence

## One creation and tracking path

1. The existing Telegram preview keeps weighted legs, range edges, target shares, the stop condition and unread fields. A later review token binds the exact financial terms and analyst; the existing confirmation rejects changed or incomplete terms. Historical forwarded cards cannot enter this path.
2. The existing Core creation service records the reviewed `EntryPlan` on its recommendation and uses the existing activation latch. After commit the existing active-trigger index selects candidates. The same row-locked lifecycle stages an original venue cut before any effect. It does not use preview time, received price or a restart cursor as the acceptance cut.
3. Keep the realized basis distinct from the written entry. A target seen before any proved fill records an unresolved reason only, not a fill or cancellation. A target before a pending leg after a proved fill cancels that leg; the target share applies to the funded quantity. A continuous deeper stop with both proved fills settles both. Gaps, time ties, missing bars or precision the existing storage cannot represent do not advance the result.
4. The current publication outbox keeps its authorized channels. The existing card displays canonical terms and supported basis rather than a scalar fallback. Following requires the exact sent publication and current membership in that publishing source. The linked follower is a read-only monitor, not a separate trade or portfolio return. The current source terms and result cannot be read through a cancelled or unverifiable grant or through the old public scalar details route.

## Data and capacity

Startup assigns the evidence registry on the existing price stream. There is no operator-selected `NATIVE_PLAN_WATCH_SCOPE`. Active, reviewed Spot and Futures plans supply market/symbol/UTC interval keys. Sharing a key reuses the stream. A touch-only plan needs no kline. Admission allows four concurrent scopes per process and up to eight plans per scope. An over-cap plan awaits evidence without subscribing a new stream. A plan whose source remains unavailable cannot write an exit. Spot plans depend on the existing Spot market feed; Futures plans use the existing Futures socket. No new credentials or configuration surface.

The existing Binance socket batches the scope changes, paces extra control messages at one per second, and requires the matching subscription acknowledgment. Final `x=true` candles do not enter the scalar quote queue. An explicit final bar is separate from contiguous exact trade and individual-ID intervals around each due boundary. A historical REST row's scheduled close time is not a finality flag. Futures aggTrade omits insurance/ADL trade classes; PLAN ordering is therefore proved only while the individual trade-ID intervals stay contiguous — an omission gaps the interval and the plan holds unproved instead of guessing across it. Legacy Futures and Spot recommendations keep their existing behavior.

The producer can add up to four kline streams across both venue sockets (about two inbound frames per second total for supported minute-and-longer intervals, per process). Up to four aggregate trade streams may be newly needed for admitted symbols not already quoted; their inbound rate depends on market activity. No extra REST endpoint, polling loop or socket is introduced. The evidence window uses 4,096 points and eight final bars per scope as transient memory limits, not a lifetime event cap. Each checked contiguous slice advances the durable exact predecessor, individual trade interval and rolling digest under the existing row lock; the owner discards acknowledged history only after commit, without changing the original fence or forgetting the event ledger. If the durable predecessor cannot be independently rejoined after disconnect/restart, a required bar is missing, or a slice is lost or ambiguous, PLAN does not advance past it. Disposable PostgreSQL proof processes 100,000 ordered observations through a conditional close without keeping the full prefix. This does not certify production CPU/DB density or recovery through a Binance outage.

## Zone and weighted creation (2026-12-25, package after outputs A–G)

Present-day creation in the bot preview, Web and Mini App shares one contract:
a zone is one 100% LIMIT order at the first touched edge (no split, no
midpoint), and a weighted plan carries two to twelve legs with stated shares
at 0.01% precision totalling at most 100%; the unallocated remainder is
declared unfunded, never normalized. An unstated share stays distinct from an
explicit written 0 and blocks approval by name. Either market and either side
are admitted (Spot stays LONG-only); approval binds the exact terms through
the Telegram review or the signed Web preview. A stop beyond deeper legs
fills those legs first in a continuous market and never cancels them; only a
target exit before a deeper fill cancels it. A gap or candle-close order is
proved by ordered evidence or held pending, never guessed. Results use one
basis on planned capital, present and historical (owner decision
2026-12-23 22:11 Aden), with funded and unfunded shares declared on the card
and event notices.
