# Private forward routing (decision, 2026-11-29)

A private forward has one group-0 consumer: an explicit channel-linking step, an active historical STAGING
conversation, or the ordinary historical forward handler. Active STAGING used to let the same update reach
the legacy live parser in group 1. STAGING now consumes the update on both success and ordinary failure
while preserving its conversation state. The competing legacy conversation is no longer registered.
Old fwd_parse buttons only ask the user to re-forward; independent save-template buttons still work.
Both Telegram historical entry points use the same origin and payload adapter and preserve their distinct
validation and staging policies. Web intake with user-entered provenance is not a verified Telegram forward.

Why: the legacy card created a user trade from an unreviewed AI parse and showed "Analysis Failed" for a message
that simply had no signal. Historical intake classifies first (local parser, then AI service) and stages only
a real signal.

Not removed: the legacy handler code. Not claimed: that forward-to-create-trade still exists. A user who wants to
open a paper trade from a signal uses the private /rec (quick), /newrec or /editor flows, which create and
publish a recommendation through the creation service. Re-enabling a forward-to-trade path is a product change:
route it explicitly (a command or a button on the historical preview) instead of letting both groups answer.
Ordinary no-signal and analysis-unavailable responses stay with the Historical consumer. An error in
that consumer reaches the application error handler without starting the old group-1 parser. This
routing guarantee is not durable exactly-once import or Telegram delivery.
