from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
import hashlib
import io
import zipfile

import pytest

from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.ordered_spot_reconciliation import (
    BinanceOrderedSpotArchive, OrderedSpotUnavailable, SpotPrint, plan_ordered_spot,
)
from capitalguard.application.services.recommendation_audit_evidence import ELIGIBLE, stage_latch_release
from capitalguard.application.services.stale_recommendation_closure_service import StaleRecommendationClosureService
from capitalguard.domain.entities import OrderType
from capitalguard.infrastructure.db.models import PublicationDelivery, RecommendationEvent, RecommendationStatusEnum as S
from tests.test_alert_loop_lifecycle_e2e import _Env, CHANNEL, TP2
from tests.test_reconcile_independent_session import registry  # noqa: F401

UTC = timezone.utc
D = Decimal
START = datetime(2026, 12, 16, 14, 35, 0, 100, tzinfo=UTC)
END = datetime(2026, 12, 17, tzinfo=UTC)


class Archive:
    def __init__(self, prices, *, gaps=False):
        self.points = [SpotPrint(90 + i + (i > 1 and gaps), START + timedelta(microseconds=30 * (i - 1) + 1), D(price))
                       for i, price in enumerate(prices)]
        self.digest = 'a' * 64

    def daily(self, symbol, day):
        assert symbol == 'BTCUSDT' and day == START.date()
        return 'https://archive.invalid/exact-fixture', self.digest, iter(self.points)


def _activity(status=S.ACTIVE, order_type=OrderType.MARKET):
    trigger = {'status': status, 'side': 'LONG', 'entry': D(100), 'stop_loss': D(90),
               'targets': TP2, 'order_type': order_type, 'processed_events': set()}
    terms = {'asset': 'BTCUSDT', 'market': 'Spot', 'profit_stop_mode': 'NONE', 'targets': TP2,
             'exit_strategy': 'CLOSE_AT_FINAL_TP'}
    return AlertService.__new__(AlertService), trigger, terms


@pytest.mark.parametrize('status,order,prices,expected', [
    (S.ACTIVE, OrderType.MARKET, [100, 91, 89, 121], ['STOP']),
    (S.ACTIVE, OrderType.MARKET, [100, 105, 110, 89], ['TARGET', 'STOP']),
    (S.PENDING, OrderType.LIMIT, [100, 104, 99, 110, 89], ['ACTIVATE', 'TARGET', 'STOP']),
    (S.PENDING, OrderType.LIMIT, [100, 104, 89, 99, 110], ['INVALIDATE']),
    (S.PENDING, OrderType.STOP_MARKET, [100, 98, 101, 110, 89], ['ACTIVATE', 'TARGET', 'STOP']),
])
def test_ordered_market_prints_follow_existing_scalar_precedence_at_microseconds(status, order, prices, expected):
    alert, trigger, terms = _activity(status, order)
    archive = Archive(prices)
    replay = plan_ordered_spot(alert, trigger, terms, D(100), start=START, end=END, provider=archive)
    assert [e.kind for e in replay.effects] == expected
    assert all(e.trade in archive.points and e.trade.observed_at.microsecond for e in replay.effects)
    marker = replay.effects[-1]
    if marker.kind == 'STOP':
        assert marker.price == D(89)
    elif marker.kind == 'INVALIDATE':
        assert marker.price is None and marker.trade.price == 89


@pytest.mark.parametrize('prices,gaps,reason', [
    ([100, 104, 110, 89], True, 'ORDERED_SPOT_SEQUENCE_GAP'),
    ([100, 104, 121, 89], False, 'ORDERED_SPOT_MULTIPLE_LEVELS_ONE_PRINT'),
    ([100, 104, 110, 109], False, 'OPEN_NO_TERMINAL_ORDERED_EVIDENCE'),
])
def test_unproven_or_nonterminal_prefix_is_held(prices, gaps, reason):
    alert, trigger, terms = _activity()
    with pytest.raises(OrderedSpotUnavailable, match=reason):
        plan_ordered_spot(alert, trigger, terms, D(100), start=START, end=END, provider=Archive(prices, gaps=gaps))


def test_archive_uses_microseconds_and_verifies_hash_and_member(monkeypatch):
    name = 'BTCUSDT-aggTrades-2026-12-16'
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, 'w') as archive:
        archive.writestr(name + '.csv', '4170257272,43524.50,1,1,2,1797430871295707,True,True\n')
    data = payload.getvalue()
    checksum = hashlib.sha256(data).hexdigest()
    reader = BinanceOrderedSpotArchive()
    monkeypatch.setattr(reader, '_get', lambda url, _: f'{checksum}  {name}.zip\n'.encode() if url.endswith('.CHECKSUM') else data)
    u, digest, rows = reader.daily('BTCUSDT', START.date())
    print_ = tuple(rows)[0]
    assert u.endswith(name + '.zip') and digest == checksum
    assert print_.observed_at == datetime(2026, 12, 16, 14, 21, 11, 295707, tzinfo=UTC)
    assert print_.sequence == 4170257272 and print_.price == D('43524.50')
    monkeypatch.setattr(reader, '_get', lambda url, _: f'{"0" * 64}  {name}.zip\n'.encode() if url.endswith('.CHECKSUM') else data)
    with pytest.raises(OrderedSpotUnavailable, match='CHECKSUM_MISMATCH'):
        reader.daily('BTCUSDT', START.date())


def _eligible(env, marked=True):
    row = env.rec()
    row.created_at = START - timedelta(seconds=1)
    row.public_ref = f'REC-ORDERED-SPOT-{env.rec_id}'
    row.is_shadow = True
    origin = next(e for e in row.events if e.event_type == f'CREATED_{row.status.value}')
    origin.event_timestamp = row.created_at
    origin.event_data = {'mode': 'MARKET', **({'recommendation_audit_schema': 1} if marked else {})}
    env.s.flush()
    stage_latch_release(env.s, row)
    env.s.flush()
    if marked:
        eligible = env.s.query(RecommendationEvent).filter_by(recommendation_id=row.id, event_type=ELIGIBLE).one()
        eligible.event_data = dict(eligible.event_data, effective_at=START.isoformat())
        eligible.event_timestamp = START
    if marked:
        env.s.add(PublicationDelivery(recommendation_id=row.id, telegram_channel_id=CHANNEL, telegram_message_id=20,
                                      operation='CREATE', status='SENT', idempotency_key=f'seed-create:{row.id}'))
    env.s.commit()


@pytest.mark.asyncio
async def test_review_exact_apply_timestamps_partial_size_outbox_and_restart(registry):
    env = _Env(registry, 'LONG', S.ACTIVE, '100', '90', TP2, True, market='Spot', created_active=True)
    _eligible(env)
    svc = StaleRecommendationClosureService(env.life, MagicMock())
    inputs = Archive([100, 104, 110, 89])
    reviewed = await svc.ordered_spot(env.rec_id, end=END, provider=inputs)
    assert reviewed["status"] == "REVIEW_REQUIRED" and reviewed["last_event"] == ELIGIBLE, reviewed
    assert reviewed['eligibility_at'] == START.isoformat()
    assert reviewed['destinations'] == [(CHANNEL, 20)]
    assert env.types() == ['CREATED_ACTIVE', ELIGIBLE] and env.deliveries() == [('CREATE', 'SENT', '')]
    assert (await svc.ordered_spot(env.rec_id, end=END, apply_key='0' * 64, provider=inputs))['reason'] == 'REVIEWED_EVIDENCE_CHANGED'
    assert env.types() == ['CREATED_ACTIVE', ELIGIBLE]
    applied = await svc.ordered_spot(env.rec_id, end=END, apply_key=reviewed['proof_key'], provider=inputs)
    assert applied['status'] == 'RECONCILED', applied
    assert env.types() == ['CREATED_ACTIVE', ELIGIBLE, 'TP1_HIT', 'PARTIAL', 'FINAL_CLOSE', 'VERIFIED_ORDERED_SPOT_RECONCILIATION']
    assert env.rec().status == S.CLOSED and env.rec().open_size_percent == 0
    env.s.expire_all()
    events = env.s.query(RecommendationEvent).filter_by(recommendation_id=env.rec_id).order_by(RecommendationEvent.id).all()
    for event, trade in zip(events[2:5], [inputs.points[2], inputs.points[2], inputs.points[3]], strict=True):
        assert event.event_timestamp.replace(tzinfo=UTC) == trade.observed_at
        assert event.event_data['venue_aggregate_id'] == trade.sequence
        assert event.event_data['execution_evidence'] is False
    assert events[3].event_data['lifecycle_close_percent'] == 50
    assert events[4].event_data['reason'] == 'SL_HIT'
    rows = env.s.query(PublicationDelivery).filter_by(recommendation_id=env.rec_id).all()
    notices = [r for r in rows if r.operation in ('REPLY', 'CLOSE')]
    assert len(rows) == 5 and len(notices) == 3
    assert all(r.telegram_channel_id == CHANNEL and 'سُجّل بمراجعة تاريخية' in r.payload_json['text'] and 'UTC' not in r.payload_json['text'] and r.payload_json['ordered_spot_reply_to'] == 20 for r in notices)
    assert len({r.idempotency_key for r in rows}) == len(rows)
    recreated = StaleRecommendationClosureService(env.life, MagicMock())
    result = await recreated.ordered_spot(env.rec_id, end=END, apply_key=reviewed['proof_key'], provider=inputs)
    assert result['status'] == 'ALREADY_RECONCILED'
    assert len(env.deliveries()) == 5


@pytest.mark.asyncio
async def test_reconciliation_accepts_confirmed_replacement_card_in_same_channel(registry):
    """After a card replacement, ordered Spot reconciliation binds to the
    confirmed REPLACE standing in the same channel at its current
    published message id, not only to the original CREATE."""
    from capitalguard.infrastructure.db.models import PublishedMessage

    env = _Env(registry, 'LONG', S.ACTIVE, '100', '90', TP2, True, market='Spot', created_active=True)
    _eligible(env)  # original CREATE SENT at message 20
    env.s.add(PublicationDelivery(recommendation_id=env.rec_id, telegram_channel_id=CHANNEL,
                                  telegram_message_id=25, operation='REPLACE', status='SENT',
                                  idempotency_key=f'seed-replace:{env.rec_id}',
                                  payload_json={'replace_message_id': 20,
                                                'original_neutralization': 'deleted'}))
    env.s.query(PublishedMessage).filter_by(
        recommendation_id=env.rec_id, telegram_channel_id=CHANNEL).one().telegram_message_id = 25
    env.s.commit()
    assert env.life.ordered_spot_published_destinations(env.s, env.rec_id) == [(CHANNEL, 25)]
    svc = StaleRecommendationClosureService(env.life, MagicMock())
    inputs = Archive([100, 104, 110, 89])
    reviewed = await svc.ordered_spot(env.rec_id, end=END, provider=inputs)
    assert reviewed['status'] == 'REVIEW_REQUIRED', reviewed
    assert reviewed['destinations'] == [(CHANNEL, 25)]
    applied = await svc.ordered_spot(env.rec_id, end=END, apply_key=reviewed['proof_key'], provider=inputs)
    assert applied['status'] == 'RECONCILED', applied
    notices = [r for r in env.s.query(PublicationDelivery).filter_by(recommendation_id=env.rec_id).all()
               if r.operation in ('REPLY', 'CLOSE')]
    assert notices and all(r.telegram_channel_id == CHANNEL
                           and r.payload_json['ordered_spot_reply_to'] == 25 for r in notices)


@pytest.mark.asyncio
async def test_unproved_old_open_record_remains_held_with_no_writes(registry):
    env = _Env(registry, 'LONG', S.ACTIVE, '100', '90', TP2, True, market='Spot', created_active=True)
    _eligible(env, marked=False)
    svc = StaleRecommendationClosureService(env.life, MagicMock())
    result = await svc.ordered_spot(env.rec_id, end=END, provider=Archive([100, 89, 88]))
    assert result['status'] == 'HELD' and result['reason'] == 'ORIGINAL_BOUNDARY_AND_LEVELS_UNPROVEN'
    assert env.types() == ['CREATED_ACTIVE'] and env.deliveries() == [] and env.rec().status == S.ACTIVE


@pytest.mark.asyncio
@pytest.mark.parametrize('market,precutover,will_write', [('Spot', True, False), ('Spot', False, True), ('Futures', True, True)])
async def test_cutover_guard_holds_old_scalar_spot_before_processing_time_effects(registry, monkeypatch, market, precutover, will_write):
    monkeypatch.setenv('ALERT_SPOT_FEED_ENABLED', '1')
    monkeypatch.setenv('ALERT_SCALAR_SPOT_CUTOVER_UTC', '2026-12-16T14:35:00Z')
    env = _Env(registry, 'LONG', S.ACTIVE, '100', '90', TP2, True, market=market, created_active=True)
    env.rec().created_at = START - timedelta(seconds=1) if precutover else START
    env.s.commit()
    await env.start()
    try:
        assert env.svc.scalar_spot_reconciliation_held_count() == int(market == 'Spot' and precutover)
        await env.feed('85', '88', key=f'BTCUSDT:{market}')
        assert ('FINAL_CLOSE' in env.types()) is will_write
        assert bool(env.deliveries()) is will_write
    finally:
        await env.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('ack', ['sent', 'unknown', 'crash'])
async def test_ordered_notification_claim_once_even_after_lost_ack_or_restart(registry, ack):
    env = _Env(registry, 'LONG', S.ACTIVE, '100', '90', TP2, True, market='Spot')
    notifier = MagicMock()
    notifier.post_notification_reply = AsyncMock(return_value=601 if ack == 'sent' else False)
    env.outbox.notifier = notifier
    notice = env.outbox.enqueue_operation(env.s, env.rec_id, [CHANNEL], 'REPLY', 'ordered:test:0',
                                          payload={'text': 'late', 'ordered_spot_notice': True, 'ordered_spot_reply_to': 20})[0]
    did = notice.id
    if ack == 'crash':
        notice.status = 'PROCESSING'
        notice.attempts = 1
        notice.updated_at = datetime(2026, 1, 1, tzinfo=UTC)
    env.s.commit()
    if ack == 'crash':
        assert env.outbox.recover_stale_processing() == 1
    else:
        result = await env.outbox._deliver_one(did, env.outbox._load_delivery_entity(env.rec_id))
        assert result['bucket'] == ('success' if ack == 'sent' else 'failed')
    again = await env.outbox._deliver_one(did, env.outbox._load_delivery_entity(env.rec_id), allow_failed_retry=True)
    assert again['bucket'] == ('skipped' if ack == 'sent' else 'failed')  # unconfirmed never re-sent
    env.s.expire_all()
    row = env.s.get(PublicationDelivery, did)
    assert row.attempts == 1
    assert row.status == ('SENT' if ack == 'sent' else 'FAILED')
    if ack == 'crash':
        notifier.post_notification_reply.assert_not_awaited()
    else:
        notifier.post_notification_reply.assert_awaited_once_with(CHANNEL, 20, 'late · #1', require_reply=True)
    if ack != 'sent':
        assert row.last_error == 'ORDERED_SPOT_SEND_UNCONFIRMED'


@pytest.mark.asyncio
async def test_index_counts_pending_before_feed_and_excludes_native_paper(registry, monkeypatch):
    monkeypatch.delenv('ALERT_SPOT_FEED_ENABLED', raising=False)
    env = _Env(registry, 'LONG', S.PENDING, '100', '90', TP2, True, market='Spot')
    assert env.svc.scalar_spot_trigger_count() is None
    await env.start()
    try:
        assert env.svc.scalar_spot_trigger_count() == 1  # no market tick or socket has existed
        assert env.svc.active_triggers['BTCUSDT:Spot'][0]['status'] == S.PENDING
        row = env.rec()
        row.native_acceptance_revision = 'spot-paper-v1:' + 'a' * 32
        row.native_order_kind = 'BREAKOUT'
        env.s.commit()
        assert await env.svc.build_triggers_index()
        assert env.svc.scalar_spot_trigger_count() == 0
        assert not env.svc.active_triggers.get('BTCUSDT:Spot')
        await env.feed('80', '120', key='BTCUSDT:Spot')
        assert env.rec().status == S.PENDING and env.types() == [] and env.deliveries() == []
        svc = StaleRecommendationClosureService(env.life, MagicMock())
        result = await svc.ordered_spot(env.rec_id, end=END, provider=Archive([100, 89, 88]))
        assert result['reason'] == 'EXISTING_OWNER_OR_HANDOFF_NOT_COMPLETE'
    finally:
        await env.stop()


@pytest.mark.asyncio
async def test_ordered_limit_below_entry_and_stop_only_invalidates(registry):
    env = _Env(registry, 'LONG', S.PENDING, '100', '90', TP2, True, market='Spot')
    env.s.add(RecommendationEvent(recommendation_id=env.rec_id, event_type='CREATED_PENDING', event_data={}))
    env.s.commit()
    _eligible(env)
    svc = StaleRecommendationClosureService(env.life, MagicMock())
    inputs = Archive([100, 89, 105, 122])
    result = await svc.ordered_spot(env.rec_id, end=END, provider=inputs)
    assert [effect[0] for effect in result['effects']] == ['INVALIDATE']
    assert (await svc.ordered_spot(env.rec_id, end=END, provider=inputs, apply_key=result['proof_key']))['status'] == 'RECONCILED'
    assert env.types() == ['CREATED_PENDING', ELIGIBLE, 'INVALIDATED', 'VERIFIED_ORDERED_SPOT_RECONCILIATION']
    row = env.rec()
    assert row.status == S.CLOSED and row.activated_at is None and row.exit_price is None
    assert row.closed_at.replace(tzinfo=UTC) == inputs.points[1].observed_at
    assert sorted(o for o, _, _ in env.deliveries()) == ['CLOSE', 'CREATE', 'UPDATE']


@pytest.mark.asyncio
async def test_later_index_refresh_failure_invalidates_readiness_until_new_success(registry, monkeypatch):
    import httpx
    from fastapi import FastAPI
    from capitalguard.interfaces.api import main

    monkeypatch.setenv('ALERT_SPOT_FEED_ENABLED', '1')
    monkeypatch.setenv('ALERT_SCALAR_SPOT_CUTOVER_UTC', '2026-12-15T00:00:00Z')
    env = _Env(registry, 'LONG', S.PENDING, '100', '90', TP2, True, market='Spot')
    env.rec().created_at = START
    env.s.commit()
    await env.start()
    monkeypatch.setattr(env.svc, 'is_running', lambda: True)
    monkeypatch.setattr(env.svc, 'symbol_tick_ages', lambda: {'BTCUSDT:Spot': 0.1, 'BTCUSDT:Futures': 0.2})
    monkeypatch.setattr(main, '_stuck_receipt_count', lambda: 0)
    app = FastAPI()
    app.get('/ready')(main.readiness_check)
    app.state.ready, app.state.runtime_status, app.state.degraded_tasks, app.state.ptb_app = True, 'ready', set(), True
    app.state.services = {'alert_service': env.svc}
    monkeypatch.setattr(main, 'app', app)

    async def readiness():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://local.invalid') as client:
            return await client.get('/ready')
    try:
        assert env.svc.scalar_spot_trigger_count() == 1
        assert (await readiness()).status_code == 200
        original = env.svc._read_trigger_index
        monkeypatch.setattr(env.svc, '_read_trigger_index', lambda: None)
        assert not await env.svc.build_triggers_index()
        assert env.svc.active_trigger_count('Spot') == 1  # still last-known, not usable
        red = await readiness()
        assert red.status_code == 503
        assert main._readiness_detail()[1]['checks']['alert_scalar_spot_degradation'] == 'COVERAGE_UNVERIFIABLE'
        assert env.svc.diagnostics()['index_coverage_current'] is False
        assert env.svc.scalar_spot_trigger_count() is None
        assert env.svc.scalar_spot_reconciliation_held_count() is None
        monkeypatch.setattr(env.svc, '_read_trigger_index', original)
        assert await env.svc.build_triggers_index()
        assert env.svc.scalar_spot_trigger_count() == 1
        assert env.svc.diagnostics()['index_coverage_current'] is True
        assert (await readiness()).status_code == 200
    finally:
        await env.stop()


@pytest.mark.asyncio
async def test_changed_published_destination_invalidates_exact_review(registry):
    from capitalguard.infrastructure.db.models import PublishedMessage

    env = _Env(registry, 'LONG', S.ACTIVE, '100', '90', TP2, True, market='Spot', created_active=True)
    _eligible(env)
    svc = StaleRecommendationClosureService(env.life, MagicMock())
    inputs = Archive([100, 104, 110, 89])
    reviewed = await svc.ordered_spot(env.rec_id, end=END, provider=inputs)
    new_channel = CHANNEL - 1
    env.s.add(PublishedMessage(recommendation_id=env.rec_id, telegram_channel_id=new_channel, telegram_message_id=21))
    env.s.add(PublicationDelivery(recommendation_id=env.rec_id, telegram_channel_id=new_channel, telegram_message_id=21,
                                  operation='CREATE', status='SENT', idempotency_key=f'new-create:{env.rec_id}'))
    env.s.commit()
    result = await svc.ordered_spot(env.rec_id, end=END, apply_key=reviewed['proof_key'], provider=inputs)
    assert result['reason'] == 'REVIEWED_EVIDENCE_CHANGED'
    assert all(operation == 'CREATE' for operation, _, _ in env.deliveries())
    assert env.types() == ['CREATED_ACTIVE', ELIGIBLE]


@pytest.mark.asyncio
async def test_pinned_reconciliation_reply_never_moves_to_a_replacement_post(registry):
    from capitalguard.infrastructure.db.models import PublishedMessage

    env = _Env(registry, 'LONG', S.ACTIVE, '100', '90', TP2, True, market='Spot')
    notifier = MagicMock()
    notifier.post_notification_reply = AsyncMock(return_value=601)
    env.outbox.notifier = notifier
    notice = env.outbox.enqueue_operation(env.s, env.rec_id, [CHANNEL], 'REPLY', 'ordered:test:0',
                                          payload={'text': 'late', 'ordered_spot_notice': True,
                                                   'ordered_spot_reply_to': 20})[0]
    env.s.query(PublishedMessage).filter_by(recommendation_id=env.rec_id).one().telegram_message_id = 99
    env.s.commit()
    result = await env.outbox._deliver_one(notice.id, env.outbox._load_delivery_entity(env.rec_id))
    assert result['bucket'] == 'failed' and result['item']['error'] == 'ORDERED_SPOT_DESTINATION_CHANGED'
    notifier.post_notification_reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconciliation_transport_requires_exact_reply_no_standalone_fallback():
    from telegram.error import BadRequest
    from capitalguard.infrastructure.notify.telegram import TelegramNotifier

    from capitalguard.domain.ports import TelegramReplyOriginalNotFound
    notifier = TelegramNotifier.__new__(TelegramNotifier)
    notifier.bot = MagicMock()
    notifier.bot.send_message = AsyncMock(side_effect=BadRequest('message to reply not found'))
    # Outputs-C: a proven-gone anchor raises the typed outcome (absence
    # evidence + terminal anchor block), never a standalone fallback.
    with pytest.raises(TelegramReplyOriginalNotFound):
        await notifier.post_notification_reply(CHANNEL, 20, 'late · #1', require_reply=True)
    notifier.bot.send_message.assert_awaited_once()
    kwargs = notifier.bot.send_message.await_args.kwargs
    assert kwargs['chat_id'] == CHANNEL
    assert kwargs['reply_parameters'].message_id == 20
    assert kwargs['reply_parameters'].allow_sending_without_reply is False
    assert 'allow_sending_without_reply' not in kwargs
    notifier.bot.send_message.reset_mock(side_effect=True)
    notifier.bot.send_message.return_value.message_id = 601
    notifier.bot.send_message.return_value.chat.id = CHANNEL
    assert await notifier.post_notification_reply(CHANNEL, 20, 'ordinary notice') == 601
    ordinary = notifier.bot.send_message.await_args.kwargs
    assert ordinary['reply_to_message_id'] == 20 and ordinary['allow_sending_without_reply'] is True
    assert 'reply_parameters' not in ordinary


@pytest.mark.asyncio
@pytest.mark.parametrize('tracking_kind', [None, 'PERSONAL', 'WATCH'])
async def test_ordered_spot_will_not_backdate_any_linked_follower_cohort(registry, tracking_kind):
    from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus

    env = _Env(registry, 'LONG', S.ACTIVE, '100', '90', TP2, True, market='Spot', created_active=True)
    _eligible(env)
    row = env.rec()
    follower = UserTrade(user_id=row.analyst_id, source_recommendation_id=row.id, asset='BTCUSDT',
                         side='LONG', entry=D(100), stop_loss=D(90), targets=TP2,
                         status=UserTradeStatus.WATCHLIST if tracking_kind == 'WATCH' else UserTradeStatus.ACTIVATED,
                         source_type='TRACKED_RECOMMENDATION', tracking_kind=tracking_kind, market='Spot')
    env.s.add(follower)
    env.s.commit()
    original = follower.status
    svc = StaleRecommendationClosureService(env.life, MagicMock())
    inputs = Archive([100, 89])
    reviewed = await svc.ordered_spot(env.rec_id, end=END, provider=inputs)
    applied = await svc.ordered_spot(env.rec_id, end=END, apply_key=reviewed['proof_key'], provider=inputs)
    assert applied['status'] == 'REFUSED' and applied['reason'] == 'FOLLOWER_TIMELINE_UNPROVEN'
    env.s.refresh(follower)
    assert follower.status == original
    assert env.types() == ['CREATED_ACTIVE', ELIGIBLE] and env.deliveries() == [('CREATE', 'SENT', '')]
