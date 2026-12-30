import csv
import io
import json
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from capitalguard.application.services import private_ledger_export as ledger
from capitalguard.application.services.summary_contract import summarize_analyst
from capitalguard.domain.entities import RecommendationStatus, UserTradeStatus, UserType
from capitalguard.infrastructure.db.models import Recommendation, UserTrade
from capitalguard.infrastructure.db.models.recommendation import RecommendationEvent
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram import commands
from capitalguard.interfaces.telegram.private_ledger_csv import ledger_csv


NOW = datetime(2026, 12, 17, tzinfo=timezone.utc)


def _user(db, chat, role, active=True):
    return UserRepository(db).find_or_create(telegram_id=chat, user_type=role, is_active=active)


def _rec(db, uid, status, *, exit_price=None, events=(), asset='ETHUSDT'):
    r = Recommendation(analyst_id=uid, status=status, market='Spot', asset=asset, entry=Decimal(100),
                       side='LONG', stop_loss=Decimal(90), targets=[{'price':'110','percentage':100}],
                       exit_price=exit_price, created_at=NOW)
    for kind in events:
        r.events.append(RecommendationEvent(event_type=kind, event_timestamp=NOW, event_data={}))
    db.add(r)
    db.flush()
    return r


def test_analyst_full_scope_csv_retains_all_statuses_denominator_and_true_zero(db_session):
    mine = _user(db_session, 40101, UserType.ANALYST)
    other = _user(db_session, 40102, UserType.ANALYST)
    for _ in range(105):
        _rec(db_session, mine.id, RecommendationStatus.PENDING)
    _rec(db_session, mine.id, RecommendationStatus.ACTIVE)
    _rec(db_session, mine.id, RecommendationStatus.CANCELLED)
    measured = _rec(db_session, mine.id, RecommendationStatus.CLOSED, exit_price=Decimal(100),
                    events=('ACTIVATED', 'FINAL_CLOSE'))
    missing = _rec(db_session, mine.id, RecommendationStatus.CLOSED, events=('ACTIVATED', 'FINAL_CLOSE'))
    _rec(db_session, other.id, RecommendationStatus.ACTIVE, asset='OTHER_SCOPE')
    result = ledger.read_private_ledger(db_session, mine.telegram_user_id)
    original = summarize_analyst(db_session, mine.id)
    assert result['row_count'] == 109 == original['inputs']['received']
    assert result['outcome']['denominator'] == original['outcome']['measurable']['count'] == 1
    assert result['outcome']['method'] == original['contract']
    assert result['outcome']['breakeven'] == 1 and result['outcome']['losses'] == 0
    assert result['outcome']['lifecycle_counts'] == original['inputs']['breakdown']
    content = list(csv.reader(io.StringIO(ledger_csv(result).decode('utf-8-sig'))))
    meta = {label: value for section, label, value, *_ in content[1:] if section == 'الملخص'}
    assert json.loads(meta['المقام المجمع (مجموع للعدّ فقط)']) == 1 and json.loads(meta['المنهج']) == 'summary_c_v1'
    records = [r for r in content if r[0] == 'السجل']
    assert len(records) == 109 and {r[7] for r in records} == {'PENDING','ACTIVE','CANCELLED','CLOSED'}
    assert all(r[3] == '' for r in records)  # no stored ref -> explicit absence, never legacy-<id>
    assert 'legacy-' not in str(content)
    measured_rows = [r for r in records if r[12] != '']
    assert len(measured_rows) == 1 and Decimal(measured_rows[0][12]) == 0
    missing_rows = [r for r in records if r[14] == 'NO_RESULT']
    assert len(missing_rows) == 1 and missing_rows[0][10] == missing_rows[0][12] == ''
    assert 'OTHER_SCOPE' not in str(content)


def test_trader_export_uses_personal_scalar_scope_and_stored_result(db_session):
    mine = _user(db_session, 40103, UserType.TRADER)
    other = _user(db_session, 40104, UserType.TRADER)
    for user, status, pnl, activation, tag in [
        (mine, UserTradeStatus.CLOSED, Decimal('-3'), NOW, None),
        (mine, UserTradeStatus.CLOSED, None, NOW, None),
        (mine, UserTradeStatus.ACTIVATED, None, NOW, None),
        (mine, UserTradeStatus.CANCELLED, None, None, None),
        (mine, UserTradeStatus.WATCHLIST, None, None, 'WATCH'),
        (other, UserTradeStatus.CLOSED, Decimal('33'), NOW, None),
    ]:
        db_session.add(UserTrade(user_id=user.id, asset='BTCUSDT', side='LONG', market='Spot', entry=Decimal(100),
                                 stop_loss=Decimal(90), targets=[], status=status, activated_at=activation,
                                 pnl_percentage=pnl, tracking_kind=tag))
    db_session.flush()
    snap = ledger.read_private_ledger(db_session, mine.telegram_user_id)
    assert snap['row_count'] == 4
    assert snap['outcome']['denominator'] == 1 and snap['outcome']['losses'] == 1
    assert snap['outcome']['not_measurable'] == {'NO_RESULT': 1}
    assert snap['scope']['outside_scope'] == ['AUDIT_WATCH', 'STRUCTURED_PLAN', 'NATIVE_PAPER', 'SHADOW']
    assert sum(row['price_return_pct'] is not None for row in snap['rows']) == 1


def test_over_limit_fails_closed_and_unknown_or_inactive_never_gets_export(db_session, monkeypatch):
    mine = _user(db_session, 40105, UserType.ANALYST)
    inactive = _user(db_session, 40106, UserType.ANALYST, active=False)
    _rec(db_session, mine.id, RecommendationStatus.ACTIVE)
    _rec(db_session, mine.id, RecommendationStatus.PENDING)
    monkeypatch.setattr(ledger, 'MAX_EXPORT_ROWS', 1)
    with pytest.raises(ledger.ExportNotAvailable, match='SCOPE_TOO_LARGE'):
        ledger.read_private_ledger(db_session, mine.telegram_user_id)
    for actor in (inactive.telegram_user_id, 49999):
        with pytest.raises(ledger.ExportNotAvailable, match='ACTOR_NOT_ACTIVE'):
            ledger.read_private_ledger(db_session, actor)


def _update(chat_type, chat_id, actor_id):
    msg = SimpleNamespace(reply_text=AsyncMock())
    return SimpleNamespace(effective_chat=SimpleNamespace(type=chat_type,id=chat_id), message=msg,
                           effective_user=SimpleNamespace(id=actor_id) if actor_id else None)


@pytest.mark.asyncio
@pytest.mark.parametrize('chat_type,chat_id,actor_id',[('group',-27,40201),('supergroup',-28,40201),
    ('channel',-29,None),('private',40202,40201),('private',40201,None)])
async def test_export_guard_precedes_any_account_read_or_message(monkeypatch, chat_type, chat_id, actor_id):
    read = Mock(side_effect=AssertionError('must not read account'))
    monkeypatch.setattr(ledger, 'read_private_ledger_snapshot', read)
    send = AsyncMock()
    update = _update(chat_type,chat_id,actor_id)
    await commands.export_cmd(update, SimpleNamespace(bot=SimpleNamespace(send_document=send)))
    read.assert_not_called()
    send.assert_not_awaited()
    update.message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_matching_private_export_sends_only_to_actor_with_core_values(monkeypatch, db_session):
    actor = _user(db_session, 40201, UserType.ANALYST)
    _rec(db_session,actor.id,RecommendationStatus.PENDING)
    snap = ledger.read_private_ledger(db_session, actor.telegram_user_id)
    read = Mock(return_value=snap)
    monkeypatch.setattr(ledger, 'read_private_ledger_snapshot', read)
    send = AsyncMock()
    update = _update('private', 40201, 40201)
    await commands.export_cmd(update, SimpleNamespace(bot=SimpleNamespace(send_document=send)))
    read.assert_called_once_with(40201)
    send.assert_awaited_once()
    sent = send.await_args.kwargs
    assert sent['chat_id'] == 40201 and sent['document'].input_file_content == ledger_csv(snap)
    assert 'المقام: 0' in sent['caption']


@pytest.mark.asyncio
async def test_web_route_is_private_and_echoes_same_metadata_as_csv(monkeypatch, db_session):
    import httpx
    from fastapi import FastAPI
    from capitalguard.interfaces.api.routers import webapp

    actor = _user(db_session, 40301, UserType.ANALYST)
    _rec(db_session, actor.id, RecommendationStatus.ACTIVE)
    snapshot = ledger.read_private_ledger(db_session, actor.telegram_user_id)
    read = Mock(return_value=snapshot)
    monkeypatch.setattr(ledger, 'read_private_ledger_snapshot', read)
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'isolated-stage-e-fixture')
    app = FastAPI()
    app.include_router(webapp.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test.invalid') as client:
        path = '/api/webapp/read-models/private-ledger-summary?actor_telegram_id=40301'
        denied = await client.get(path)
        assert denied.status_code in (401, 403)
        read.assert_not_called()
        received = await client.get(path, headers={'Authorization': 'Bearer isolated-stage-e-fixture'})
    assert received.status_code == 200
    assert received.headers['cache-control'] == 'private, no-store'
    assert 'rows' not in received.json()  # no private records copied to this Web summary
    read.assert_called_once_with(40301)
    table = list(csv.reader(io.StringIO(ledger_csv(snapshot).decode('utf-8-sig'))))
    lines = {label: value for section, label, value, *_ in table if section == 'الملخص'}
    assert json.loads(lines['المقام المجمع (مجموع للعدّ فقط)']) == received.json()['outcome']['denominator']
    assert json.loads(lines['المنهج']) == received.json()['outcome']['method']
    assert json.loads(lines['أعداد الحالات']) == received.json()['outcome']['lifecycle_counts']


def test_stored_out_of_scope_links_are_excluded_from_trader_rows_and_denominator(db_session):
    from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX
    from capitalguard.infrastructure.db.performance_repository import PerformanceRepository

    trader = _user(db_session, 40401, UserType.TRADER)
    analyst = _user(db_session, 40402, UserType.ANALYST)
    paper = _rec(db_session, analyst.id, RecommendationStatus.PENDING)
    paper.native_acceptance_revision = PAPER_REVISION_PREFIX + 'a' * 32
    paper.native_order_kind = 'LIMIT'
    regular = _rec(db_session, analyst.id, RecommendationStatus.PENDING)
    shadow = _rec(db_session, analyst.id, RecommendationStatus.PENDING)
    shadow.is_shadow = True
    plan = _rec(db_session, analyst.id, RecommendationStatus.PENDING)
    plan.entry_plan_terms = {"kind": "fixture-plan"}
    for source, asset, status, pnl in (
        (paper, 'EXCLUDED_PAPER_CLOSED', UserTradeStatus.CLOSED, Decimal('95')),
        (paper, 'EXCLUDED_PAPER_UNPRICED', UserTradeStatus.CLOSED, None),
        (paper, 'EXCLUDED_PAPER_ACTIVE', UserTradeStatus.ACTIVATED, None),
        (shadow, 'EXCLUDED_SHADOW', UserTradeStatus.CLOSED, Decimal('80')),
        (plan, 'EXCLUDED_PLAN', UserTradeStatus.CLOSED, Decimal('97')),
        (None, 'EXCLUDED_WATCH', UserTradeStatus.CLOSED, Decimal('98')),
        (regular, 'INCLUDED_REGULAR_LINK', UserTradeStatus.CLOSED, Decimal('2')),
        (None, 'INCLUDED_DIRECT', UserTradeStatus.CLOSED, Decimal('-3')),
    ):
        db_session.add(UserTrade(user_id=trader.id, source_recommendation_id=source.id if source else None,
                                 asset=asset, side='LONG', market='Spot', entry=Decimal(100), stop_loss=Decimal(90),
                                 targets=[], status=status, activated_at=NOW, pnl_percentage=pnl,
                                 tracking_kind="WATCH" if asset == "EXCLUDED_WATCH" else None))
    db_session.flush()
    snapshot = ledger.read_private_ledger(db_session, trader.telegram_user_id)
    assert {r['asset'] for r in snapshot['rows']} == {'INCLUDED_REGULAR_LINK', 'INCLUDED_DIRECT'}
    perf = PerformanceRepository(db_session)
    standalone = perf.get_activated_portfolio_summary(trader.id)
    assert snapshot['row_count'] == snapshot['outcome']['denominator'] == standalone['total_trades'] == 2
    assert standalone['aggregate_score'] == Decimal('-1')
    assert snapshot['outcome']['not_measurable'] == {'NO_RESULT': 0}
    assert perf.get_trader_funnel_metrics(trader.id)['total_logged'] == 2
    assert len(perf.get_closed_activated_trades_for_user(trader.id)) == 2
    assert set(snapshot['scope']['outside_scope']) == {'NATIVE_PAPER', 'SHADOW', 'AUDIT_WATCH', 'STRUCTURED_PLAN'}
    assert 'EXCLUDED_' not in ledger_csv(snapshot).decode('utf-8-sig')
