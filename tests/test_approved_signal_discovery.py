import pytest
from contextlib import nullcontext
from datetime import datetime, timezone
from inspect import unwrap
from types import SimpleNamespace

from capitalguard.infrastructure.db.models import PublicationDelivery
from capitalguard.infrastructure.db.models.channel_catalog import ChannelCatalog
from capitalguard.interfaces.api.routers import webapp
from tests.test_stage_e2_analyst_dossier import START, _client, _params, _publish, _rec, _user, world


def test_opt_in_discovery_obeys_approved_publication_scope_and_reports_coverage(db_session, monkeypatch):
    db = db_session
    approved = _user(db, 880201)
    private = _user(db, 880202, public=False)
    missing_profile = _user(db, 880203, public=None)
    approved.first_name, approved.username = 'PRIVATE-FIRST', 'PRIVATE-USERNAME'
    db.add_all([ChannelCatalog(channel_code='YES', telegram_channel_id=-17001),
                ChannelCatalog(channel_code='NO', telegram_channel_id=-17002)])
    now = datetime.now(timezone.utc)
    for i, (owner, suffix, channel, is_sent, dated, exit_price) in enumerate([
        (approved, 'ZERO', -17001, True, True, '100'),
        (approved, 'MEASURED', -17001, True, True, '110'),
        (approved, 'NO-PNL', -17001, True, True, None),
        (approved, 'OTHER-CHANNEL', -17002, True, True, '110'),
        (approved, 'UNDATED', -17001, True, False, '110'),
        (approved, 'PENDING', -17001, False, True, '110'),
        (private, 'PRIVATE', -17001, True, True, '110'),
        (missing_profile, 'NO-PROFILE', -17001, True, True, '110'),
    ], 11):
        rec = _rec(db, owner, suffix, at=now, exit_price=exit_price)
        _publish(db, rec, channel, i, status='SENT' if is_sent else 'PENDING')
        if dated:
            db.query(PublicationDelivery).filter_by(recommendation_id=rec.id).one().sent_at = now
    db.flush()
    monkeypatch.setattr(webapp, 'session_scope', lambda: nullcontext(db))
    monkeypatch.setattr(webapp, 'require_core_service_key', lambda _: None)
    read = unwrap(webapp.get_public_signal_discovery)
    request = SimpleNamespace(headers={})
    monkeypatch.setattr(webapp.settings, 'PUBLIC_EVIDENCE_FILE_APPROVALS', {})
    assert read(request, approved_scope_only=True)['coverage']['scope'] == 'UNAVAILABLE'
    monkeypatch.setattr(webapp.settings, 'PUBLIC_EVIDENCE_FILE_APPROVALS', {private.analyst_code:['YES']})
    assert read(request, approved_scope_only=True)['coverage']['scope'] == 'UNAVAILABLE'
    monkeypatch.setattr(webapp.settings, 'PUBLIC_EVIDENCE_FILE_APPROVALS', {
        approved.analyst_code:['YES'], private.analyst_code:['YES'], missing_profile.analyst_code:['YES'],
    })
    result = read(request, approved_scope_only=True)
    assert result['coverage'] == {'scope':'APPROVED_PUBLISHED_ONLY','examined_count':3,'limit':200}
    assert {row['public_ref']:row['pnl_pct'] for row in result['items']} == {'REC-ZERO':0., 'REC-MEASURED':10., 'REC-NO-PNL':None}
    assert all(row['analyst_name'] is None for row in result['items'])
    assert all(row['proof_market'] == 'Futures' for row in result['items'])
    assert all('proof_market' not in row for row in read(request)['items'])
    assert 'PRIVATE-FIRST' not in str(result) and 'PRIVATE-USERNAME' not in str(result)
    strained = read(request, approved_scope_only=True, min_pnl_pct=1)
    assert strained['coverage']['examined_count'] == 3
    assert [row['public_ref'] for row in strained['items']] == ['REC-MEASURED']
    assert read(request, approved_scope_only=True, asset='not-present')['coverage']['examined_count'] == 0
    assert 'coverage' not in read(request)


@pytest.mark.asyncio
async def test_approved_discovery_coordinates_feed_exact_proof_and_recheck_the_same_viewer(world, monkeypatch):
    db, author, visitor = world.db, world.owner, world.visitor
    db.add(ChannelCatalog(channel_code='YES', telegram_channel_id=-1001))
    now = START
    rows = [_rec(db, author, 'SPOT-POINTER', at=now, market='Spot'),
            _rec(db, author, 'FUTURES-POINTER', at=now),
            _rec(db, author, 'UNSUPPORTED-MARKET', at=now, market='coin-m'),
            _rec(db, author, 'NO-STABLE-REF', at=now)]
    rows[-1].public_ref = None
    for offset, rec in enumerate(rows, 501):
        _publish(db, rec, -1001, offset)
        db.query(PublicationDelivery).filter_by(recommendation_id=rec.id).one().sent_at = now
    db.flush()
    monkeypatch.setattr(webapp, 'session_scope', lambda: nullcontext(db))
    monkeypatch.setattr(webapp.settings, 'PUBLIC_EVIDENCE_FILE_APPROVALS', {author.analyst_code:['YES']})
    async with _client(world) as client:
        found = await client.get('/api/webapp/read-models/signals', params={'approved_scope_only':True, 'window_days':3650})
        assert found.status_code == 200, found.text
        public = found.json()
        assert public['coverage']['examined_count'] == len(public['items']) == 4
        assert {item['public_ref']: item.get('proof_market') for item in public['items']} == {
            'REC-SPOT-POINTER':'Spot', 'REC-FUTURES-POINTER':'Futures', 'REC-UNSUPPORTED-MARKET':None, None:None,
        }
        assert world.member.await_count == 0
        assert 'PRIVATE-SOURCE-TEXT' not in found.text and 'PRIVATE-AUDIT' not in found.text
        spot = next(item for item in public['items'] if item.get('proof_market') == 'Spot')
        path = f"/api/webapp/read-models/analysts/{spot['analyst_code']}/proof/{spot['public_ref']}"
        allowed = await client.get(path, params=_params(visitor, market=spot['proof_market']))
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()['report']['recommendations'][0]['ref'] == spot['public_ref']
        assert world.member.await_count == 1
        world.member.side_effect = None
        world.member.return_value = SimpleNamespace(user=SimpleNamespace(id=visitor.telegram_user_id), status='left')
        denied = await client.get(path, params=_params(visitor, market=spot['proof_market']))
        wrong_market = await client.get(path, params=_params(visitor, market='Futures'))
        assert world.member.await_count == 2
        assert denied.status_code == wrong_market.status_code == 404
        assert denied.json() == wrong_market.json() == {'detail':'NOT_FOUND'}
