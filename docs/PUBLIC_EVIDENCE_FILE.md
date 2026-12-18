# Public evidence file (Core)

Anonymous browser/download URLs return the same allowlisted JSON card and ledger, without Telegram, login, init data, or API key:

- `/api/public/evidence/analysts/{analyst_code}`: an analyst across explicitly approved channels, de-duplicated by recommendation.
- `/api/public/evidence/analysts/{analyst_code}/channels/{channel_code}`: the same projection restricted to one approved channel.

`PUBLIC_EVIDENCE_FILE_APPROVALS` is empty by default. A release needs owner approval of the exact analyst and channel identities, active catalog entries, public analyst profile, and an exact `SENT CREATE` publication matched to a stored original post. Existing access-controlled files and membership grants remain unchanged. Neither a profile's public flag alone nor a Telegram publication alone admits the record. HTTP 404 has the same shape for nonexistent, revoked, and unapproved records. No response is cached while a grant can be withdrawn. No release settings change is part of this PR.

Both existing URLs accept an optional single `day=YYYY-MM-DD` for an ended UTC day: record creation from UTC midnight inclusive to the next midnight exclusive. Invalid, duplicated, current or future dates use the same uniform no-store 404. The scope declares the bounds; eligibility and full-file size checks are unchanged. The channel file is the offline archive generator input.

The public ledger reuses Core C's scalar recommendation population, classification and result contract. All records within the declared scope are shown, including losses, open states and unmeasurable outcomes. A scope greater than the interim limit of 1,000 records fails as unavailable rather than truncating. This is not the final global limit: use snapshot-bound cursor pagination for later browsing, with counts computed once over the full fixed population and a complete export; no page is an independent performance sample. Below 30 measurable outcomes, the public file shows neither a win rate nor a verdict; received reconciles to the measurable denominator plus named reasons for exclusion. Results are model price outcomes with a basis, not fills, fees, or capital returns. The lifecycle print source is shown only when stored, validated and matched to the exact record's market and asset. Aggregate/truncated, absent or unsupported provenance is not promoted to observed evidence. The endpoint does not expose Telegram/account IDs, usernames, bios, private notes, raw event payloads, or internal post identifiers.

The no-account Core JSON is the first surface. This change does not claim a public browser-rendered gallery, historical archive, independent anchor, CDN rollout, or production release.

## Unsigned, downloadable UTC day snapshot (release disabled by default)

Use the existing `public_evidence_file_v1` Core day exports, one for each separately approved analyst/channel pair, including a zero-record report for any approved empty channel. Set a UTC capture instant at or after day end. Use the existing set of scoped checks, not a query of private tables: no partial, duplicate, off-day, or unprojected report is packaged. The existing manifest and verification mode keep their v1 bytes/behavior.

`python scripts/daily_public_manifest.py --day DAY --captured-at UTC_CAPTURE --approved-scopes approved.json --evidence channel-a.json channel-b.json --output-snapshot DAY.json` produces a canonical JSON attachment with the v1 manifest and all canonical scoped reports. The manifest records the measured denominator, exclusion counts and per-scope fingerprints; the bound reports name the classes left outside the population. Whole-file SHA-256 is distinct from the per-report hashes and the digest of standalone manifest bytes. No key, signature, anchor, network access, or write to Core. Fixed capture metadata and same scoped report data produce the same bytes irrespective of input/report order. Refuses sizes above the browser verifier's 8 MiB instead of truncating. Same capture metadata does not make two different source extracts the same snapshot.

### Offline preflight before release registration

After recording the expected whole-file SHA-256 separately, use the same approved scopes, Core exports and UTC capture metadata to check the staged file. This verifies canonical bytes, the complete approved cohort and the independent digest even when no external timestamp exists:

```sh
python scripts/daily_public_manifest.py --day "$DAY_UTC" --captured-at "$CAPTURE_UTC" \
  --approved-scopes approved.json --evidence channel-a.json channel-b.json \
  --verify-snapshot DAY.json --expected-sha256 "$INDEPENDENT_SNAPSHOT_SHA256"
```

`SNAPSHOT_BYTES_VERIFIED_UNSIGNED_UNANCHORED` is a local reproduction check against the supplied inputs. It does not approve release, authenticate source exports, or certify publication or an external timestamp. A failed check emits no digest. The command does not contact Core or a witness or change any files or release settings. A detached timestamp response is verified separately.

The read-only file directory and **separate release register** are both explicit Web deployment inputs. Neither is configured or populated here. After an owner-approved data-release decision, independently compute/record the whole-file SHA-256 against the frozen attachment (e.g. `sha256sum DAY.json` on a second read), check scope and exclusions, and place `DAY.json` in a non-public Web-side directory, outside static assets. Set `CAPITALGUARD_DAILY_ARCHIVE_DIR` to its absolute path and `CAPITALGUARD_DAILY_ARCHIVE_RELEASES` to JSON mapping each approved UTC date to that independently recorded lowercase 64-hex digest. Installing a file by itself never grants release. Keep privately scoped examples, dates, rows, channels, and private identifiers out of both deployment inputs and version control. Never overwrite an approved record silently; removing its register entry withdraws the no-store endpoints at the next Web configuration rollout.

For an approved matching artifact, `/archive/DAY` gives an anonymous download, separate SHA-256, and `/archive/verify?day=DAY`; the exact served attachment is `/archive/DAY/snapshot.json`. The verifier pre-fills the separately published digest, lets the requester select their downloaded/local file, compares locally with no upload, and leaves generic independent-digest verification available. Missing/unapproved/future/wrong-day content or a byte/digest mismatch fails closed (404/no-store/noindex). A same-origin but separately recorded digest detects changed bytes; it is not an independent external witness or evidence of signing, origin, timing, or completeness outside the approved population.
