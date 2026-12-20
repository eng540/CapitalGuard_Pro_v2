from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select

from capitalguard.application.services import channel_audit_service as audit
from capitalguard.application.services.channel_audit_public_reader import PublicChannelSnapshot, PublicPostSnapshot
from capitalguard.application.services.historical_reputation_service import HistoricalReputationService
from capitalguard.application.services.historical_signal_query_service import HistoricalSignalQueryService
from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.application.services.historical_trust_release_service import HistoricalTrustReleaseService
from capitalguard.application.services.portfolio_builder_service import PortfolioBuilderService
from capitalguard.application.services.private_ledger_export import read_private_ledger
from capitalguard.application.services.simulation_completion_service import SimulationCompletionService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import (
    ChannelCatalog, HistoricalSignal, HistoricalSignalEvidence, HistoricalSignalEvent, PublicationDelivery,
    Recommendation, User, UserTrade, UserTradeStatusEnum,
)
from tests.test_channel_audit_engines import AT, RAW, SOURCE, PriceFixture, fixture_reader, isolated  # noqa: F401
from tests.test_q10_descriptive_divergence_20261215 import _eligible_signal


@pytest_asyncio.fixture
async def actual_preview(isolated):
    def source_channel(source, *, on_progress, limits=None):
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), (PublicPostSnapshot(15, AT, RAW, False, False),), 1, False)

    async def run():
        with isolated() as s:
            audit_id = audit.reserve_public_audit(s, actor_id=1, source=SOURCE).id
        await audit.execute_public_audit(audit_id, sessions=isolated, read_source=source_channel,
                                        extractor=fixture_reader, provider=PriceFixture())
        with isolated() as s:
            assert audit.public_audit_status(s, actor_id=1, audit_id=audit_id)["report"]["fully_replayed"] == 1
            row = s.scalar(select(HistoricalSignal).join(HistoricalSignal.evidence).where(
                HistoricalSignalEvidence.source_kind == audit.PUBLIC_PREVIEW_SOURCE))
            assert row is not None and row.channel_catalog_id is None and row.analyst_id is None
            verified = list(s.scalars(select(HistoricalSignalEvent.event_type).where(
                HistoricalSignalEvent.signal_id == row.id, HistoricalSignalEvent.replay_status == "VERIFIED")))
            assert {"ACTIVATED", "TP1"} <= set(verified)
            return row.id, row.public_ref
    return run


@pytest.mark.asyncio
async def test_reputation_quality_and_ranking_readiness_ignore_a_completed_public_preview(isolated, actual_preview):
    with isolated() as s:
        control = _eligible_signal(s)
        assert control.eligible_for_ranking
        before = HistoricalReputationService.summarize(s)
        quality = HistoricalReputationService.quality_report(s)
        readiness = HistoricalTrustReleaseService.evaluate(s)
        assert before.total_signals == before.rank_eligible_signals == before.winning_signals == 1
        assert quality.verified_replay_events and readiness.sample_size == 1
    preview_id, _ = await actual_preview()
    with isolated() as s:
        assert not HistoricalSignalService().refresh_ranking_eligibility(s, preview_id)
        after = {
            "stats": HistoricalReputationService.summarize(s),
            "quality": HistoricalReputationService.quality_report(s),
            "ranking_readiness": HistoricalTrustReleaseService.evaluate(s),
        }
        assert after == {"stats": before, "quality": quality, "ranking_readiness": readiness}


@pytest.mark.asyncio
async def test_wallet_ledger_and_publication_ignore_a_completed_public_preview(isolated, actual_preview, monkeypatch):
    from capitalguard.config import settings
    from capitalguard.interfaces.api.routers import webapp

    with isolated() as s:
        s.get(User, 1).user_type = UserType.ANALYST
        s.get(User, 1).is_active = s.get(User, 2).is_active = True
        rec = Recommendation(public_ref="REC-FIXTURE-PUBLISHED", analyst_id=1, asset="ETHUSDT", side="LONG",
                             entry=100, stop_loss=90, targets=[{"price":"110", "close_percent":100}])
        position = UserTrade(public_ref="TRADE-FIXTURE-WALLET", user_id=2, asset="ETHUSDT", side="LONG", entry=100,
            stop_loss=90, targets=[{"price":"110", "close_percent":100}], tracking_kind="PERSONAL", status=UserTradeStatusEnum.CLOSED,
            activated_at=datetime.now(timezone.utc), closed_at=datetime.now(timezone.utc), close_price=Decimal("110"), pnl_percentage=Decimal("10"))
        s.add_all([rec, position])
        s.flush()
        s.add(PublicationDelivery(recommendation_id=rec.id, telegram_channel_id=-100321, idempotency_key="public-preview-test-control"))
        normal_history = _eligible_signal(s)
        HistoricalSignalService().record_trader_follow(s, signal_id=normal_history.id, trader_user_id=2, dedup_key="normal-wallet-follow")
        s.flush()
        control_id, control_ref = normal_history.id, rec.public_ref
    with isolated() as s:
        baseline = read_private_ledger(s, 222)
        assert baseline["row_count"] == baseline["outcome"]["denominator"] == 1
        assert [row.id for row in HistoricalSignalQueryService().search(s, trader_user_id=2)] == [control_id]
    _, preview_ref = await actual_preview()
    monkeypatch.setattr(settings, "API_KEY", "fixture-channel-audit-key")
    request = SimpleNamespace(headers={"authorization": "Bearer fixture-channel-audit-key"})
    with isolated() as s:
        monkeypatch.setattr(webapp, "session_scope", lambda: nullcontext(s))
        route = webapp.get_analyst_recommendation_publication.__wrapped__
        successful = route(control_ref, 111, request)
        assert successful["public_ref"] == control_ref and successful["publication"]["channels"][0]["state"] == "QUEUED"
        with pytest.raises(HTTPException) as blocked:
            route(preview_ref, 111, request)
        assert blocked.value.status_code == 404
        assert len(list(s.scalars(select(PublicationDelivery)))) == 1
        after = read_private_ledger(s, 222)
        assert {k:v for k,v in after.items() if k != "as_of_utc"} == {k:v for k,v in baseline.items() if k != "as_of_utc"}
        assert [row.id for row in HistoricalSignalQueryService().search(s, trader_user_id=2)] == [control_id]


@pytest.mark.asyncio
async def test_portfolio_builder_does_not_pass_public_preview_to_wallet_writer(isolated, actual_preview, monkeypatch):
    from capitalguard.interfaces.telegram import portfolio_builder, helpers

    preview_id, _ = await actual_preview()
    with isolated() as s:
        normal = _eligible_signal(s)
        catalog = ChannelCatalog(telegram_channel_id=-100321, channel_code="TEST-ALLOWED", title="test", is_active=True)
        s.add(catalog)
        s.flush()
        normal.channel_catalog_id = catalog.id
        s.flush()
        svc = PortfolioBuilderService()
        assert [x["signal_id"] for x in svc.list_signals(s, catalog)] == [normal.id]
        writer = AsyncMock(return_value={"success": True, "trade_id": 43})
        monkeypatch.setattr(helpers, "get_service", lambda *_args: SimpleNamespace(create_watch_from_review_async=writer))

        async def choose(signal_id):
            cb = SimpleNamespace(data=f"{portfolio_builder.CALLBACK_PREFIX}:add:{signal_id}", answer=AsyncMock(),
                                 edit_message_reply_markup=AsyncMock())
            handler = portfolio_builder.portfolio_builder_callback.__wrapped__.__wrapped__
            await handler(SimpleNamespace(callback_query=cb), None, db_session=s, db_user=s.get(User, 2))
            return cb

        ordinary = await choose(normal.id)
        writer.assert_awaited_once()
        ordinary.edit_message_reply_markup.assert_awaited_once()
        outside_scope = await choose(preview_id)
        writer.assert_awaited_once()
        outside_scope.edit_message_reply_markup.assert_not_called()
        outside_scope.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_public_preview_cannot_enter_the_background_completion_pool(isolated, actual_preview):
    preview_id, _ = await actual_preview()
    with isolated() as s:
        # Model an open scenario without inventing a second audit engine. The real
        # full replay already proved the row's source; this isolated fixture removes
        # only its terminal event, mimicking a public replay still missing closure.
        for item in list(s.scalars(select(HistoricalSignalEvent).where(
                HistoricalSignalEvent.signal_id == preview_id, HistoricalSignalEvent.event_type == "TP1"))):
            s.delete(item)
        service = HistoricalSignalService()
        evidence = service.ingest_evidence(s, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=AT, raw_text="ordinary control")
        ordinary = service.create_signal(s, evidence_id=evidence.id, decision_timestamp=AT, asset="BTCUSDT",
            side="LONG", market="Spot", entry=100, stop_loss=90, targets=[{"price":"110","close_percent":100}])
        s.flush()
        completion = SimulationCompletionService()
        picked, unproven, _ = completion.open_signals(s, cap=2)
        assert [row[0].id for row in picked] == [ordinary.id]
        assert preview_id not in unproven
        refused = completion.complete_one(s, signal_id=preview_id, now=AT)
        assert refused == {"signal_id": preview_id, "status": "MISSING", "new_events": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("preview_first", [False, True], ids=["ordinary-first", "preview-first"])
@pytest.mark.parametrize("channel_id", [-100321, None], ids=["canonical-telegram-key", "content-key"])
async def test_same_post_keeps_ordinary_and_preview_dedupe_namespaces_separate(
    isolated, actual_preview, preview_first, channel_id,
):
    source_uri = f"{SOURCE.canonical_url}/15"
    if preview_first:
        preview_id, _ = await actual_preview()
    with isolated() as s:
        service = HistoricalSignalService()
        coords = dict(telegram_channel_id=channel_id, telegram_message_id=15, source_uri=source_uri)
        kwargs = dict(source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=AT, raw_text=RAW, **coords)
        ordinary = service.ingest_evidence(s, **kwargs)
        assert service.ingest_evidence(s, **kwargs).id == ordinary.id
        signal = service.create_signal(s, evidence_id=ordinary.id, decision_timestamp=AT, asset="BTCUSDT",
            side="LONG", market="Spot", entry=100, stop_loss=90, targets=[{"price": "110", "close_percent": 100}])
        ordinary_id, signal_id = ordinary.id, signal.id
    if not preview_first:
        preview_id, _ = await actual_preview()
    with isolated() as s:
        ordinary = s.get(HistoricalSignalEvidence, ordinary_id)
        preview = s.get(HistoricalSignal, preview_id).evidence
        assert (preview.telegram_message_id, preview.raw_text, preview.source_uri, preview.content_hash) == (
            ordinary.telegram_message_id, ordinary.raw_text, ordinary.source_uri, ordinary.content_hash,
        )
        assert preview.id != ordinary.id
        assert preview.telegram_channel_id is None
        assert preview.dedup_key.startswith(f"public-preview:batch:{preview.batch_id}:receipt:")
        assert ordinary.dedup_key.startswith(f"telegram:{channel_id}:15:" if channel_id else "content:")
        assert [row.id for row in HistoricalSignalQueryService().search(s)] == [signal_id]
        assert HistoricalReputationService.summarize(s).total_signals == 1
        assert HistoricalReputationService.quality_report(s).total_signals == 1
