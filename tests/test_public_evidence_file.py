from contextlib import nullcontext
from datetime import datetime, timezone

import httpx
import pytest
from fastapi import FastAPI

from capitalguard.infrastructure.db.models import Recommendation
from capitalguard.infrastructure.db.models.channel_catalog import ChannelCatalog
from capitalguard.interfaces.api.routers import public_evidence as api
from tests.test_stage_e2_analyst_dossier import _publish, _rec, _user


@pytest.mark.asyncio
async def test_account_free_complete_public_channel_and_analyst_files(db_session, monkeypatch):
    db = db_session
    analyst = _user(db, 890110)
    private = _user(db, 890111, public=False)
    analyst.username = 'NEVER-EXPOSE-USERNAME'
    analyst.analyst_profile.public_name = 'Approved display'
    analyst.analyst_profile.bio = 'NEVER-EXPOSE-BIO'
    db.add_all([ChannelCatalog(channel_code='OPEN-A', telegram_channel_id=-667001, title='DO-NOT-SHOW-TITLE'),
                ChannelCatalog(channel_code='OPEN-B', telegram_channel_id=-667002),
                ChannelCatalog(channel_code='NOT-APPROVED', telegram_channel_id=-667003)])
    winner = _rec(db, analyst, 'WIN')
    loser = _rec(db, analyst, 'LOSS', exit_price='90')
    active = _rec(db, analyst, 'ACTIVE', closed=False)
    missing = _rec(db, analyst, 'MISSING', exit_price=None)
    winner.events[0].event_data = {'private':'PRIVATE-AUDIT', 'venue_crossing': {
        'status':'OBSERVED', 'market':'Futures', 'symbol':'ASSET-WIN', 'venue':'BINANCE',
        'observed_at_utc': datetime(2026,12,1,tzinfo=timezone.utc).isoformat(),
        'agg_trade_id':'1234389', 'source':'LIVE_AGGTRADE'}}
    for post_id, rec in enumerate((winner, loser, active, missing), 20):
        _publish(db, rec, -667001, post_id)
    _publish(db, loser, -667002, 90)  # count once in all approved channels
    _publish(db, _rec(db, analyst, 'ONLY-B'), -667002, 91)
    _publish(db, _rec(db, analyst, 'OTHER-PRIVATE'), -667003, 44)
    _publish(db, _rec(db, analyst, 'NO-MATCH'), -667001, 45, same=False)
    _publish(db, _rec(db, analyst, 'FAILED'), -667001, 47, status='FAILED')
    _publish(db, _rec(db, analyst, 'SHADOW', shadow=True), -667001, 49)
    _publish(db, _rec(db, analyst, 'PAPER', paper=True), -667001, 52)
    _publish(db, _rec(db, private, 'PRIVATE-PROFILE'), -667001, 53)
    base = '/api/public/evidence/analysts/'
    monkeypatch.setattr(api, 'independent_read_session', lambda: nullcontext(db))

    async def inline(request, fn):
        return fn()

    monkeypatch.setattr(api, 'run_historical_outcome_db_read', inline)
    app = FastAPI(); app.include_router(api.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture') as client:
        monkeypatch.setattr(api.settings, 'PUBLIC_EVIDENCE_FILE_APPROVALS', {})
        denied = await client.get(base + analyst.analyst_code)
        assert denied.status_code == 404 and denied.headers['cache-control'] == 'no-store'
        monkeypatch.setattr(api.settings, 'PUBLIC_EVIDENCE_FILE_APPROVALS',
                            {analyst.analyst_code:['OPEN-A','OPEN-B'], private.analyst_code:['OPEN-A']})
        a = await client.get(base + analyst.analyst_code + '/channels/OPEN-A')
        assert a.status_code == 200, a.text
        data = a.json()
        assert data['analyst']['public_name'] == 'Approved display'
        assert [r['ref'] for r in data['records']] == ['REC-WIN','REC-LOSS','REC-ACTIVE','REC-MISSING']
        perf = data['performance']
        assert (perf['received'], perf['denominator'], perf['wins'], perf['losses'], perf['ties']) == (4, 2, 1, 1, 0)
        assert perf['received'] == perf['denominator'] + sum(perf['exclusions'].values())
        assert perf['sample_status'] == 'INSUFFICIENT_SAMPLE_NO_VERDICT' and perf['win_rate_pct'] is None
        assert data['records'][0]['lifecycle_price_sources'] == [{'venue':'BINANCE','market':'Futures','kind':'LIVE_AGGTRADE'}]
        assert data['records'][1]['price_source_status'] == 'NO_STORED_POINT_SOURCE'
        assert a.headers['cache-control'] == 'no-store'
        for forbidden in ('PRIVATE-SOURCE-TEXT','PRIVATE-AUDIT','890110','-667001','DO-NOT-SHOW-TITLE',
                          '1234389','NEVER-EXPOSE-USERNAME','NEVER-EXPOSE-BIO'):
            assert forbidden not in a.text
        all_channels = (await client.get(base + analyst.analyst_code)).json()
        assert all_channels['performance']['received'] == 5
        assert set(all_channels['scope']['approved_channel_codes']) == {'OPEN-A','OPEN-B'}
        for path in (base + private.analyst_code, base + analyst.analyst_code + '/channels/NOT-APPROVED'):
            assert (await client.get(path)).json() == denied.json()

        for n in range(27):
            _publish(db, _rec(db, analyst, f'FIXTURE-{n}'), -667001, n+100)
        channel_path = base + analyst.analyst_code + '/channels/OPEN-A'
        analyst_path = base + analyst.analyst_code
        small = (await client.get(channel_path)).json()['performance']
        assert (small['denominator'], small['losses'], small['win_rate_pct']) == (29, 1, None)
        assert small['public_minimum'] == 30 and small['sample_status'] == 'INSUFFICIENT_SAMPLE_NO_VERDICT'
        monkeypatch.setattr(api.settings, 'PUBLIC_EVIDENCE_FILE_APPROVALS', {analyst.analyst_code:['OPEN-A']})
        assert (await client.get(analyst_path)).json()['performance'] == small
        monkeypatch.setattr(api.settings, 'PUBLIC_EVIDENCE_FILE_APPROVALS', {analyst.analyst_code:['OPEN-A','OPEN-B']})
        _publish(db, db.query(Recommendation).filter_by(public_ref='REC-ONLY-B').one(), -667001, 200)
        for path in (channel_path, analyst_path):
            sufficient = (await client.get(path)).json()['performance']
            assert sufficient['denominator'] >= 30 and sufficient['losses'] == 1
            assert sufficient['sample_status'] == 'RATIO_AVAILABLE'
            assert sufficient['public_minimum'] == 30 and sufficient['win_rate_pct'] == '96.67'
        analyst.analyst_profile.is_public = False
        db.flush()
        assert (await client.get(base + analyst.analyst_code)).json() == denied.json()


@pytest.mark.asyncio
async def test_oversize_scope_rejects_whole_file_without_partial_data(db_session, monkeypatch):
    from capitalguard.application.services import public_evidence_file as service

    db = db_session
    author = _user(db, 890112)
    db.add(ChannelCatalog(channel_code='APPROVED', telegram_channel_id=-667011))
    for n in range(2):
        _publish(db, _rec(db, author, f'OVER-{n}'), -667011, 108 + n)
    monkeypatch.setattr(service, 'MAX_COMPLETE_ROWS', 1)
    monkeypatch.setattr(api.settings, 'PUBLIC_EVIDENCE_FILE_APPROVALS', {author.analyst_code:['APPROVED']})
    monkeypatch.setattr(api, 'independent_read_session', lambda: nullcontext(db))

    async def inline(request, fn):
        return fn()

    monkeypatch.setattr(api, 'run_historical_outcome_db_read', inline)
    app = FastAPI(); app.include_router(api.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture') as client:
        response = await client.get(f'/api/public/evidence/analysts/{author.analyst_code}')
        assert response.status_code == 503
        assert response.json() == {'detail':'COMPLETE_SCOPE_UNAVAILABLE'}
        assert response.headers['cache-control'] == 'no-store'
