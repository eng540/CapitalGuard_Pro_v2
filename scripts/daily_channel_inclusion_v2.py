"""Offline channel-pair membership in an unsigned v2 commitment to a v1 snapshot."""
import hashlib
import hmac
import json
import re
from datetime import date

from scripts import daily_public_manifest as v1

CONTRACT = 'capitalguard_daily_channel_inclusion_v2'
LABEL = b'CapitalGuard/archive/channel-inclusion/v2\0'
HEX = re.compile(r'[a-f0-9]{64}', re.ASCII)
MAX_BYTES = 8 * 1024 * 1024
SCOPE_KEYS = {'analyst_code', 'channel_code', 'records', 'denominator', 'exclusions',
              'sha256', 'canonical_bytes'}
PROOF_KEYS = {'contract', 'day_utc', 'snapshot_sha256', 'scope_count', 'scope_index', 'scope', 'siblings'}


def _schema(obj, keys):
    if type(obj) is not dict or obj.keys() != keys:
        raise ValueError('unexpected proof or snapshot shape')
    return obj


def _digest(value):
    if type(value) is not str or not HEX.fullmatch(value):
        raise ValueError('expected a lowercase SHA-256 hexadecimal digest')
    return bytes.fromhex(value)


def _day(value):
    if type(value) is not str or date.fromisoformat(value).isoformat() != value:
        raise ValueError('expected YYYY-MM-DD UTC day')
    return value


def _scope(value):
    _schema(value, SCOPE_KEYS)
    v1._code(value['analyst_code'])
    v1._code(value['channel_code'])
    _digest(value['sha256'])
    for key in ('records', 'denominator', 'canonical_bytes'):
        if v1._count(value[key]) > MAX_BYTES:
            raise ValueError('scope field too large')
    if not value['canonical_bytes']:
        raise ValueError('missing canonical report bytes')
    v1._count_map(value['exclusions'])
    if value['denominator'] + sum(value['exclusions'].values()) != value['records']:
        raise ValueError('scope counts do not reconcile')
    return value


def _hash(domain, payload):
    return hashlib.sha256(LABEL + domain + b'\0' + payload).digest()


def _leaf(scope):
    return _hash(b'leaf', v1.canonical(scope))


def _node(left, right):
    return _hash(b'node', left + right)


def _root(day, snapshot_digest, count, tree):
    envelope = {'day_utc': day, 'snapshot_sha256': snapshot_digest, 'scope_count': count}
    return _hash(b'root', v1.canonical(envelope) + tree)


def _snapshot(raw):
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_BYTES:
        raise ValueError('bounded exact v1 snapshot bytes required')
    try:
        data = json.loads(raw.decode('utf-8'), object_pairs_hook=v1._pairs,
                          parse_float=v1._invalid_number, parse_constant=v1._invalid_number)
        _schema(data, {'contract', 'manifest', 'reports'})
        if data['contract'] != 'capitalguard_daily_snapshot_v1':
            raise ValueError('unsupported snapshot contract')
        manifest = data['manifest']
        scopes = [_scope(s) for s in v1._list(manifest['scopes'])]
        expected = [[s['analyst_code'], s['channel_code']] for s in scopes]
        rebuilt = v1.build_snapshot(day=manifest['day_utc'], captured_at=manifest['capture_declared_utc'],
                                    approved_scopes=expected, reports=data['reports'])
    except (KeyError, TypeError, RecursionError) as exc:
        raise ValueError('malformed v1 snapshot') from exc
    if not hmac.compare_digest(raw, rebuilt):
        raise ValueError('v1 snapshot canonical reconstruction mismatch')
    return _day(manifest['day_utc']), scopes


def build_proof(snapshot_bytes, *, analyst_code, channel_code):
    """Return hex root and proof. Rebuilding bytes does not authorize or publish them."""
    pair = (v1._code(analyst_code), v1._code(channel_code))
    day, scopes = _snapshot(snapshot_bytes)
    index = next((i for i, s in enumerate(scopes) if (s['analyst_code'], s['channel_code']) == pair), None)
    if index is None:
        raise ValueError('scope not in this snapshot; no inclusion proof')
    level = [_leaf(s) for s in scopes]
    siblings = []
    cursor = index
    while len(level) > 1:
        peer = cursor ^ 1
        if peer < len(level):
            siblings.append(level[peer].hex())
        level = [_node(level[i], level[i+1]) if i+1 < len(level) else level[i]
                 for i in range(0, len(level), 2)]
        cursor //= 2
    digest = hashlib.sha256(snapshot_bytes).hexdigest()
    root = _root(day, digest, len(scopes), level[0]).hex()
    proof = {'contract': CONTRACT, 'day_utc': day, 'snapshot_sha256': digest, 'scope_count': len(scopes),
             'scope_index': index, 'scope': scopes[index], 'siblings': siblings}
    return root, proof


def verify_proof(proof, *, expected_root, expected_day, analyst_code, channel_code):
    """Verify expected scope/day against a separately trusted root, never one from the proof."""
    root = _digest(expected_root)
    _schema(proof, PROOF_KEYS)
    if proof['contract'] != CONTRACT or proof['day_utc'] != _day(expected_day):
        raise ValueError('wrong proof contract or UTC day')
    _digest(proof['snapshot_sha256'])
    count, cursor = v1._count(proof['scope_count']), v1._count(proof['scope_index'])
    if not 0 <= cursor < count <= MAX_BYTES:
        raise ValueError('invalid scope index or count')
    scope = _scope(proof['scope'])
    if (scope['analyst_code'], scope['channel_code']) != (v1._code(analyst_code), v1._code(channel_code)):
        raise ValueError('wrong analyst/channel pair')
    siblings = v1._list(proof['siblings'])
    if len(siblings) > (count-1).bit_length():
        raise ValueError('extra proof siblings')
    current = _leaf(scope)
    width = count
    used = 0
    while width > 1:
        if (cursor ^ 1) < width:
            if used == len(siblings):
                raise ValueError('missing proof sibling')
            adjacent = _digest(siblings[used])
            used += 1
            current = _node(adjacent, current) if cursor % 2 else _node(current, adjacent)
        cursor //= 2
        width = (width + 1) // 2
    if used != len(siblings) or not hmac.compare_digest(root, _root(expected_day, proof['snapshot_sha256'], count, current)):
        raise ValueError('proof does not match the independently supplied root')
    return scope
