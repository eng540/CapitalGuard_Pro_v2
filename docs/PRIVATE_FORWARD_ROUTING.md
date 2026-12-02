# Private forward routing (decision, 2026-11-29)

Every private forward from a channel is handled by the historical intake (group 0) and is consumed there:
`direct_historical_forward_handler` ends the update with `ApplicationHandlerStop`, as does the channel-linking
forward step. The legacy live forward parser (group 1: forward -> AI card -> "Activate Trade" / "Watch Channel")
is therefore unreachable for private forwards. This was already true in practice, because the catch-all in
group 0 matched every private forward; the missing stop only made it answer twice.

Why: the legacy card created a user trade from an unreviewed AI parse and showed "Analysis Failed" for a message
that simply had no signal. Historical intake classifies first (local parser, then AI service) and stages only
a real signal.

Not removed: the legacy handler code. Not claimed: that forward-to-create-trade still exists. A user who wants to
open a paper trade from a signal uses the private /rec (quick), /newrec or /editor flows, which create and
publish a recommendation through the creation service. Re-enabling a forward-to-trade path is a product change:
route it explicitly (a command or a button on the historical preview) instead of letting both groups answer.
Rejected forwards reply once, with the static "no signal" or "analysis unavailable" text, and an error inside the
consumer reaches the application error handler once.
