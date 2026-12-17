# D: Historical corrections and channel following

## Corrections

The existing historical correction command still owns semantic validation and the one effective draft. The original message revision, receipt text/hash and earlier evidence candidates are not rewritten. A correction appends the new evidence candidates and one `WebCommandAudit` record with the authenticated actor, receipt, time, method and before/after values. The owner-visible private batch detail returns ordered correction history within its original receipt row. Older corrections represented only by the preexisting last-correction metadata are not reconstructed or presented as a complete historical ledger.

The batch is locked before checking the command key, as in owner review. The key is scoped to actor, batch and receipt and survives more than the preexisting ten-key history. A replay has no new effects and reads current results, including later corrections. The Web editor holds the same UUID for an unchanged retry and closes its in-flight click race. Batch summaries do not fetch detailed correction history. There is no new calculation, source reprocessing or channel publication.

## Following

The signed Workspace manages the actor's existing `WatchedChannel` row, including paused rows. Pausing or resuming is a state change, not deletion, trade closure, a Telegram subscription change, or a new watch row. State changes lock the same row as the forward/copy and recommendation-follow admission paths. A stale opposing change requires a fresh read. New following from that channel stops before the creation/dedup path; already tracked rows stay visible and enrolled in the existing alert index. A paused watch does not mute posts in the Telegram channel, and does not suppress alerts about an already tracked position. Direct input without a channel is unaffected.
