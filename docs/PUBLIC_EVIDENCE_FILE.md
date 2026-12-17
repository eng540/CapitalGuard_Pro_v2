# Public evidence file (Core)

Anonymous browser/download URLs return the same allowlisted JSON card and ledger, without Telegram, login, init data, or API key:

- `/api/public/evidence/analysts/{analyst_code}`: an analyst across explicitly approved channels, de-duplicated by recommendation.
- `/api/public/evidence/analysts/{analyst_code}/channels/{channel_code}`: the same projection restricted to one approved channel.

`PUBLIC_EVIDENCE_FILE_APPROVALS` is empty by default. A release needs owner approval of the exact analyst and channel identities, active catalog entries, public analyst profile, and an exact `SENT CREATE` publication matched to a stored original post. Existing access-controlled files and membership grants remain unchanged. Neither a profile's public flag alone nor a Telegram publication alone admits the record. HTTP 404 has the same shape for nonexistent, revoked, and unapproved records. No response is cached while a grant can be withdrawn. No release settings change is part of this PR.

Both existing URLs accept an optional single `day=YYYY-MM-DD` for an ended UTC day: record creation from UTC midnight inclusive to the next midnight exclusive. Invalid, duplicated, current or future dates use the same uniform no-store 404. The scope declares the bounds; eligibility and full-file size checks are unchanged. The channel file is the offline archive generator input.

The public ledger reuses Core C's scalar recommendation population, classification and result contract. All records within the declared scope are shown, including losses, open states and unmeasurable outcomes. A scope greater than the interim limit of 1,000 records fails as unavailable rather than truncating. This is not the final global limit: use snapshot-bound cursor pagination for later browsing, with counts computed once over the full fixed population and a complete export; no page is an independent performance sample. Below 30 measurable outcomes, the public file shows neither a win rate nor a verdict; received reconciles to the measurable denominator plus named reasons for exclusion. Results are model price outcomes with a basis, not fills, fees, or capital returns. The lifecycle print source is shown only when stored, validated and matched to the exact record's market and asset. Aggregate/truncated, absent or unsupported provenance is not promoted to observed evidence. The endpoint does not expose Telegram/account IDs, usernames, bios, private notes, raw event payloads, or internal post identifiers.

The no-account Core JSON is the first surface. This change does not claim a public browser-rendered gallery, historical archive, independent anchor, CDN rollout, or production release.
