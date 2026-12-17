from copy import deepcopy
from hashlib import sha256
import json

import pytest

from scripts import daily_public_manifest as v1
from tests.test_daily_public_manifest import ARGS, _reports


def test_empty_approved_channel_is_a_member_without_changing_v1_bytes():
    from scripts.daily_channel_inclusion_v2 import build_proof, verify_proof

    reports = _reports()
    before = v1.build_snapshot(**ARGS, reports=reports)
    reversed_reports = list(reversed(deepcopy(reports)))
    assert before == v1.build_snapshot(**ARGS, reports=reversed_reports)
    pair = ARGS['approved_scopes'][1]
    root, proof = build_proof(before, analyst_code=pair[0], channel_code=pair[1])
    result = verify_proof(proof, expected_root=root, expected_day=ARGS['day'],
                          analyst_code=pair[0], channel_code=pair[1])
    assert result['records'] == 0
    assert result['sha256'] == next(s['sha256'] for s in json.loads(before)['manifest']['scopes']
                                    if [s['analyst_code'], s['channel_code']] == pair)
    assert proof['snapshot_sha256'] == sha256(before).hexdigest()
    assert v1.build_snapshot(**ARGS, reports=reports) == before


def _fixture_proof(count):
    from scripts.daily_channel_inclusion_v2 import build_proof
    from tests.test_daily_public_manifest import _fixture

    reports = [_fixture(f'CH-{i}', [], 0) for i in range(count)]
    pairs = [['AN-SAMPLE', f'CH-{i}'] for i in range(count)]
    day = ARGS['day']
    snapshot = v1.build_snapshot(**{**ARGS, 'approved_scopes': pairs}, reports=reports[::-1])
    return snapshot, day, [build_proof(snapshot, analyst_code=pair[0], channel_code=pair[1])
                           for pair in pairs]


@pytest.mark.parametrize('count', [1, 2, 3, 5, 8])
def test_same_root_for_all_members_and_independent_fold(count):
    from scripts.daily_channel_inclusion_v2 import verify_proof

    snapshot, day, roots_and_proofs = _fixture_proof(count)
    # A separate reference fold reads canonical v1 manifest scope order directly.
    sha = sha256(snapshot).hexdigest()
    encode = lambda obj: json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()
    digest = lambda domain, data: sha256(b'CapitalGuard/archive/channel-inclusion/v2\0' + domain + b'\0' + data).digest()
    layer = [digest(b'leaf', encode(scope)) for scope in json.loads(snapshot)['manifest']['scopes']]
    while len(layer) > 1:
        tail = layer[-1:] if len(layer) % 2 else []
        layer = [digest(b'node', left + right) for left, right in zip(layer[::2], layer[1::2])] + tail
    reference = digest(b'root', encode({'day_utc': day, 'scope_count': count, 'snapshot_sha256': sha}) + layer[0]).hex()
    for i, (root, proof) in enumerate(roots_and_proofs):
        assert root == reference
        assert verify_proof(proof, expected_root=reference, expected_day=day,
                            analyst_code='AN-SAMPLE', channel_code=f'CH-{i}')['records'] == 0


@pytest.mark.parametrize('field,value', [
    ('contract', 'v1'), ('scope_count', 4), ('scope_index', 1), ('scope_index', True),
    ('snapshot_sha256', '1'*64), ('scope', {}), ('siblings', []), ('siblings', ['1'*64]),
    ('siblings', ['1'*64]*3), ('day_utc', '2026-12-16'), ('extra', 'no'),
])
def test_changed_fields_do_not_verify(field, value):
    from scripts.daily_channel_inclusion_v2 import verify_proof
    _, day, members = _fixture_proof(3)
    root, proof = members[0]
    proof[field] = value
    with pytest.raises(ValueError):
        verify_proof(proof, expected_root=root, expected_day=day, analyst_code='AN-SAMPLE', channel_code='CH-0')


def test_wrong_assigned_pair_day_reference_and_fabricated_report_are_not_membership():
    from scripts.daily_channel_inclusion_v2 import build_proof, verify_proof
    snapshot, day, [(root, proof), _] = _fixture_proof(2)
    allowed = {'expected_root': root, 'expected_day': day, 'analyst_code': 'AN-SAMPLE', 'channel_code': 'CH-0'}
    for replace in ({'expected_day': '2026-12-16'}, {'analyst_code': 'OTHER'}, {'channel_code': 'CH-1'},
                    {'expected_root': '0'*64}):
        with pytest.raises(ValueError):
            verify_proof(proof, **{**allowed, **replace})
    changed = deepcopy(proof)
    changed['scope']['sha256'] = '0'*64
    with pytest.raises(ValueError):
        verify_proof(changed, **allowed)
    with pytest.raises(ValueError, match='not in this snapshot'):
        build_proof(snapshot, analyst_code='AN-SAMPLE', channel_code='CH-MISSING')
    altered = json.loads(snapshot)
    altered['reports'].pop()
    for invalid in (snapshot + b'\n', b'{"contract":null,' + snapshot[1:], v1.canonical(altered)):
        with pytest.raises(ValueError):
            build_proof(invalid, analyst_code='AN-SAMPLE', channel_code='CH-0')
