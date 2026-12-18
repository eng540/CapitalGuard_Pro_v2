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
2. **Separate RFC 3161 TSA**: use an operator independent of the first witness and the hosting account. Both witnesses for a downloadable release must attest the same approved snapshot digest, not the digest of its embedded manifest. Keep the detached timestamp token and the certificate chain, verify imprint, TSA signature and validity independently against a separately trusted certificate, and record UTC verification results. It is trust in that issuer, not an indefinite availability or truth guarantee. No vendor, purchase, signing key, submission, or TSA exchange is authorized by this design. See the [RFC 3161 specification](https://www.rfc-editor.org/info/rfc3161/).

Neither witness substitutes for a detached product signature with an approved public key, prospectively declared coverage, or an independent check of the public file set. No status is promoted from design or fixture to live without public bytes, approved disclosure, independent readback and verified proofs.

## Offline intake of a detached RFC 3161 response

The offline intake takes a binary `TimeStampResp`, the existing full snapshot, the independently confirmed **snapshot** SHA-256 (not the manifest-only digest), the original approved scope inputs, and a separately trusted TSA CA PEM. Run on an offline Linux host with OpenSSL 3. The command does not contact a provider, spend money, publish anything, or write files:

```sh
python scripts/daily_public_manifest.py \
  --day "$DAY_UTC" --captured-at "$CAPTURE_UTC" \
  --approved-scopes approved-scopes.json --evidence channel-a.json channel-b.json \
  --verify-snapshot-timestamp snapshot.json --expected-sha256 "$INDEPENDENT_SNAPSHOT_SHA256" \
  --rfc3161-response response.tsr --trusted-tsa-ca trusted-tsa-ca.pem
```

A success means the canonical snapshot reproduces exactly from the declared inputs, matches the independent digest, and the response verifies for that exact SHA-256 imprint under the supplied TSA trust. The signed generation time is in the verified response; view it locally with `openssl ts -reply -in response.tsr -text` only after verification. A missing response or trust file, changed bytes, wrong imprint or algorithm, bad chain, and verifier error all fail without a success status. Do not source trust from the received response or treat a test CA, a calendar receipt, or a signed timestamp as proof of release, source truth, completeness, a CapitalGuard signature, or two independent witnesses. Offline verification does not fetch revocation information; production witness selection, trust distribution and revocation policy remain separate decisions, and the offline Bitcoin verification path below has not obtained a real external witness. The archive bytes and public release flags do not change.

## Offline intake of a detached Bitcoin OpenTimestamps proof

An already-upgraded `.ots` proof can be matched against a separately trusted raw 80-byte Bitcoin block header without an RPC call or any calendar contact. Install the optional, hash-pinned `requirements-archive-bitcoin.txt` wheels into an isolated Linux x86-64 operator environment from an approved wheel directory (`pip install --no-index --require-hashes --find-links WHEELS -r requirements-archive-bitcoin.txt`). Nothing is added to production dependencies. The upstream `ots verify` workflow can query a calendar to upgrade an incomplete proof; this command uses only its local proof parser and does not upgrade or submit anything.

Obtain the raw header, block height and hash from an independently trusted, fully validated Bitcoin mainnet chain after applying the agreed confirmation policy. Do not take the trusted reference from the `.ots` bundle, calendar, snapshot or hosting account. Obtain the approved UTC scopes, capture time and independent **whole snapshot** hash as for the unsigned preflight. Then, with both evidence files already local:

```sh
python scripts/daily_public_manifest.py --day "$DAY_UTC" --captured-at "$CAPTURE_UTC" \
  --approved-scopes approved-scopes.json --evidence channel-a.json channel-b.json \
  --verify-snapshot-bitcoin snapshot.json --expected-sha256 "$INDEPENDENT_SNAPSHOT_SHA256" \
  --ots-proof snapshot.json.ots --bitcoin-header block.header \
  --bitcoin-height "$TRUSTED_BLOCK_HEIGHT" --bitcoin-block-hash "$TRUSTED_BLOCK_HASH"
```

`OTS_PROOF_MATCHES_SUPPLIED_BITCOIN_HEADER` reports the snapshot digest, matched height and block-header time after canonical snapshot verification, SHA-256 imprint verification, separately supplied header hash verification and matching Merkle commitment. A pending calendar proof is not a Bitcoin attestation. This tool does not establish chain membership, finality, witness independence, exact publication time, signature by CapitalGuard or issuer truth; the operator is responsible for obtaining the independently trusted chain reference. No real witness, release, submission, signing or changed v1 state results from a synthetic fixture or a local match alone.
