"""Scalar wire prints through the real queue/worker/DB/outbox, without a live venue or Telegram."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock
from types import SimpleNamespace

import pytest

from capitalguard.application.services import alert_service as alerts
from capitalguard.infrastructure.db.models import PublicationDelivery, RecommendationEvent, RecommendationStatusEnum as S
from capitalguard.infrastructure.market.ws_client import BinanceSpotWSClient, BinanceWSClient
from capitalguard.infrastructure.sched.price_streamer import PriceStreamer
from capitalguard.interfaces.telegram.ui_texts import _build_clean_timeline
from tests.test_alert_loop_lifecycle_e2e import CHANNEL, TP2, _Env
from tests.test_reconcile_independent_session import registry  # noqa: F401

UTC = timezone.utc
START = datetime(2026, 12, 16, 14, 35, tzinfo=UTC)
BASE_MS = 1797431700000
BASE_ID = 4170414282


def event_rows(env):
    env.s.expire_all()
    return env.s.query(RecommendationEvent).filter_by(recommendation_id=env.rec_id).order_by(RecommendationEvent.id).all()


async def send_print(env, market, seq, price, *, missing=False, window=False, replay=False):
    client = (BinanceSpotWSClient if market == 'Spot' else BinanceWSClient).__new__(
        BinanceSpotWSClient if market == 'Spot' else BinanceWSClient)
    event_ms = BASE_MS + seq * 1000
    wire = {'e': 'aggTrade', 's': 'BTCUSDT', 'p': str(price), 'T': event_ms,
            'a': BASE_ID + seq, 'f': BASE_ID + seq, 'l': BASE_ID + seq}
    normalized = client._parse_agg_trade(wire)
    assert normalized['venue_ts'] == event_ms and normalized['agg_id'] == BASE_ID + seq
    stream = PriceStreamer.__new__(PriceStreamer)
    stream.price_queue = env.svc.price_queue
    stream.card_quotes = MagicMock()
    payload = {**normalized, 'market': market, 'replay': replay}
    if missing:
        payload.pop('agg_id')
    if window:
        payload.update(window=True, venue_ts_end=event_ms + 999, low=price, high=price + 1, close=price)
    await stream._handle_price(payload, source_market=market)
    await asyncio.wait_for(env.svc.price_queue.join(), 5)
    q = env.svc._symbol_queues.get(f'BTCUSDT:{market}')
    if q is not None:
        await asyncio.wait_for(q.join(), 5)
    for rebuild in env.rebuild_tasks:
        await asyncio.wait_for(rebuild, 5)
    env.rebuild_tasks.clear()
    return datetime.fromtimestamp(event_ms / 1000, UTC).isoformat(), str(BASE_ID + seq)


def notices(env):
    env.s.expire_all()
    return env.s.query(PublicationDelivery).filter(
        PublicationDelivery.recommendation_id == env.rec_id,
        PublicationDelivery.operation.in_(['REPLY', 'CLOSE']),
    ).order_by(PublicationDelivery.id).all()


def assert_anchored_notice(env, close_event):
    delivery, = [d for d in notices(env) if d.operation == 'CLOSE']
    original = env.s.query(PublicationDelivery).filter_by(recommendation_id=env.rec_id, operation='CREATE').one()
    assert delivery.telegram_channel_id == CHANNEL
    assert int(delivery.payload_json['lifecycle_reply_to']) == 20
    assert int(delivery.payload_json['lifecycle_reply_create_id']) == original.id
    assert delivery.idempotency_key.endswith(f':event:{close_event.id}')
    return delivery.payload_json['text']


def seed(env):
    env.rec().created_at = START - timedelta(seconds=60)
    env.s.add(PublicationDelivery(recommendation_id=env.rec_id, telegram_channel_id=CHANNEL,
                                  telegram_message_id=20, operation='CREATE', status='SENT', idempotency_key='fixture-create'))
    env.s.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize('market', ['Spot', 'Futures'])
async def test_point_ticks_keep_their_causal_print_on_activation_target_partial_and_stop(registry, monkeypatch, market):
    monkeypatch.setattr(alerts, 'spot_feed_enabled', lambda: False)  # exercise routing, not the independent production hold gate
    env = _Env(registry, 'LONG', S.PENDING, '100', '90', TP2, True, market=market)
    seed(env)
    await env.start()
    try:
        await send_print(env, market, 0, 102)
        assert env.types() == []
        activated = await send_print(env, market, 1, 99)
        target = await send_print(env, market, 2, 111)
        await send_print(env, market, 3, 111)  # repeated target, no second lifecycle event
        stop = await send_print(env, market, 4, 89)
        await send_print(env, market, 5, 88)  # closed, no second close
        rows = event_rows(env)
        assert [r.event_type for r in rows] == ['ACTIVATED', 'TP1_HIT', 'PARTIAL', 'FINAL_CLOSE']
        assert rows[-1].event_data['reason'] == 'SL_HIT' and env.rec().status == S.CLOSED
        for row, (seen, sequence) in zip(rows, [activated, target, target, stop], strict=True):
            assert row.event_data.get('venue_crossing') == {
                'status': 'OBSERVED', 'venue': 'BINANCE', 'market': market, 'symbol': 'BTCUSDT',
                'observed_at_utc': seen, 'agg_trade_id': sequence, 'source': 'LIVE_AGGTRADE',
            }, f'{market} worker dropped originating print for {row.event_type}: {row.event_data}'
            assert row.event_timestamp.replace(tzinfo=UTC) != datetime.fromisoformat(seen)
        body = assert_anchored_notice(env, rows[-1])
        assert 'عند الوقف' in body and 'النتيجة الكلية' in body and '-0.50%' in body
        assert 'أسعار الخروج بحسب حصة كل جزء مغلق' in body and 'الحجم المتبقي 0%' in body
        assert stop[0] not in body and 'وقت المكان' not in body and 'UTC' not in body
        assert len([d for d in notices(env) if 'تحقّق الهدف 1' in d.payload_json['text']]) == 1
    finally:
        await env.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('market', ['Spot', 'Futures'])
@pytest.mark.parametrize('shape,reason', [('missing', 'MISSING_POINT_EVIDENCE'), ('window', 'COLLAPSED_WINDOW')])
async def test_stop_missing_or_collapsed_proof_is_explicit_never_synthesized(registry, monkeypatch, market, shape, reason):
    monkeypatch.setattr(alerts, 'spot_feed_enabled', lambda: False)
    env = _Env(registry, 'LONG', S.ACTIVE, '100', '90', TP2, True, market=market)
    seed(env)
    await env.start()
    try:
        await send_print(env, market, 0, 89, missing=shape == 'missing', window=shape == 'window')
        (row,) = event_rows(env)
        assert row.event_type == 'FINAL_CLOSE' and row.event_data['reason'] == 'SL_HIT'
        crossing = row.event_data.get('venue_crossing')
        if reason == 'COLLAPSED_WINDOW':
            # Interval evidence from the venue window (reviewer HOLD
            # 2026-12-30); the exact print stays unproven and no
            # processing time is substituted. Timed aggTrades
            # recovery upgrades this to OBSERVED when recoverable.
            assert crossing['status'] == 'UNAVAILABLE'
            assert crossing['reason'] == 'COLLAPSED_WINDOW'
            assert crossing['window_start_utc'] < crossing['window_end_utc']
            assert 'observed_at_utc' not in crossing
        else:
            assert crossing == {'status': 'UNAVAILABLE', 'reason': reason}
        body = assert_anchored_notice(env, row)
        assert 'عند الوقف' in body and 'لا يثبت تنفيذ صفقة' in body
        assert 'وقت المكان' not in body and 'aggTrade' not in body and '2026-12-16T' not in body
    finally:
        await env.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('market', ['Spot', 'Futures'])
async def test_ordered_replay_point_is_retained_but_not_labeled_live(registry, monkeypatch, market):
    monkeypatch.setattr(alerts, 'spot_feed_enabled', lambda: False)
    env = _Env(registry, 'LONG', S.ACTIVE, '100', '90', TP2, True, market=market)
    seed(env)
    await env.start()
    try:
        seen, sequence = await send_print(env, market, 0, 89, replay=True)
        row, = event_rows(env)
        crossing = row.event_data['venue_crossing']
        assert crossing['observed_at_utc'] == seen and crossing['agg_trade_id'] == sequence
        assert crossing['source'] == 'ORDERED_REPLAY_AGGTRADE'
        body = assert_anchored_notice(env, row)
        assert 'سُجّل بمراجعة تاريخية' in body and seen not in body
    finally:
        await env.stop()


def test_existing_card_displays_legacy_time_as_persistence_only_and_preserves_verified_archive_owner():
    event = SimpleNamespace(event_type='FINAL_CLOSE', event_timestamp=START, event_data={'mode':'AUTO', 'reason':'SL_HIT'})
    card = _build_clean_timeline(SimpleNamespace(events=[event]))
    assert 'وقت العبور غير مثبت · وقت الحفظ `14:35 UTC`' in card
    assert 'وقت المكان' not in card
    archived = SimpleNamespace(event_type='FINAL_CLOSE', event_timestamp=START, event_data={'mode':'HISTORICAL_REPLAY', 'reason':'SL_HIT'})
    archive_card = _build_clean_timeline(SimpleNamespace(events=[archived]))
    assert '14:35 UTC' in archive_card and 'وقت الحفظ' not in archive_card
