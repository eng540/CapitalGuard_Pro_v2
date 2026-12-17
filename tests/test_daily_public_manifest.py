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
            'window_basis':'RECORD_CREATED_AT_UTC', 'outside_population':['UNAPPROVED_OR_UNVERIFIED_PUBLICATION','SHADOW','PLAN_PROJECTION','NATIVE_PAPER'],
            'created_from_inclusive':'2026-12-17T00:00:00+00:00',
            'created_before_exclusive':'2026-12-18T00:00:00+00:00'},
        'performance':{'received':len(rows),'denominator':len(rows),'exclusions':{},'losses':losses,
                       'wins':len(rows)-losses,'ties':0, 'denominator_basis':'MEASURABLE_CLOSED_RECORDS',
                       'basis_mix':{'LEGACY_LAST_EXIT':len(rows)} if rows else {}, 'public_minimum':30,
                       'sample_status':'INSUFFICIENT_SAMPLE_NO_VERDICT','win_rate_pct':None},
        'limits':['MODEL_PRICE_OUTCOMES_NOT_EXECUTED_FILLS_OR_CAPITAL_RETURN','POINT_SOURCES_APPLY_ONLY_TO_RECORDED_LIFECYCLE_PRINTS'],
        'records': [{'ref':'REC-FIXTURE','asset':'BTCUSDT','side':'LONG','market':'Spot','state':'CLOSED',
                     'lifecycle_bucket':'closed_manual','closed_at':None,'result_basis':'LEGACY_LAST_EXIT',
                     'result_unavailable_reason':None,'price_source_status':'POINT_SOURCE_RECORDED',
                     'lifecycle_price_sources':[{'venue':'BINANCE','market':'Spot','kind':'LIVE_AGGTRADE'}],**row} for row in rows]}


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


@pytest.mark.parametrize('path', [(), ('scope',), ('analyst',), ('performance',), ('records',0),
                                 ('records',0,'lifecycle_price_sources',0)])
def test_input_rejects_unprojected_keys_at_every_object_boundary(path):
    reports = _reports()
    obj = reports[0]
    for part in path:
        obj = obj[part]
    obj['private_extra'] = 'must not enter the digest'
    with pytest.raises(ValueError):
        build_manifest(**ARGS, reports=reports)


@pytest.mark.parametrize('path,value', [((), 'not an object'), (('scope',), []), (('analyst',), None),
    (('performance','exclusions'), []), (('performance','basis_mix'), {'LEGACY_LAST_EXIT':True}),
    (('performance','public_minimum'), True), (('records',), {}), (('records',0), False),
    (('records',0,'asset'), ['BTCUSDT']), (('records',0,'lifecycle_price_sources',0), 'not an object')])
def test_malformed_input_types_fail_with_value_error(path, value):
    reports = _reports()
    if not path:
        reports[0] = value
    else:
        obj = reports[0]
        for part in path[:-1]:
            obj = obj[part]
        obj[path[-1]] = value
    with pytest.raises(ValueError):
        build_manifest(**ARGS, reports=reports)


@pytest.mark.asyncio
async def test_real_public_route_complete_day_feeds_offline_manifest(db_session, monkeypatch):
    from contextlib import nullcontext
    from datetime import datetime, timedelta, timezone

    import httpx
    from fastapi import FastAPI

    from capitalguard.infrastructure.db.models.channel_catalog import ChannelCatalog
    from capitalguard.interfaces.api.routers import public_evidence as api
    from tests.test_stage_e2_analyst_dossier import _publish, _rec, _user

    db = db_session
    author = _user(db, 890233)
    day = datetime(2026, 12, 1, tzinfo=timezone.utc)
    code, empty = 'DAY-LAB-A', 'DAY-LAB-B'
    db.add_all([ChannelCatalog(channel_code=code, telegram_channel_id=-667222),
                ChannelCatalog(channel_code=empty, telegram_channel_id=-667223)])
    samples = [('START',day,'90'),('LAST',day+timedelta(days=1,microseconds=-1),'110'),
               ('BEFORE',day-timedelta(microseconds=1),'120'),('AFTER',day+timedelta(days=1),'120')]
    for n,(name,ts,exit_price) in enumerate(samples, start=300):
        _publish(db, _rec(db, author, name, at=ts, exit_price=exit_price), -667222, n)
    _rec(db, author, 'PRIVATE-IN-WINDOW', at=day)
    monkeypatch.setattr(api.settings, 'PUBLIC_EVIDENCE_FILE_APPROVALS', {author.analyst_code:[code, empty]})
    monkeypatch.setattr(api, 'independent_read_session', lambda: nullcontext(db))

    async def inline(request, fn):
        return fn()

    monkeypatch.setattr(api, 'run_historical_outcome_db_read', inline)
    app = FastAPI(); app.include_router(api.router)
    base = f'/api/public/evidence/analysts/{author.analyst_code}'
    channel = f'{base}/channels/{code}'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture') as client:
        response = await client.get(channel, params={'day':'2026-12-01'})
        assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        report = response.json()
        assert [r['ref'] for r in report['records']] == ['REC-START','REC-LAST']
        assert report['performance']['losses'] == 1 and report['performance']['denominator'] == 2
        assert report['scope']['created_from_inclusive'] == '2026-12-01T00:00:00+00:00'
        assert report['scope']['created_before_exclusive'] == '2026-12-02T00:00:00+00:00'
        empty_report = (await client.get(f'{base}/channels/{empty}?day=2026-12-01')).json()
        args = {'day':'2026-12-01','captured_at':'2026-12-02T03:00:00Z',
                'approved_scopes':[[author.analyst_code,code],[author.analyst_code,empty]]}
        result = build_manifest(**args,reports=[report,empty_report])
        assert [(s['records'],s['denominator']) for s in result['scopes']] == [(2,2),(0,0)]
        assert (await client.get(base, params={'day':'2026-12-01'})).json()['performance']['received'] == 2
        with pytest.raises(ValueError):
            build_manifest(**{**args,'day':'2026-11-30'},reports=[report,empty_report])
        for bad in (channel+'?day=', channel+'?day=20261201', channel+'?day=2026-02-30',
                    channel+'?day=2099-01-01',channel+'?day=2026-12-01&day=2026-12-02',
                    f'{base}/channels/NOT-APPROVED?day=2026-12-01'):
            rejected = await client.get(bad)
            assert rejected.status_code == 404 and rejected.json() == {'detail':'NOT_FOUND'}
            assert rejected.headers['cache-control'] == 'no-store'
        from capitalguard.application.services import public_evidence_file as svc
        monkeypatch.setattr(svc, 'MAX_COMPLETE_ROWS', 1)
        too_many = await client.get(channel+'?day=2026-12-01')
        assert too_many.status_code == 503 and too_many.json() == {'detail':'COMPLETE_SCOPE_UNAVAILABLE'}


def test_read_only_manifest_reproduction_binds_independent_digest_and_complete_source_set():
    from scripts.daily_public_manifest import verify_manifest
    approved = ARGS['approved_scopes']
    reports = _reports()
    manifest = canonical(build_manifest(**ARGS, reports=reports))
    digest = hashlib.sha256(manifest).hexdigest()
    opts = {**ARGS, 'reports':reports, 'expected_sha256':digest}
    assert verify_manifest(manifest, **opts) == digest
    assert verify_manifest(manifest, **{**opts, 'reports':reports[::-1]}) == digest
    tampered = canonical({**json.loads(manifest), 'signature_status':'SIGNED', 'anchor_status':'ANCHORED'})
    for payload, overrides in (
        (manifest+b'\n', {}), (manifest, {'expected_sha256':'0'*64}),
        (manifest, {'approved_scopes':approved[:1]}), (manifest, {'reports':reports[:1]}),
        (manifest, {'day':'2026-12-16'}), (manifest, {'reports':[*reports, reports[0]]}),
        (tampered, {'expected_sha256':hashlib.sha256(tampered).hexdigest()}),
    ):
        with pytest.raises(ValueError):
            verify_manifest(payload, **{**opts, **overrides})
    changed = deepcopy(reports)
    changed[0]['records'][0]['result_pct'] = '-8.01'
    with pytest.raises(ValueError):
        verify_manifest(manifest, **{**opts, 'reports':changed})


def test_verify_cli_is_read_only_and_does_not_claim_a_signature(monkeypatch, tmp_path, capsys):
    import sys
    from scripts.daily_public_manifest import main
    reports = _reports()
    expected = canonical(build_manifest(**ARGS, reports=reports))
    digest = hashlib.sha256(expected).hexdigest()
    paths = {name:tmp_path/name for name in ('manifest.json','approved.json','a.json','b.json')}
    for name, data in zip(paths, (expected, canonical(ARGS['approved_scopes']), *map(canonical, reports))):
        paths[name].write_bytes(data)
    before = {path.name:path.read_bytes() for path in tmp_path.iterdir()}
    argv = ['daily_public_manifest.py','--day',ARGS['day'],'--captured-at',ARGS['captured_at'],
            '--approved-scopes',str(paths['approved.json']),'--evidence',str(paths['a.json']),str(paths['b.json']),
            '--verify-manifest',str(paths['manifest.json']),'--expected-sha256']
    monkeypatch.setattr(sys, 'argv', [*argv, digest])
    main()
    assert capsys.readouterr().out.strip() == f'VERIFIED_UNSIGNED_UNANCHORED {digest}'
    monkeypatch.setattr(sys, 'argv', [*argv, '0'*64])
    with pytest.raises(SystemExit) as result:
        main()
    assert result.value.code == 2
    assert capsys.readouterr().out == ''
    assert {path.name:path.read_bytes() for path in tmp_path.iterdir()} == before
