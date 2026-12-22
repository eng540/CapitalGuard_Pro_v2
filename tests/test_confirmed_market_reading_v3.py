"""Offline acceptance on disposable synthetic Telegram receipts, not live acceptance."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import os
import socket
import uuid

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import scoped_session, sessionmaker
from telegram.ext import JobQueue

from capitalguard.application.services.frictionless_ingestion_service import FrictionlessIngestionService
from capitalguard.application.services.historical_forwarding_service import ForwardedMessageInput
from capitalguard.application.services import historical_market_replay_service as replay
from capitalguard.infrastructure.db import uow
from capitalguard.infrastructure.db.models import (
    HistoricalForwardReceipt, HistoricalMessageRevision, HistoricalRecommendationDraft,
    HistoricalReplayRun, HistoricalSignalEvidence, HistoricalSignalMaterialization,
)
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.infrastructure.market import historical_ohlcv_provider as provider_mod
from capitalguard.interfaces.api.routers import preview_values as web
from capitalguard.interfaces.telegram import historical_forwarding_handler as direct, text_signal_handler as bot

ACTOR = 715001
CHANNEL = -1008888812345
POST_ID = 432
ORIGINAL = '  ETHUSDT  Fixture for a short trade.\n  Original numbers withheld.  \n'


class FixtureOHLCV:
    def __init__(self, **kwargs):
        pass

    def fetch(self, *, asset, market, interval, start, end, limit):
        assert asset == 'ETHUSDT' and market.lower() == 'futures' and interval == '1m'
        base = start.replace(second=0, microsecond=0)
        terms = [('101', '103', '100', '102'), ('102', '103', '97', '99'),
                 ('99', '101', '93', '95'), ('95', '97', '89', '92')]
        candles = []
        for i in range(int((end - base).total_seconds() / 60) + 1):
            o, h, low, close = map(Decimal, terms[min(i, len(terms) - 1)])
            candles.append(replay.MarketCandle(asset=asset, market=market, open_time=base + timedelta(minutes=i),
                open=o, high=h, low=low, close=close, volume=Decimal(1), data_source='BINANCE_FUTURES'))
        return candles, 'https://fixture.invalid/history'


@pytest.fixture
def isolate(tmp_path, monkeypatch):
    # Own connections, including the Web and asynchronous finalizer thread.
    pg_url = os.getenv('CG_TEST_PG_CORRECTION_URL')
    admin = create_engine(pg_url) if pg_url else None
    schema = 'cg_correction_' + uuid.uuid4().hex
    if admin is not None:
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA {schema}'))
        engine = create_engine(pg_url, connect_args={'options': f'-csearch_path={schema}'})
    else:
        engine = create_engine(f'sqlite:///{tmp_path / "corrections.db"}')
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    registry = scoped_session(factory, scopefunc=uow._session_scope_key)
    monkeypatch.setattr(uow, 'SessionScoped', registry)
    monkeypatch.setattr(uow, '_session_factory', factory)
    monkeypatch.setattr(provider_mod, 'BinanceHistoricalOhlcvProvider', FixtureOHLCV)
    if admin is None:
        monkeypatch.setattr(socket.socket, 'connect', lambda *_: pytest.fail('No live network in this test'))
    reader = AsyncMock(side_effect=AssertionError('Confirmation must not call any AI reader'))
    monkeypatch.setattr(direct, 'route_text_ai_first_verified', reader)
    monkeypatch.setattr(direct, 'route_text_single_truth', reader)
    yield reader
    registry.remove()
    engine.dispose()
    if admin is not None:
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA {schema} CASCADE'))
        admin.dispose()


async def open_source():
    pub = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=11)
    with uow.session_scope() as session:
        user = UserRepository(session).find_or_create(telegram_id=ACTOR, first_name='Fixture', is_active=True)
        user_id = user.id
        batch, receipt, fresh = FrictionlessIngestionService().stage_owned_direct_intake(session, message=ForwardedMessageInput(
            receiver_chat_id=ACTOR, receiver_message_id=602, forwarding_user_id=user.id,
            source_chat_id=CHANNEL, source_message_id=POST_ID, source_origin_type='CHANNEL', source_message_timestamp=pub,
            raw_text=ORIGINAL, metadata={'intake_mode': 'DIRECT_AUTO', 'source_title': 'Fixture channel'}))
        assert fresh and receipt.validation_status == 'STAGED' and receipt.raw_text == ORIGINAL
        reading = {'asset': 'ETHUSDT', 'side': 'SHORT', 'entry': '100.5', 'stop_loss': '111.25',
                   'targets': [{'price': '98.4', 'close_percent': 30}, {'price': '94.3', 'close_percent': 50},
                               {'price': '90.2', 'close_percent': 20}]}
        batch.metadata_json = {**batch.metadata_json, 'edit_offer': {'review_only': True, 'receipt_id': receipt.id,
            'source_message_id': POST_ID, 'published_at': pub.isoformat(), 'reading': reading,
            'channel': {'id': CHANNEL, 'title': 'Fixture channel', 'message_id': POST_ID}, 'missing_fields': ['market']}}
        receipt.metadata_json = {**receipt.metadata_json, 'ai_routing': {'mode': 'AI_FIRST', 'needs_review': True,
            'final_reading': reading}}
        ids = user_id, batch.id, receipt.id
    return ids


async def editor_state(ids):
    actor = NS(id=ACTOR, first_name='Fixture', username=None)
    outbound = NS(send_message=AsyncMock(return_value=NS(message_id=501)),
                  edit_message_text=AsyncMock(return_value=True), delete_message=AsyncMock(return_value=True))
    app = NS(bot=outbound, job_queue=JobQueue(), bot_data={})
    ctx = NS(bot=outbound, application=app, job_queue=app.job_queue, user_data={})
    msg = NS(chat_id=ACTOR, chat=NS(type='private'), message_id=600, reply_text=AsyncMock(return_value=NS(message_id=601)),
             reply_html=AsyncMock(return_value=NS(message_id=601)), from_user=actor)
    q = NS(from_user=actor, message=msg, answer=AsyncMock(), edit_message_text=AsyncMock())
    update = NS(callback_query=q, effective_chat=NS(id=ACTOR), effective_user=actor)
    with uow.session_scope() as session:
        await direct._edit_press(q, ctx, session, UserRepository(session).find_by_telegram_id(ACTOR), ids[1])
    preview = ctx.user_data[bot.PREVIEW_KEY]
    assert preview['original_source']['receipt_id'] == ids[2]
    return ctx, update, q, preview


def _snapshot_original(session, receipt_id):
    r = session.get(HistoricalForwardReceipt, receipt_id)
    v = session.scalar(select(HistoricalMessageRevision).where(HistoricalMessageRevision.receipt_id == receipt_id))
    return (r.raw_text.encode(), r.source_chat_id, r.source_message_id, r.source_message_timestamp, r.content_hash,
            v.id, v.raw_text.encode(), v.source_timestamp, v.content_hash, r.metadata_json['ai_routing'])


@pytest.mark.asyncio
@pytest.mark.parametrize('surface', ['bot', 'web'])
async def test_exact_original_and_real_correction_replay(isolate, surface):
    ids = await open_source()
    existing_evidence = None
    if surface == 'web':
        from capitalguard.application.services.historical_evidence_ingestion_service import HistoricalEvidenceIngestionService
        with uow.session_scope() as session:
            evidence = HistoricalEvidenceIngestionService().ingest_automatic_forward_receipt(
                session, batch_id=ids[1], receipt=session.get(HistoricalForwardReceipt, ids[2]),
                policy_version='SYNTHETIC_BASELINE')
            existing_evidence = (evidence.id, evidence.content_hash, evidence.metadata_json)
    ctx, update, q, preview = await editor_state(ids)
    with uow.session_scope() as session:
        before = _snapshot_original(session, ids[2])
    if surface == 'bot':
        preview['market'] = 'Futures'
        with uow.session_scope() as session:
            await bot._handoff_to_historical(update, ctx, session, UserRepository(session).find_by_telegram_id(ACTOR), preview)
        assert any('بدأت المحاكاة' in call.args[0] for call in q.edit_message_text.await_args_list if call.args)
    else:
        response = await web._confirm_correction(ctx.application, ACTOR, ctx.user_data, preview, {'market': 'Futures'})
        assert response.status_code == 200 and b'"simulation":true' in response.body
    assert bot.PREVIEW_KEY not in ctx.user_data
    [job] = ctx.job_queue.jobs()
    key = job.data['correction_request_id']
    assert job.data['correction_receipt_id'] == ids[2] and job.data['batch_id'] == ids[1] and key
    with uow.session_scope() as session:
        draft = session.scalar(select(HistoricalRecommendationDraft).where(HistoricalRecommendationDraft.correction_request_id == key))
        assert draft.revision_id == before[5] and draft.evidence_chain_json['original_source']['receipt_id'] == ids[2]
        assert draft.evidence_chain_json['semantic_materialization']['market_resolution'] == {'value': 'FUTURES', 'source': 'USER_CONFIRMED'}
        assert _snapshot_original(session, ids[2]) == before
    job_ctx = NS(job=job, bot=ctx.bot, application=ctx.application, user_data=ctx.user_data)
    await job.callback(job_ctx)
    await job.callback(job_ctx)  # route redelivery resolves the same immutable approval, not a second replay
    job.schedule_removal()
    with uow.session_scope() as session:
        draft = session.get(HistoricalRecommendationDraft, draft.id)
        assert session.scalar(select(func.count()).select_from(HistoricalForwardReceipt)) == 1
        assert session.scalar(select(func.count()).select_from(HistoricalMessageRevision)) == 1
        assert _snapshot_original(session, ids[2]) == before
        bridge = session.scalar(select(HistoricalSignalMaterialization).where(HistoricalSignalMaterialization.draft_id == draft.id))
        evidence = session.get(HistoricalSignalEvidence, bridge.evidence_id)
        assert evidence.raw_text.encode() == before[0] and evidence.telegram_channel_id == CHANNEL
        assert evidence.telegram_message_id == POST_ID and evidence.message_timestamp == before[3]
        if existing_evidence is not None:
            assert (evidence.id, evidence.content_hash, evidence.metadata_json) == existing_evidence
        [run] = session.scalars(select(HistoricalReplayRun)).all()
        assert run.materialization_id == bridge.id and run.status == 'COMPLETED'
        assert bridge.signal.market == 'FUTURES' and [t['close_percent'] for t in bridge.signal.targets] == [30, 50, 20]
        result = draft.evidence_chain_json['replay_item']['measurement']['result_contract']
        assert result['market_basis'] == 'USER_CONFIRMED' and result['denominator'] == 1
    sent = [str(c.kwargs.get('text', '')) for c in (*ctx.bot.edit_message_text.await_args_list, *ctx.bot.send_message.await_args_list)]
    assert any('جارٍ تجهيز المحاكاة بالقيم المصححة بتأكيدك' in t for t in sent)
    isolate.assert_not_awaited()


@pytest.mark.asyncio
async def test_refused_binding_keeps_latest_draft_and_does_not_queue(isolate):
    ids = await open_source()
    ctx, update, q, preview = await editor_state(ids)
    preview['market'] = 'Futures'
    preview['original_source'] = {**preview['original_source'], 'text_sha256': '0' * 64}
    with uow.session_scope() as session:
        await bot._handoff_to_historical(update, ctx, session, UserRepository(session).find_by_telegram_id(ACTOR), preview)
        assert not session.scalar(select(HistoricalRecommendationDraft.id).where(HistoricalRecommendationDraft.correction_request_id != ''))
    assert ctx.user_data[bot.PREVIEW_KEY]['market'] == 'Futures'
    assert not ctx.job_queue.jobs()
    assert not any('بدأت المحاكاة' in call.args[0] for call in q.edit_message_text.await_args_list if call.args)
    isolate.assert_not_awaited()


@pytest.mark.asyncio
async def test_queue_failure_is_not_a_start_and_does_not_clear_draft(isolate):
    ids = await open_source()
    ctx, update, q, preview = await editor_state(ids)
    preview['market'] = 'Futures'

    def enqueue_failure(*args, **kwargs):
        raise RuntimeError('Synthetic queue outage')

    ctx.job_queue = NS(run_once=enqueue_failure, jobs=lambda: (), get_jobs_by_name=lambda name: ())
    with uow.session_scope() as session:
        await bot._handoff_to_historical(update, ctx, session, UserRepository(session).find_by_telegram_id(ACTOR), preview)
    assert bot.get_preview(ctx) is preview and not ctx.job_queue.jobs()
    assert not any('بدأت المحاكاة' in call.args[0] for call in q.edit_message_text.await_args_list if call.args)
    assert not any('جارٍ تجهيز المحاكاة' in str(call.kwargs.get('text', '')) for call in ctx.bot.send_message.await_args_list)
    isolate.assert_not_awaited()
