# Daily public evidence fingerprint proposal

This branch is an offline generator only. It creates no hosted day, signing key, signature, external submission or anchor. Inputs are owner-approved, complete channel scope exports of the existing Core C public evidence file (`public_evidence_file_v1`). No private dossier, raw recommendation dump or selected winning examples are allowed. An existing Telegram post does not itself approve anonymous republishing. A production day requires the approved public scope inventory and exact UTC cohort export from Core; this branch has exercised fixtures, not a production release.

## Population and bytes

- Once a date has ended, export each approved analyst/channel pair from the same no-account Core evidence URL (`?day=YYYY-MM-DD`, one completed UTC day): creation UTC `00:00:00` inclusive to next day exclusive. Export the entire cohort as seen at one recorded capture time. A row may still be open. Capture time is a supplied snapshot label, not a certified event time. Generate materialized inputs in a consistent read before freezing them. The day filter uses the existing full-scope cap and uniform 404 on a bad, current or future day; this slice does not enable the default-denied public population. This script cannot itself prove DB snapshot isolation or that an omitted scope was approved.
- Include a genuine empty export for an approved pair with no records. Missing scopes and partial files fail rather than becoming empty. Results from multiple channel scopes are not summed because they may overlap. Freeze the exact snapshot and the original scoped files; any correction makes a new version that can refer to a previous fingerprint, not an overwrite.
- `CG-CANONICAL-JSON-1`: JSON strings preserve Unicode code points (no normalization), with conventional JSON escapes, UTF-8, no BOM, whitespace or trailing newline. ASCII object keys are in ascending lexicographic order, decimal values are strings, and JSON numeric literals are safe-range integers only. Duplicate object keys, fractions, non-finite values and lone surrogates are rejected. The loader validates exact fields at the file, scope, analyst, performance, record and lifecycle-price-source levels; malformed types and extra fields fail instead of entering the digest. Do not use formatters as the canonicalizer.
- Sort each scope file's `records` array by the same canonical JSON bytes for each record, retaining multiplicity; preserve other arrays as declared. Digest that entire canonical file with SHA-256. Sort the manifest scopes by `(analyst_code, channel_code)`. Manifest hash is SHA-256 of the exact UTF-8 manifest bytes, independent of filenames/order. `NOT_SIGNED` and `NOT_ANCHORED` remain factual states of these bytes; any future signatures or attestations must be detached.
- The approved scope file is an array of exact `[analyst_code, channel_code]` pairs maintained by the owner. Recompute from the same paired public file inputs and day/capture and compare manifest bytes and digest; `sha256sum manifest.json` or the existing browser verifier checks the manifest bytes against an independently obtained reference digest.

```sh
python scripts/daily_public_manifest.py \
  --day 2026-12-17 --captured-at 2026-12-18T03:00:00+00:00 \
  --approved-scopes approved-scopes.json --evidence channel-a.json channel-b.json \
  --output manifest.json
sha256sum manifest.json
```

## External witnesses, proposed only

1. **OpenTimestamps / Bitcoin**: publish a detached proof after upgrade and independently check against a Bitcoin Core node, not just a calendar promise. Two calendars can provide redundancy but are not two independent anchoring mechanisms. Calendar response alone is pending, not verified anchoring. Chain attestation proves existence by the witnessed time, not original publication time, source truth or completeness. See [standard overview](https://opentimestamps.org/) and [upstream verify instructions](https://github.com/opentimestamps/opentimestamps-client).
2. **Separate RFC 3161 TSA**: submit the same approved manifest digest to an operator independent of the first witness and the hosting account. Keep the detached timestamp token and the certificate chain, verify imprint, TSA signature and validity independently against a separately trusted certificate, and record UTC verification results. It is trust in that issuer, not an indefinite availability or truth guarantee. No vendor, purchase, signing key, submission, or TSA exchange is authorized by this design. See the [RFC 3161 specification](https://www.rfc-editor.org/info/rfc3161/).

Neither witness substitutes for a detached product signature with an approved public key, prospectively declared coverage, or an independent check of the public file set. No status is promoted from design or fixture to live without public bytes, approved disclosure, independent readback and verified proofs.
