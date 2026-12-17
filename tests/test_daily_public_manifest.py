from copy import deepcopy
import hashlib
import json

import pytest

from scripts.daily_public_manifest import build_manifest, canonical, load

ARGS = {'day':'2026-12-17', 'captured_at':'2026-12-18T03:00:00+00:00',
        'approved_scopes':[['AN-SAMPLE','CH-A'], ['AN-SAMPLE','CH-B']]}


def _fixture(channel, rows, losses):
    return {'contract':'public_evidence_file_v1', 'method':'summary_c_v1',
        'analyst':{'code':'AN-SAMPLE','public_name':'عينة اختبارات'},
        'scope':{'kind':'channel', 'analyst_code':'AN-SAMPLE','channel_code':channel,
            'approved_channel_codes':[channel], 'population':'EXACT_SENT_CREATE_IN_APPROVED_CHANNELS',
            'window_basis':'RECORD_CREATED_AT_UTC', 'created_from_inclusive':'2026-12-17T00:00:00+00:00',
            'created_before_exclusive':'2026-12-18T00:00:00+00:00'},
        'performance':{'received':len(rows),'denominator':len(rows),'exclusions':{},'losses':losses,
                       'wins':len(rows)-losses,'ties':0}, 'records':rows}


def _reports():
    return [_fixture('CH-A', [{'created_at':'2026-12-17T00:00:00+00:00', 'result_pct':'-1.02'},
        {'created_at':'2026-12-17T23:59:59.999999+00:00', 'result_pct':'0.44'}], 1), _fixture('CH-B', [], 0)]


def test_manifest_is_deterministic_and_covers_empty_required_scope_and_loser():
    reports = _reports()
    first = canonical(build_manifest(**ARGS, reports=reports))
    permuted = deepcopy(reports)[::-1]; permuted[1]['records'].reverse()
    assert first == canonical(build_manifest(**{**ARGS, 'approved_scopes':ARGS['approved_scopes'][::-1]}, reports=permuted))
    manifest = json.loads(first)
    assert [scope['records'] for scope in manifest['scopes']] == [2,0]
    assert manifest['anchor_status'] == 'NOT_ANCHORED' and manifest['signature_status'] == 'NOT_SIGNED'
    reports[0]['records'][0]['result_pct'] = '-1.03'
    changed = canonical(build_manifest(**ARGS, reports=reports))
    assert hashlib.sha256(first).digest() != hashlib.sha256(changed).digest()


@pytest.mark.parametrize('condition', ['missing','duplicate','wrong_day','bad_total','early','not_approved','rows_missing'])
def test_manifest_cannot_present_partial_inconsistent_or_wrong_day(condition):
    args = dict(ARGS); reports = _reports()
    if condition == 'missing': reports.pop()
    if condition == 'duplicate': reports.append(reports[1])
    if condition == 'wrong_day': reports[0]['records'][1]['created_at'] = '2026-12-18T00:00:00+00:00'
    if condition == 'bad_total': reports[0]['performance']['losses'] = 0
    if condition == 'early': args['captured_at'] = '2026-12-17T23:59:59+00:00'
    if condition == 'not_approved': args['approved_scopes'] = [['AN-SAMPLE','CH-OTHER']]
    if condition == 'rows_missing': reports[0]['records'].pop()
    with pytest.raises(ValueError):
        build_manifest(**args, reports=reports)


def test_invalid_json_rejects_duplicates_floating_point_and_large_int(tmp_path):
    p = tmp_path/'fixture.json'
    for contents in ('{"a":1,"a":2}', '{"v":1.2}', '{"v":NaN}'):
        p.write_text(contents)
        with pytest.raises(ValueError): load(p)
    with pytest.raises(ValueError): canonical({'a': 2**53})
