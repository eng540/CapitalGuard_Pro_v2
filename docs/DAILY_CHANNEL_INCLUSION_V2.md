# Offline channel inclusion v2 (unsigned, not anchored)

A channel proof is for one exact `(analyst_code, channel_code)` in one ended UTC day's existing canonical v1 snapshot. An explicitly included empty scope is a member. Generation refuses a missing scope; failure or a missing proof is not a claim of cryptographic non-membership. The library reads only provided bytes, reproduces and compares the whole v1 package, then uses its ordered scope records. It does not write or modify the v1 exporter, manifest, existing verifier, or Web routes. Reconstruction checks self-consistency, not whether inputs were approved or complete in the outside world.

## Format

Using the exact v1 canonical encoding, define `H(domain, payload) = SHA256(ASCII("CapitalGuard/archive/channel-inclusion/v2") || 00 || ASCII(domain) || 00 || payload)`; `00` is a NUL byte. A leaf is `H("leaf", canonical(v1 scope summary))`. Scope order is v1's lexicographic analyst/channel ordering. An internal node is `H("node", 32-byte left || 32-byte right)`. At an odd-width level, promote the unpaired last node unchanged. The root is `H("root", canonical({day_utc, snapshot_sha256, scope_count}) || 32-byte tree root)`. `snapshot_sha256` is lowercase SHA-256 of exact v1 snapshot bytes. There is no zero-scope tree; the v1 snapshot requires a nonempty approved scope inventory.

`capitalguard_daily_channel_inclusion_v2` proof carries the root envelope fields, `scope_index` (zero-based), the exact v1 `scope` summary, and `siblings` (bottom-up lowercase SHA-256 hex, skipping levels at which the node is promoted). Direction is derived from index and width, not trusted from a submitted text field. The scope summary has only public analyst/channel codes, counts, exclusion counts, and the canonical report digest/length. The proof does not include private data, source reports, raw channel IDs or sibling scope metadata.

```python
from scripts.daily_channel_inclusion_v2 import build_proof, verify_proof

root, proof = build_proof(snapshot_bytes, analyst_code="AN-SAMPLE", channel_code="CH-1")
scope = verify_proof(proof, expected_root=separately_trusted_root,
                     expected_day="2026-12-17", analyst_code="AN-SAMPLE", channel_code="CH-1")
```

`root` from the first line is an unsigned candidate to be compared through a separately trusted source in a real verification, not its own trust anchor. The verifier requires a separately supplied root and expected day/pair. A valid result only proves that scope summary against that root; it is not a signature, anchor, receipt, statement about other datasets, or proof that a live archive exists. This draft adds no deployment setting, register entry, publisher, browser route, key, witness, historical backfill, or actual data.
