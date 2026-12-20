from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from capitalguard.application.services.authorized_analyst_dossier import DossierScope
from capitalguard.domain.entities import RecommendationStatus, UserType
from capitalguard.infrastructure.db.models import AnalystProfile, PublicationDelivery, PublishedMessage, Recommendation
from capitalguard.infrastructure.db.models.recommendation import RecommendationEvent
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.api.routers import webapp


START = datetime(2026, 12, 1, tzinfo=timezone.utc)
END = START + timedelta(days=30)


def _user(session, tg, role=UserType.ANALYST, public=True):
    user = UserRepository(session).find_or_create(telegram_id=tg, user_type=role, is_active=True, first_name=f'Fixture {tg}')
    if role == UserType.ANALYST and public is not None:
        session.add(AnalystProfile(user_id=user.id, is_public=public, bio='Fixture profile'))
    session.flush()
    return user


def _rec(session, user, suffix, *, at=START, market='Futures', closed=True, exit_price='110', shadow=False, paper=False):
    rec = Recommendation(analyst_id=user.id, public_ref=f'REC-{suffix}', status=RecommendationStatus.CLOSED if closed else RecommendationStatus.ACTIVE,
                         entry=Decimal('100'), stop_loss=Decimal('90'), targets=[], asset=f'ASSET-{suffix}', side='LONG',
                         created_at=at, activated_at=at, closed_at=at if closed else None, market=market,
                         exit_price=Decimal(exit_price) if exit_price else None, is_shadow=shadow,
                         open_size_percent=Decimal('35') if not closed else Decimal('0'),
                         notes='PRIVATE-SOURCE-TEXT', native_acceptance_revision='spot-paper-v1:' + 'b' * 32 if paper else None)
    rec.events.append(RecommendationEvent(event_type='ACTIVATED', event_timestamp=at, event_data={'private':'PRIVATE-AUDIT'}))
    if closed:
        rec.events.append(RecommendationEvent(event_type='FINAL_CLOSE', event_timestamp=at, event_data={}))
    session.add(rec); session.flush()
    return rec


def _publish(session, rec, channel, message, *, status='SENT', same=True, operation='CREATE'):
    session.add(PublicationDelivery(recommendation_id=rec.id, telegram_channel_id=channel, telegram_message_id=message,
                                    operation=operation, status=status, idempotency_key=f'dossier:{rec.id}:{channel}:{message}'))
    session.add(PublishedMessage(recommendation_id=rec.id, telegram_channel_id=channel, telegram_message_id=message + (not same)))
    session.flush()


@pytest.fixture
def world(db_session, monkeypatch):
    monkeypatch.setattr(webapp, 'independent_read_session', lambda: nullcontext(db_session))
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'isolated-dossier-fixture')
    monkeypatch.setattr(DossierScope, 'current', classmethod(lambda cls, market, days: cls(market, START, END, days)))
    app = FastAPI(); app.include_router(webapp.router)
    owner, second, private, visitor = (_user(db_session, 54001), _user(db_session, 54002),
                                        _user(db_session, 54003, public=False), _user(db_session, 54004, UserType.TRADER))
    member = AsyncMock()
    async def membership(chat_id, user_id):
        return SimpleNamespace(user=SimpleNamespace(id=user_id), status='member' if chat_id == -1001 else 'left')
    member.side_effect = membership
    app.state.ptb_app = SimpleNamespace(bot=SimpleNamespace(get_chat_member=member))
    return SimpleNamespace(db=db_session, app=app, owner=owner, second=second, private=private, visitor=visitor, member=member)


def _client(world):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=world.app), base_url='https://fixture.invalid',
                             headers={'Authorization':'Bearer isolated-dossier-fixture'})


def _dossier(user):
    return f'/api/webapp/read-models/analysts/{user.analyst_code}/dossier'


def _params(actor, **extra):
    return {'actor_telegram_id':actor.telegram_user_id, 'market':'Futures', 'days':30, **extra}


@pytest.mark.asyncio
async def test_dossier_binds_direct_subject_and_reveals_only_exact_set_of_authorized_published_records(world):
    db, author, visitor = world.db, world.owner, world.visitor
    public = _rec(db, author, 'EXACT-PUBLIC')
    _publish(db, public, -1001, 201)
    _publish(db, public, -1999, 202)  # cross-post cannot grant the wrong channel
    _rec(db, author, 'NOT-PUBLISHED')
    _publish(db, _rec(db, author, 'MISMATCH'), -1001, 203, same=False)
    _publish(db, _rec(db, author, 'QUEUED'), -1001, 204, status='PENDING')
    _publish(db, _rec(db, author, 'UPDATE-ONLY'), -1001, 205, operation='UPDATE')
    _publish(db, _rec(db, author, 'OTHER-CHANNEL'), -1999, 206)
    _publish(db, _rec(db, world.second, 'OTHER-AUTHOR'), -1001, 201)
    _publish(db, _rec(db, world.private, 'PRIVATE-PROFILE'), -1001, 210)
    _publish(db, _rec(db, author, 'SHADOW', shadow=True), -1001, 211)
    _publish(db, _rec(db, author, 'PAPER', paper=True), -1001, 212)
    _publish(db, _rec(db, author, 'OUTSIDE-MARKET', market='Spot'), -1001, 213)
    async with _client(world) as client:
        outside = await client.get(_dossier(author), params=_params(visitor))
        assert outside.status_code == 200, outside.text
        report = outside.json()['report']
        assert report['analyst']['code'] == author.analyst_code
        assert [row['ref'] for row in report['recommendations']] == ['REC-EXACT-PUBLIC']
        assert report['received'] == report['denominator'] == 1
        assert 'PRIVATE-SOURCE-TEXT' not in outside.text and 'PRIVATE-AUDIT' not in outside.text
        assert '-1001' not in outside.text and 'OTHER-AUTHOR' not in outside.text
        assert outside.headers['cache-control'] == 'private, no-store'
        assert (await client.get(_dossier(world.private), params=_params(visitor))).status_code == 404
        own = await client.get(_dossier(author), params=_params(author))
        assert own.status_code == 200 and own.json()['report']['scope']['audience'] == 'OWN_AUTHORIZED'
        assert 'REC-NOT-PUBLISHED' in {r['ref'] for r in own.json()['report']['recommendations']}


@pytest.mark.asyncio
async def test_proof_links_recheck_membership_on_every_request_and_fail_closed(world):
    db, author, visitor = world.db, world.owner, world.visitor
    rec = _rec(db, author, 'PROOF', closed=False)
    _publish(db, rec, -1001, 282)
    path = f'/api/webapp/read-models/analysts/{author.analyst_code}/proof/{rec.public_ref}'
    hits = 0
    async def membership(chat_id, user_id):
        nonlocal hits
        hits += 1
        return SimpleNamespace(user=SimpleNamespace(id=user_id), status='restricted', is_member=hits == 1)
    world.member.side_effect = membership
    async with _client(world) as client:
        yes = await client.get(path, params=_params(visitor))
        assert yes.status_code == 200, yes.text
        row = yes.json()['report']['recommendations'][0]
        assert Decimal(row['remaining_pct']) == Decimal('35') and row['result_pct'] is None
        assert not any(key in row for key in ('risk_r', 'timeline', 'metadata', 'evidence', 'event_data'))
        revoked = await client.get(path, params=_params(visitor))
        assert revoked.status_code == 404 and revoked.json() == {'detail':'NOT_FOUND'} and hits == 2
        unknown = await client.get(path.replace(rec.public_ref, 'REC-MISSING'), params=_params(visitor))
        assert unknown.status_code == 404 and unknown.json() == revoked.json()
        world.member.side_effect = TimeoutError()
        fail = await client.get(path, params=_params(visitor))
        assert fail.status_code == 503 and fail.json() == {'detail':'MEMBERSHIP_UNAVAILABLE'}
        calls_before_refusal = world.member.await_count
        assert (await client.get(path, params=_params(visitor), headers={'Authorization':'Bearer invalid'})).status_code == 403
        assert world.member.await_count == calls_before_refusal


@pytest.mark.asyncio
async def test_comparison_uses_one_time_market_method_and_permission_population_for_both(world):
    db, one, two = world.db, world.owner, world.second
    _publish(db, _rec(db, one, 'CLOSED-FIRST', at=START), -1001, 331)
    _publish(db, _rec(db, one, 'BEFORE', at=START-timedelta(seconds=1)), -1001, 332)
    _publish(db, _rec(db, one, 'AFTER', at=END+timedelta(seconds=1)), -1001, 333)
    _publish(db, _rec(db, one, 'SPOT', market='Spot'), -1001, 334)
    _rec(db, one, 'OWN-PRIVATE-CANNOT-ENTER-COMPARISON')
    _publish(db, _rec(db, two, 'CLOSED-LAST', at=END, exit_price='100'), -1001, 335)
    _publish(db, _rec(db, two, 'ACTIVE', closed=False), -1001, 336)
    _publish(db, _rec(db, two, 'ABSENT-RESULT', exit_price=None), -1001, 337)
    params = _params(one, codes=f'{one.analyst_code},{two.analyst_code}')
    async with _client(world) as client:
        result = await client.get('/api/webapp/read-models/analyst-comparison', params=params)
        assert result.status_code == 200, result.text
        a, b = result.json()['reports']
        assert a['scope'] == b['scope'] and a['scope']['audience'] == 'AUTHORIZED_PUBLISHED'
        assert a['scope']['method'] == 'summary_c_v1' and a['scope']['market'] == 'Futures'
        assert a['scope']['created_from_utc'] == START.isoformat() and a['scope']['created_through_utc'] == END.isoformat()
        assert a['received'] == a['denominator'] == 1 and a['wins'] == 1
        assert b['received'] == 3 and b['denominator'] == 1 and b['breakeven'] == 1
        assert b['denominator_exclusions'] == {'active':1, 'NO_RESULT':1}
        assert all('recommendations' not in report for report in (a, b))
        assert world.member.await_count == 1  # same actual channel, one membership read per request


@pytest.mark.asyncio
async def test_proof_rechecks_exact_publication_after_async_membership(world):
    from sqlalchemy import delete

    db, author, visitor = world.db, world.owner, world.visitor
    rec = _rec(db, author, 'RETRACTED-DURING-READ')
    _publish(db, rec, -1001, 380)
    path = f'/api/webapp/read-models/analysts/{author.analyst_code}/proof/{rec.public_ref}'
    async def revoke_post(chat_id, user_id):
        db.execute(delete(PublishedMessage).where(PublishedMessage.recommendation_id == rec.id))
        return SimpleNamespace(user=SimpleNamespace(id=user_id), status='member')
    world.member.side_effect = revoke_post
    async with _client(world) as client:
        wrong = await client.get(path.replace(author.analyst_code, world.second.analyst_code), params=_params(visitor))
        assert wrong.status_code == 404 and world.member.await_count == 0
        response = await client.get(path, params=_params(visitor))
        assert response.status_code == 404 and response.json() == wrong.json()
        assert world.member.await_count == 1


@pytest.mark.asyncio
async def test_dossier_owner_needs_publication_and_current_membership_for_proof(world):
    db, author = world.db, world.owner
    row = _rec(db, author, 'OWNER-PROOF', closed=False)
    path = f'/api/webapp/read-models/analysts/{author.analyst_code}/proof/{row.public_ref}'
    async with _client(world) as client:
        owned = await client.get(_dossier(author), params=_params(author))
        assert [r['ref'] for r in owned.json()['report']['recommendations']] == [row.public_ref]
        assert owned.json()['report']['recommendations'][0]['proof_link'] is False
        assert (await client.get(path, params=_params(author))).status_code == 404
        assert world.member.await_count == 0
        _publish(db, row, -1999, 260)
        assert (await client.get(path, params=_params(author))).status_code == 404
        assert world.member.await_count == 1
        world.member.return_value = SimpleNamespace(user=SimpleNamespace(id=author.telegram_user_id), status='member')
        world.member.side_effect = None
        authorized = await client.get(path, params=_params(author))
        assert authorized.status_code == 200 and world.member.await_count == 2
        assert authorized.json()['report']['scope']['audience'] == 'AUTHORIZED_PUBLISHED'


@pytest.mark.asyncio
@pytest.mark.parametrize('status, wrong_identity', [(None, False), ('restricted', False), ('member', True)])
async def test_comparison_withholds_every_result_if_any_membership_is_indeterminate(world, status, wrong_identity):
    db, one, two, actor = world.db, world.owner, world.second, world.visitor
    _publish(db, _rec(db, one, 'MATCHED'), -1001, 422)
    _publish(db, _rec(db, two, 'INDETERMINATE'), -1002, 423)
    async def membership(chat_id, user_id):
        if chat_id == -1001:
            return SimpleNamespace(user=SimpleNamespace(id=user_id), status='member')
        return SimpleNamespace(user=SimpleNamespace(id=user_id + int(wrong_identity)), status=status)
    world.member.side_effect = membership
    async with _client(world) as client:
        denied = await client.get('/api/webapp/read-models/analyst-comparison', params=_params(actor, codes=f'{one.analyst_code},{two.analyst_code}'))
        assert denied.status_code == 503 and denied.json() == {'detail':'MEMBERSHIP_UNAVAILABLE'}
        assert 'MATCHED' not in denied.text and 'reports' not in denied.json()
        assert world.member.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('number', [2, 3])
async def test_comparison_explains_only_the_same_published_measured_frame_even_for_own_profile(world, number):
    db, owner, second, viewer = world.db, world.owner, world.second, world.owner
    _publish(db, _rec(db, owner, 'OWN-MEASURED'), -1001, 501)
    _publish(db, _rec(db, owner, 'OWN-ACTIVE', closed=False), -1001, 502)
    _rec(db, owner, 'OWN-PRIVATE-LATER', at=END, exit_price='150')
    _publish(db, _rec(db, second, 'SECOND-MEASURED'), -1001, 503)
    codes = [owner.analyst_code, second.analyst_code]
    if number == 3:
        third = _user(db, 54401)
        _publish(db, _rec(db, third, 'THIRD-NO-RESULT', exit_price=None), -1001, 504)
        codes.append(third.analyst_code)
    path = '/api/webapp/read-models/analyst-comparison'
    params = _params(viewer, codes=','.join(codes), include_evidence='true')
    async with _client(world) as client:
        first = await client.get(path, params=params)
        assert first.status_code == 200, first.text
        body = first.json()
        assert len(body['comparison_frame']) == 64 and len(body['comparison_revision']) == 64
        assert [item['analyst']['code'] for item in body['reports']] == codes
        assert [item['denominator'] for item in body['reports']] == ([1,1] if number == 2 else [1,1,0])
        assert body['reports'][0]['received'] == 2
        assert [item['evidence_available'] for item in body['reports']] == ([True,True] if number == 2 else [True,True,False])
        assert 'REC-' not in first.text and 'OWN-PRIVATE' not in first.text
        assert not any('recommendations' in item for item in body['reports'])
        drill = {**params,'explain_code':codes[0],'frame_through':body['reports'][0]['scope']['created_through_utc'],
                 'frame_token':body['comparison_frame']}
        proof = await client.get(path, params=drill)
        assert proof.status_code == 200, proof.text
        assert proof.headers['cache-control'] == 'private, no-store'
        verified = proof.json()
        assert verified['reports'] == body['reports']
        assert verified['comparison_frame'] == body['comparison_frame']
        assert verified['comparison_evidence']['code'] == codes[0]
        assert verified['comparison_evidence']['row']['ref'] == 'REC-OWN-MEASURED'
        assert verified['comparison_evidence']['row']['result_pct'] is not None
        assert 'OWN-PRIVATE' not in proof.text and 'REC-SECOND-MEASURED' not in proof.text
        if number == 3:
            unavailable = (await client.get(path, params={**drill,'explain_code':codes[2]})).json()
            assert unavailable['comparison_evidence'] is None
        denied_reuse = await client.get(path, params={**drill, 'actor_telegram_id':world.visitor.telegram_user_id})
        assert denied_reuse.status_code == 409 and denied_reuse.json() == {'detail':'COMPARISON_FRAME_CHANGED'}
        invalid = await client.get(path, params={**drill,'explain_code':'AN-MISSING'})
        assert invalid.status_code == 404 and invalid.json() == {'detail':'NOT_FOUND'}
        world.member.side_effect = None
        world.member.return_value = SimpleNamespace(user=SimpleNamespace(id=viewer.telegram_user_id),status='left')
        revoked = await client.get(path, params=drill)
        assert revoked.status_code == 409 and revoked.json() == denied_reuse.json()
        assert 'REC-' not in revoked.text
        refreshed = (await client.get(path, params=params)).json()
        assert refreshed['comparison_revision'] != body['comparison_revision']
        assert [item['denominator'] for item in refreshed['reports']] == [0] * number
        assert 'REC-' not in str(refreshed)


@pytest.mark.asyncio
async def test_comparison_frame_changes_on_same_count_replacement_and_expires_without_disclosure(world, monkeypatch):
    path = '/api/webapp/read-models/analyst-comparison'
    db, author, other, viewer = world.db, world.owner, world.second, world.visitor
    _publish(db, _rec(db, author, 'FIRST-SAMPLE'), -1001, 601)
    _publish(db, _rec(db, author, 'EQUAL-SAMPLE'), -1002, 602)
    params = _params(viewer, codes=f'{author.analyst_code},{other.analyst_code}', include_evidence='true')
    async with _client(world) as client:
        first = (await client.get(path, params=params)).json()
        drill = {**params, 'explain_code': author.analyst_code, 'frame_through': first['reports'][0]['scope']['created_through_utc'],
                 'frame_token': first['comparison_frame']}
        assert (await client.get(path, params=drill)).json()['comparison_evidence']['row']['ref'] == 'REC-FIRST-SAMPLE'

        async def other_channel(chat_id, user_id):
            return SimpleNamespace(user=SimpleNamespace(id=user_id), status='member' if chat_id == -1002 else 'left')
        world.member.side_effect = other_channel
        second = (await client.get(path, params=params)).json()
        assert second['reports'] == first['reports']
        assert second['comparison_revision'] != first['comparison_revision']
        replaced = await client.get(path, params=drill)
        assert replaced.status_code == 409 and replaced.json() == {'detail':'COMPARISON_FRAME_CHANGED'}
        assert 'REC-' not in replaced.text
        assert (await client.get(path, params={**drill,'frame_token':second['comparison_frame']})).json()['comparison_evidence']['row']['ref'] == 'REC-EQUAL-SAMPLE'

        later = END + timedelta(minutes=15, microseconds=1)
        monkeypatch.setattr(DossierScope, 'current', classmethod(lambda cls, market, days: cls(market, later - timedelta(days=days), later, days)))
        world.member.reset_mock()
        expired = await client.get(path, params={**drill,'frame_token':second['comparison_frame']})
        assert expired.status_code == 409 and expired.json() == replaced.json()
        assert 'REC-' not in expired.text
        world.member.assert_not_awaited()
