import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services import channel_audit_service as audit
from capitalguard.application.services.channel_audit_public_reader import PublicChannelSnapshot, PublicPostSnapshot
from capitalguard.application.services.channel_audit_scope import PUBLIC_PREVIEW_BATCH_STATUS, PUBLIC_PREVIEW_SOURCE, PublicChannelSource
from capitalguard.application.services.historical_ai_routing import NO_LOCAL
from capitalguard.application.services.historical_ai_shadow import gate_ai_decision, live_record, read_verified_historical_text
from capitalguard.application.services.historical_market_replay_service import MarketCandle
from capitalguard.application.services.historical_web_intake_service import HistoricalWebIntakeError, HistoricalWebIntakeService
from capitalguard.infrastructure.db.models import (
    Base, HistoricalImportBatch, HistoricalReplayRun, HistoricalSignal, HistoricalSignalEvidence,
    HistoricalSignalMaterialization, Recommendation, User, UserTrade,
)


AT = datetime(2024, 4, 3, 12, tzinfo=timezone.utc)
SOURCE = PublicChannelSource.from_input("https://t.me/arabic_test")
RAW = "شراء BTCUSDT SPOT\nدخول: 100\nوقف: 90\nهدف: 110"


@pytest.fixture
def isolated(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    @contextmanager
    def sessions():
        with factory.begin() as session:
            yield session
    with sessions() as session:
        session.add_all([User(id=1, telegram_user_id=111), User(id=2, telegram_user_id=222)])
    return sessions


class PriceFixture:
    """Provider fixture uses a non-exchange name to test the neutral source contract."""
    calls = 0

    def fetch(self, **_kwargs):
        self.calls += 1
        return [MarketCandle("BTCUSDT", "Spot", AT + timedelta(minutes=i), Decimal("100"), Decimal("111"),
                             Decimal("98"), Decimal("110"), Decimal("1"), "CORE_FIXTURE_PRICE") for i in range(1441)], "fixture"


async def fixture_reader(text, _actor):
    assert text == RAW

    async def declared_output(_text):
        return {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG", "entry": 100,
            "stop_loss": 90, "targets": [{"price": 110, "close_percent": 100}]}}

    decision, unread = await read_verified_historical_text(NO_LOCAL, text, declared_output, deadline_seconds=5)
    assert unread == []
    decision, contract = gate_ai_decision(decision, text, NO_LOCAL)
    return decision, live_record(decision, text, NO_LOCAL, None, contract)


@pytest.mark.asyncio
async def test_existing_importer_ai_gate_materialization_and_g6_are_used_with_private_receipts(isolated, monkeypatch):
    monkeypatch.setenv("HISTORICAL_REQUIRE_AI_READING", "1")
    provider = PriceFixture()
    phases = []
    with isolated() as session:
        batch = audit.reserve_public_audit(session, actor_id=1, source=SOURCE)
        key = batch.id
        assert batch.status == PUBLIC_PREVIEW_BATCH_STATUS
        with pytest.raises(audit.ChannelAuditBusy):
            audit.reserve_public_audit(session, actor_id=1, source=SOURCE)

    def snapshot(source, *, on_progress):
        on_progress(1, 4)
        with isolated() as session:
            current = audit.public_audit_status(session, actor_id=1, audit_id=key)
            phases.append((current["phase"], current["observed"]))
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), (
            PublicPostSnapshot(14, AT, RAW, False, False),
            PublicPostSnapshot(13, AT, "تحليل عام بلا مستويات", False, False),
            PublicPostSnapshot(12, AT, None, True, False),
            PublicPostSnapshot(11, None, None, False, False),
        ), 1, False)

    async def extractor(body, actor):
        with isolated() as session:
            current = audit.public_audit_status(session, actor_id=actor, audit_id=key)
            phases.append((current["phase"], current["report"]["pending"]))
        return await fixture_reader(body, actor)

    await audit.execute_public_audit(key, sessions=isolated, read_source=snapshot, extractor=extractor, provider=provider)
    assert phases == [("READING", 4), ("PROCESSING", 4)]
    assert provider.calls == 1
    with isolated() as session:
        batch = session.get(HistoricalImportBatch, key)
        assert batch.status == PUBLIC_PREVIEW_BATCH_STATUS
        # Compare both status lookups at the same instant without ignoring age_seconds.
        status_now = batch.created_at + timedelta(seconds=42)
        monkeypatch.setattr(audit, "_now", lambda: status_now)
        saved = audit.public_audit_status(session, actor_id=1, audit_id=key)
        assert saved["phase"] == "FINISHED" and saved["kind"] == PUBLIC_PREVIEW_SOURCE
        assert saved["age_seconds"] == 42
        report = saved["report"]
        assert {key: report[key] for key in ["observed", "excluded", "denominator", "non_auditable", "fully_replayed", "pending"]} == {
            "observed": 4, "excluded": 1, "denominator": 3, "non_auditable": 2, "fully_replayed": 1, "pending": 0,
        }
        assert report["sample_outcomes"] is None
        assert report["coverage"] == {"numerator": 1, "denominator": 3}
        assert saved["price_sources"][0]["name"] == "CORE_FIXTURE_PRICE"
        assert saved["price_sources"][0]["status"] == "UNVERIFIABLE"
        assert saved["price_sources"][0]["as_of"]
        assert saved["items"][0]["reason"] == "REPLAY_MEASURED"  # no item outcome under the sample gate
        signal = session.scalars(select(HistoricalSignal)).one()
        evidence = session.scalars(select(HistoricalSignalEvidence)).one()
        run = session.scalars(select(HistoricalReplayRun)).one()
        bridge = session.scalars(select(HistoricalSignalMaterialization)).one()
        assert run.signal_id == signal.id and run.materialization_id == bridge.id
        assert signal.eligible_for_ranking is False and signal.trust_tier == "UNVERIFIED"
        assert evidence.source_kind == PUBLIC_PREVIEW_SOURCE and evidence.ownership_proof_type is None
        assert evidence.telegram_channel_id is None and bridge.provenance_json["decision_time_source"] == "PUBLIC_PREVIEW_PUBLISH_LABEL"
        assert session.scalars(select(Recommendation)).first() is None
        assert session.scalars(select(UserTrade)).first() is None
        assert HistoricalWebIntakeService().list_batches(session, requested_by_user_id=1)["batches"] == []
        with pytest.raises(HistoricalWebIntakeError):
            HistoricalWebIntakeService().get_batch(session, batch_id=key, requested_by_user_id=1)
        assert audit.public_audit_status(session, actor_id=2) is None
        with pytest.raises(audit.ChannelAuditNotFound):
            audit.public_audit_status(session, actor_id=2, audit_id=key)
        assert audit.list_owned_audit_forwards(session, actor_id=1) == []
        with pytest.raises(audit.ChannelAuditNotFound):
            audit.read_owned_forward_audit(session, actor_id=1, receipt_id=1)
        assert audit.public_audit_status(session, actor_id=1) == saved


@pytest.mark.asyncio
async def test_partial_source_and_unavailable_ai_leave_observed_posts_in_denominator(isolated):
    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id

    def snapshot(source, *, on_progress):
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), (PublicPostSnapshot(19, AT, RAW, False, False),),
                                     1, False, "SOURCE_RATE_LIMITED")

    async def extractor(_text, _actor):
        return None, None

    await audit.execute_public_audit(key, sessions=isolated, read_source=snapshot, extractor=extractor)
    with isolated() as session:
        saved = audit.public_audit_status(session, actor_id=1, audit_id=key)
        assert saved["phase"] == "SOURCE_INCOMPLETE" and saved["failure"] == "SOURCE_RATE_LIMITED"
        assert saved["report"]["non_auditable_reasons"] == {"EXTRACTION_UNAVAILABLE": 1}
        assert saved["report"]["coverage"] == {"numerator": 0, "denominator": 1}
        assert saved["report"]["sample_outcomes"] is None
        assert session.scalars(select(HistoricalReplayRun)).first() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["SOURCE_TIMEOUT", None])
async def test_zero_observed_is_terminal_with_reason_and_never_runs_extraction(isolated, failure):
    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id

    def read_empty(source, *, on_progress):
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), (), 0, False, failure)

    async def must_not_extract(*_args):
        pytest.fail("an unavailable source did not yield an auditable post")

    await audit.execute_public_audit(key, sessions=isolated, read_source=read_empty, extractor=must_not_extract)
    with isolated() as session:
        saved = audit.public_audit_status(session, actor_id=1, audit_id=key)
        assert saved["phase"] == "SOURCE_INCOMPLETE"
        assert saved["failure"] == (failure or "SOURCE_NO_VISIBLE_POSTS")
        assert not saved["scope_complete"] and saved["observed"] == saved["pages"] == 0
        assert saved["scope_start"] is None and saved["scope_end"] is None
        assert saved["report"]["denominator"] == 0 and saved["report"]["sample_outcomes"] is None
        assert not audit._receipt_rows(session, key)
        assert audit.list_unreleased_public_audits(session) == []


def test_web_import_cannot_self_declare_public_preview(isolated):
    with isolated() as session:
        with pytest.raises(HistoricalWebIntakeError):
            HistoricalWebIntakeService().create_batch(session, requested_by_user_id=1, source_kind=PUBLIC_PREVIEW_SOURCE,
                 input_mode="PASTE", items=[{"raw_text": RAW}])
        assert session.scalars(select(HistoricalImportBatch)).first() is None


@pytest.mark.asyncio
async def test_two_worker_slots_stay_reserved_after_twenty_minutes_until_work_finishes(isolated, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    active_actors = set()
    clock = [datetime.now(timezone.utc)]
    monkeypatch.setattr(audit, "_now", lambda: clock[0])

    def snapshot(source, *, on_progress):
        return PublicChannelSnapshot(source, clock[0], (PublicPostSnapshot(21, AT, RAW, False, False),), 1, False)

    async def extractor(_text, actor):
        active_actors.add(actor)
        if len(active_actors) == 2:
            started.set()
        await release.wait()
        return None, None

    with isolated() as session:
        session.add(User(id=3, telegram_user_id=333))
        ids = [audit.reserve_public_audit(session, actor_id=actor, source=SOURCE).id for actor in (1, 2)]
    jobs = [asyncio.create_task(audit.execute_public_audit(job_id, sessions=isolated, read_source=snapshot,
                                                        extractor=extractor)) for job_id in ids]
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        clock[0] += timedelta(minutes=21)
        assert all(not task.done() for task in jobs)
        with isolated() as session, pytest.raises(audit.ChannelAuditBusy):
            audit.reserve_public_audit(session, actor_id=3, source=SOURCE)
        with isolated() as session:
            for actor, job_id in zip((1, 2), ids):
                status = audit.public_audit_status(session, actor_id=actor, audit_id=job_id)
                assert status["phase"] == "PROCESSING" and status["failure"] is None
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*jobs), timeout=5)
    with isolated() as session:
        assert audit.reserve_public_audit(session, actor_id=3, source=SOURCE).id not in ids
