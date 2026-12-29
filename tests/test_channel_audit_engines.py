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
from capitalguard.domain.coverage import CoverageStatus, HistoricalCoverage
from capitalguard.application.services.historical_web_intake_service import HistoricalWebIntakeError, HistoricalWebIntakeService
from capitalguard.infrastructure.db.models import (
    Base, HistoricalImportBatch, HistoricalReplayRun, HistoricalSignal, HistoricalSignalEvidence, HistoricalSignalEvent,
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
        # Entry fills on the first candle; the target needs a later one.
        return [MarketCandle("BTCUSDT", "Spot", AT + timedelta(minutes=i), Decimal("100"), Decimal("106" if i == 0 else "111"),
                             Decimal("98"), Decimal("105" if i == 0 else "110"), Decimal("1"),
                             "CORE_FIXTURE_PRICE") for i in range(1441)], "fixture"


async def fixture_reader(text, _actor, *, expected=RAW):
    assert text == expected

    async def declared_output(_text):
        # The reading carries the market it read (RAW declares SPOT): since
        # the 2026-12-29 adapter batch no template fills an absent market,
        # so a market-less fixture reading stays market-less and unreplayed.
        return {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG", "market": "SPOT",
            "entry": 100, "stop_loss": 90, "targets": [{"price": 110, "close_percent": 100}]}}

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

    def snapshot(source, *, on_progress, limits=None):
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

    def snapshot(source, *, on_progress, limits=None):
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

    def read_empty(source, *, on_progress, limits=None):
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

    def snapshot(source, *, on_progress, limits=None):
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


def test_summarize_names_coverage_denominator_and_calculated_separately():
    items = [
        {"state": "FULL_REPLAY", "reason": "CLOSED_TARGETS"},
        {"state": "NON_AUDITABLE", "reason": "NO_STATED_STOP_UNDEFINED_RISK"},
        {"state": "EXCLUDED", "reason": "UPDATE_OF_ORIGINAL"},
        {"state": "EXCLUDED", "reason": "SUCCESS_CLAIM"},
    ]
    report = audit._summarize(items, scope_complete=True)
    assert report["observed"] == 4 and report["coverage_denominator"] == 2
    assert report["calculated"] == 1 and report["denominator"] == 2
    assert report["sample_outcomes"] is None  # gate unchanged below 30


def test_interrupted_settles_pending_with_named_reason(monkeypatch):
    from types import SimpleNamespace
    receipt = SimpleNamespace(source_message_id=7, source_message_timestamp=AT, metadata_json={})
    monkeypatch.setattr(audit, "_receipt_rows", lambda session, batch_id: [receipt])
    audit._settle_interrupted(None, 1)
    item = receipt.metadata_json["channel_audit_item"]
    assert item["state"] == "NON_AUDITABLE" and item["reason"] == "AUDIT_INTERRUPTED"


def test_claim_links_only_on_explicit_reply_evidence(monkeypatch):
    from types import SimpleNamespace

    def row(message_id, at, text, item, reply_to=None):
        return SimpleNamespace(source_message_id=message_id, source_message_timestamp=at,
                               source_reply_to_message_id=reply_to,
                               raw_text=text, metadata_json={"channel_audit_item": item})

    original = row(1, AT, RAW, {"message_id": "1", "state": "FULL_REPLAY", "reason": "CLOSED_TARGETS",
                                "classification": "COMPLETE", "asset": "BTCUSDT", "side": "LONG",
                                "replay_activated_at": (AT + timedelta(minutes=30)).isoformat(),
                                "replay_target_hits": [{"index": 1, "at": (AT + timedelta(hours=1)).isoformat()}]})
    # Single matching candidate is not evidence of a relationship.
    unproven = row(2, AT + timedelta(hours=1), "BTCUSDT LONG target reached",
                   {"message_id": "2", "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
                    "classification": "SUCCESS_CLAIM"})
    # Explicit reply to the original, published after it: proven link.
    claim = row(3, AT + timedelta(hours=2), "BTCUSDT LONG target reached",
                {"message_id": "3", "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
                 "classification": "SUCCESS_CLAIM"}, reply_to=1)
    # Reply evidence but published before the original: no precedence, no link.
    early = row(4, AT - timedelta(hours=1), "BTCUSDT LONG target reached",
                {"message_id": "4", "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
                 "classification": "SUCCESS_CLAIM"}, reply_to=1)
    monkeypatch.setattr(audit, "_receipt_rows", lambda session, batch_id: [original, unproven, claim, early])
    audit._link_updates_and_claims(None, 1)
    linked = claim.metadata_json["channel_audit_item"]
    assert linked["linked_message_id"] == "1"
    assert linked["claim_vs_replay"] == "ORIGINAL_REPLAY_TP1_HIT"
    for row_ in (unproven, early):
        item = row_.metadata_json["channel_audit_item"]
        assert "linked_message_id" not in item
        assert item["claim_vs_replay"] == "ORIGINAL_NOT_VERIFIED"


def test_entry_zone_never_collapses_into_completed_replay(monkeypatch):
    from types import SimpleNamespace
    projection = {"status": "SUCCESS", "canonical": {"asset": "BTCUSDT", "side": "LONG", "entry": 100,
                  "entry_high": 110, "stop_loss": 90, "targets": [{"price": 130}]}}
    fake = SimpleNamespace(
        message_foundation=SimpleNamespace(record_receipt=lambda session, receipt: SimpleNamespace(id=1)),
        semantic_service=SimpleNamespace(materialize_revision=lambda session, revision_id: projection))
    monkeypatch.setattr(audit, "HistoricalWebIntakeService", lambda: fake)
    receipt = SimpleNamespace(source_message_id=9, raw_text="BTCUSDT LONG entry 100-110", metadata_json={})
    session = SimpleNamespace(flush=lambda: None)
    item = audit._replay_existing_engines(session, batch=None, receipt=receipt, record={})
    assert item["state"] == "NON_AUDITABLE"
    assert item["reason"] == "ENTRY_ZONE_EDGE_POLICY_NOT_PROVEN"
    assert item["entry_zone"] == {"first": "100", "middle": "105", "last": "110"}


def test_percent_candidate_explicit_only_and_basis_from_proved_fill():
    from types import SimpleNamespace
    explicit_text = "#BTCUSDT LONG SPOT\nEntry: 100\nSL: 90\nTarget price move: 10%"
    assert audit._percent_candidate_from_text(explicit_text) is not None
    # A bare percent does not state what it measures; never proven.
    assert audit._percent_candidate_from_text(
        "#BTCUSDT LONG SPOT\nEntry: 100\nSL: 90\nTP1: 10%") is None
    # Explicit beside bare proves neither: no candidate reaches basis/G6.
    assert audit._percent_candidate_from_text(
        explicit_text + "\nTP2: 20%") is None
    assert audit._percent_candidate_from_text(
        "#BTCUSDT LONG SPOT\nEntry: 100\nSL: 90\nTP1: 10%\nTarget: 20% profit") is None

    class FillProvider:
        def fetch_with_coverage(self, **kwargs):
            # G6 relative bound: proof window and limit are 1000, never 1440.
            assert kwargs["end"] - kwargs["start"] == timedelta(minutes=1000)
            assert kwargs["limit"] == 1000
            # Price sits above the written 100 first, then gaps open at 97:
            # the proved fill is the 97 open, never a 100 touch inside a
            # candle whose range also crosses the entry.
            shapes = [(Decimal("101"), Decimal("102"), Decimal("100.5"), Decimal("101")),
                      (Decimal("97"), Decimal("98"), Decimal("96"), Decimal("97.5"))]
            shapes += [(Decimal("107"), Decimal("108"), Decimal("106"), Decimal("107"))] * 998
            bars = [MarketCandle("BTCUSDT", "SPOT", AT + timedelta(minutes=i), o, h, lo, c,
                                 Decimal("1"), "CORE_FIXTURE_PRICE")
                    for i, (o, h, lo, c) in enumerate(shapes)]
            return bars, "fixture", HistoricalCoverage(
                requested_start=kwargs["start"], requested_end=kwargs["end"],
                actual_start=bars[0].open_time, actual_end=bars[-1].open_time + timedelta(minutes=1),
                expected_candles=1000, actual_candles=1000, coverage_ratio=1.0,
                status=CoverageStatus.FULL)

    receipt = SimpleNamespace(metadata_json={}, raw_text=explicit_text)
    basis, reuse = audit._prove_percent_basis(receipt, FillProvider(), AT)
    # Written entry 100 filled at 97: 10% proves 106.7, never 110.
    assert basis is not None and basis["entry_price"] == "97"
    assert basis["effective_target"] == "106.7" and reuse is not None
    assert receipt.metadata_json["target_observation_terms"]["entry"] == "100"


def test_public_reader_reply_reaches_snapshot():
    from capitalguard.application.services.channel_audit_public_reader import _PreviewParser
    parser = _PreviewParser(SOURCE)
    parser.feed(
        '<section class="js-message_history">'
        '<div class="tgme_widget_message js-widget_message" data-post="arabic_test/7">'
        '<a class="tgme_widget_message_reply js-reply_to" data-reply-to="3" href="https://t.me/arabic_test/3">'
        '<div class="tgme_widget_message_text js-message_reply_text">original</div></a>'
        '<div class="tgme_widget_message_text js-message_text">TP1 hit</div>'
        '<a class="tgme_widget_message_date"><time datetime="2024-04-03T12:00:00+00:00"></time></a>'
        '</div></section>')
    parser.close()
    post = parser.posts[7]
    assert post.reply_to_message_id == 3 and post.raw_text == "TP1 hit"


@pytest.mark.asyncio
@pytest.mark.parametrize("reader_mode", ["answered", "disabled_on_plan", "disabled_on_previous_post",
                                         "deadline", "conflicting", "empty_success"])
async def test_explicit_percent_source_reaches_existing_replay_gate(isolated, monkeypatch, reader_mode):
    from capitalguard.application.services.historical_ai_routing import PROVIDER_FAILURE, RoutingDecision
    text = "#BTCUSDT LONG SPOT\nEntry: 100\nSL: 90\nTarget price move: 10%"
    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id

    calls = []
    market_reads = []
    ingestion_attempts = []
    first_plain = "#WATCH"
    ingest = audit.HistoricalEvidenceIngestionService.ingest_public_audit_receipt

    def observe_ingestion(self, session, *, batch, receipt, revision):
        ingestion_attempts.append((receipt.source_message_id, receipt.metadata_json.get("ai_routing")))
        return ingest(self, session, batch=batch, receipt=receipt, revision=revision)

    monkeypatch.setattr(audit.HistoricalEvidenceIngestionService, "ingest_public_audit_receipt", observe_ingestion)

    def snapshot(source, *, on_progress, limits=None):
        prefix = (PublicPostSnapshot(32, AT, first_plain, False, False),) if reader_mode == "disabled_on_previous_post" else ()
        return PublicChannelSnapshot(source, datetime.now(timezone.utc),
                                     (*prefix, PublicPostSnapshot(31, AT, text, False, False)), 1, True)

    async def extractor(body, _actor):
        calls.append(body)
        if reader_mode == "deadline":
            # Configured reader deadline: PROVIDER_FAILURE/AI_DEADLINE with
            # a truthy unresolved routing record -- the AI never read it.
            decision = RoutingDecision(PROVIDER_FAILURE, False, "UNPARSED", "ai_service", {}, "AI_DEADLINE")
            return decision, live_record(decision, body, NO_LOCAL, None, None)
        if reader_mode not in ("answered", "conflicting", "empty_success"):
            assert len(calls) == 1, "The known-disabled reader must not receive a second request"
            return RoutingDecision(PROVIDER_FAILURE, False, "UNPARSED", "fixture", {}, "SINGLE_TRUTH_READER_DISABLED"), None
        # AI alone reads (2026-12-22): the reader carries the plan's
        # structure (asset/side/entry/stop, no priced target); the explicit
        # percent target is then proven against the proved fill in replay.
        async def declared_output(_text):
            if reader_mode == "empty_success":
                # Production decision path: success with empty data is not
                # an explicit no-signal answer (AI_EMPTY_SUCCESS).
                return {"status": "success", "data": {}}
            if reader_mode == "conflicting":
                return {"status": "success", "data": {"asset": "ETHUSDT", "side": "SHORT",
                        "market": "FUTURES", "entry": 50, "stop_loss": 60, "targets": []}}
            return {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG",
                    "market": "SPOT", "entry": 100, "stop_loss": 90, "targets": []}}

        decision, _unread = await read_verified_historical_text(
            NO_LOCAL, body, declared_output, deadline_seconds=5)
        if reader_mode == "empty_success":
            assert decision.failure_class == "AI_EMPTY_SUCCESS"
        else:
            assert decision.outcome == "AI_PARSED"
        decision, contract = gate_ai_decision(decision, body, NO_LOCAL)
        return decision, live_record(decision, body, NO_LOCAL, None, contract)

    class FillProvider:
        def fetch_with_coverage(self, **kwargs):
            market_reads.append(kwargs["asset"])
            assert kwargs["end"] - kwargs["start"] == timedelta(minutes=1000)
            assert kwargs["limit"] == 1000
            # Price sits above the written 100 first, then gaps open at 97:
            # the proved fill is the 97 open, never a 100 touch inside a
            # candle whose range also crosses the entry.
            shapes = [(Decimal("101"), Decimal("102"), Decimal("100.5"), Decimal("101")),
                      (Decimal("97"), Decimal("98"), Decimal("96"), Decimal("97.5"))]
            shapes += [(Decimal("107"), Decimal("108"), Decimal("106"), Decimal("107"))] * 998
            bars = [MarketCandle("BTCUSDT", "SPOT", AT + timedelta(minutes=i), o, h, lo, c,
                                 Decimal("1"), "CORE_FIXTURE_PRICE")
                    for i, (o, h, lo, c) in enumerate(shapes)]
            return bars, "fixture", HistoricalCoverage(
                requested_start=kwargs["start"], requested_end=kwargs["end"],
                actual_start=bars[0].open_time, actual_end=bars[-1].open_time + timedelta(minutes=1),
                expected_candles=1000, actual_candles=1000, coverage_ratio=1.0,
                status=CoverageStatus.FULL)

    await audit.execute_public_audit(key, sessions=isolated, read_source=snapshot,
                                     extractor=extractor, provider=FillProvider())
    with isolated() as session:
        saved = audit.public_audit_status(session, actor_id=1, audit_id=key)
        by_id = {r["message_id"]: r for r in saved["items"]}
        assert calls == [first_plain if reader_mode == "disabled_on_previous_post" else text]
        if reader_mode in ("deadline", "conflicting", "empty_success"):
            # Deadline: provider-unread, never a local percent replay and
            # never COMPLETED. Conflicting AI plan: read, but no replay of
            # a plan the AI did not read. Neither touches market/signal.
            assert market_reads == [] and ingestion_attempts == []
            assert by_id["31"]["state"] == "NON_AUDITABLE"
            assert session.scalars(select(HistoricalSignal)).first() is None
            assert session.scalars(select(HistoricalReplayRun)).first() is None
            split = saved["report"]["split_denominator"]
            if reader_mode in ("deadline", "empty_success"):
                assert by_id["31"]["reason"] == "EXTRACTION_UNAVAILABLE"
                assert by_id["31"]["audit_detail"] == (
                    "READER_TIMED_OUT" if reader_mode == "deadline" else "READER_OUTPUT_UNUSABLE")
                assert split["read"] == 0 and split["unreadable"] == 1
                assert saved["report"]["audit_state"] in {"PARTIAL", "STALLED"}
            else:
                assert by_id["31"]["reason"] == "STANDALONE_LEVELS_NOT_PROVEN"
            return
        if reader_mode != "answered":
            # Reader unavailable: AI alone reads, so the percent plan is
            # provider-unread in the split denominator -- never read
            # locally, never sent to the fill-proof gate, no signal/run.
            assert market_reads == [] and ingestion_attempts == []
            assert by_id["31"]["state"] == "NON_AUDITABLE"
            assert by_id["31"]["reason"] == "EXTRACTION_UNAVAILABLE"
            assert by_id["31"]["audit_detail"] == (
                "READ_SKIPPED_UNAVAILABLE" if reader_mode == "disabled_on_previous_post"
                else "READER_NOT_AVAILABLE")
            if reader_mode == "disabled_on_previous_post":
                assert by_id["32"]["audit_detail"] == "READER_NOT_AVAILABLE"
            assert saved["report"]["coverage"] == {"numerator": 0, "denominator": len(by_id)}
            split = saved["report"]["split_denominator"]
            assert split["read"] == 0 and split["unreadable"] == len(by_id)
            assert saved["report"]["audit_state"] in {"PARTIAL", "STALLED"}
            assert by_id["31"]["price_source"] is None and "replay_activated_at" not in by_id["31"]
            assert session.scalars(select(HistoricalSignal)).first() is None
            assert session.scalars(select(HistoricalReplayRun)).first() is None
            return
        assert market_reads == ["BTCUSDT"], "The explicit source must reach the existing fill-proof gate"
        assert [post_id for post_id, _ in ingestion_attempts] == [31]
        assert "audit_detail" not in by_id["31"]
        assert by_id["31"]["state"] == "FULL_REPLAY"
        # The percent row announces its actual G6 window, never 24 hours.
        assert by_id["31"]["window_minutes"] == 1000
        assert saved["window_hours"] == 24 and saved["relative_window_minutes"] == 1000
        assert saved["report"]["coverage"] == {"numerator": 1, "denominator": 1}
        signal = session.scalars(select(HistoricalSignal)).one()
        assert [str(t["price"]) for t in signal.targets] == ["106.7"]
        run = session.scalars(select(HistoricalReplayRun)).one()
        assert run.status == "COMPLETED"


def test_claim_comparison_named_target_persists_after_reread(monkeypatch):
    import json
    from types import SimpleNamespace

    def row(message_id, at, text, item, reply_to=None):
        return SimpleNamespace(source_message_id=message_id, source_message_timestamp=at,
                               source_reply_to_message_id=reply_to,
                               raw_text=text, metadata_json={"channel_audit_item": item})

    hit_at = (AT + timedelta(hours=3)).isoformat()
    original = row(1, AT, RAW, {"message_id": "1", "state": "FULL_REPLAY", "reason": "CLOSED_TARGETS",
                                "classification": "COMPLETE", "asset": "BTCUSDT", "side": "LONG",
                                "target_count": 1,
                                "replay_activated_at": (AT + timedelta(minutes=30)).isoformat(),
                                "replay_target_hits": [{"index": 1, "at": hit_at}]})
    tp9 = row(2, AT + timedelta(hours=4), "TP9 hit",
              {"message_id": "2", "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
               "classification": "SUCCESS_CLAIM", "claimed_target_index": 9}, reply_to=1)
    tp1_late_claim = row(3, AT + timedelta(hours=4), "TP1 hit",
                         {"message_id": "3", "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
                          "classification": "SUCCESS_CLAIM", "claimed_target_index": 1}, reply_to=1)
    tp1_early_claim = row(4, AT + timedelta(hours=1), "TP1 hit",
                          {"message_id": "4", "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
                           "classification": "SUCCESS_CLAIM", "claimed_target_index": 1}, reply_to=1)
    # Published inside the proof candle (hit at AT+3h, candle closes a
    # minute later): that candle cannot support the claim yet.
    tp1_inside_candle = row(5, AT + timedelta(hours=3, seconds=30), "TP1 hit",
                            {"message_id": "5", "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
                             "classification": "SUCCESS_CLAIM", "claimed_target_index": 1}, reply_to=1)
    tp1_at_close = row(6, AT + timedelta(hours=3, minutes=1), "TP1 hit",
                       {"message_id": "6", "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
                        "classification": "SUCCESS_CLAIM", "claimed_target_index": 1}, reply_to=1)
    rows = [original, tp9, tp1_late_claim, tp1_early_claim, tp1_inside_candle, tp1_at_close]
    monkeypatch.setattr(audit, "_receipt_rows", lambda session, batch_id: rows)
    audit._link_updates_and_claims(None, 1)
    # Re-read as persisted JSON: summary fields survive the save.
    reread = {r.source_message_id: json.loads(json.dumps(r.metadata_json))["channel_audit_item"] for r in rows}
    assert reread[2]["claimed_target_index"] == 9
    assert reread[2]["claim_vs_replay"] == "ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED"
    assert reread[3]["claim_vs_replay"] == "ORIGINAL_REPLAY_TP1_HIT"
    assert reread[3]["claim_target_hit_at"] == hit_at
    assert reread[4]["claim_vs_replay"] == "ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED"
    assert reread[5]["claim_vs_replay"] == "ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED"
    assert reread[6]["claim_vs_replay"] == "ORIGINAL_REPLAY_TP1_HIT"


def test_unnumbered_claim_needs_proven_fill_and_closed_hit_candle(monkeypatch):
    import json
    from types import SimpleNamespace

    def row(message_id, at, text, item, reply_to=None):
        return SimpleNamespace(source_message_id=message_id, source_message_timestamp=at,
                               source_reply_to_message_id=reply_to,
                               raw_text=text, metadata_json={"channel_audit_item": item})

    def original(message_id, **extra):
        item = {"message_id": str(message_id), "state": "FULL_REPLAY", "reason": "CLOSED_TARGETS",
                "classification": "COMPLETE", "asset": "BTCUSDT", "side": "LONG", "target_count": 1}
        item.update(extra)
        return row(message_id, AT, RAW, item)

    def claim(message_id, at, reply_to):
        return row(message_id, at, "target reached",
                   {"message_id": str(message_id), "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
                    "classification": "SUCCESS_CLAIM"}, reply_to=reply_to)

    hit_at = AT + timedelta(hours=3)
    rows = [
        # Hit recorded but no proven fill: never supported.
        original(1, replay_target_hits=[{"index": 1, "at": hit_at.isoformat()}]),
        claim(11, AT + timedelta(hours=4), 1),
        # Fill proven, hit only after the claim: not supported.
        original(2, replay_activated_at=(AT + timedelta(minutes=30)).isoformat(),
                 replay_target_hits=[{"index": 1, "at": hit_at.isoformat()}]),
        claim(12, AT + timedelta(hours=1), 2),
        # Claim inside the hit proof candle: candle not closed yet.
        original(3, replay_activated_at=(AT + timedelta(minutes=30)).isoformat(),
                 replay_target_hits=[{"index": 1, "at": hit_at.isoformat()}]),
        claim(13, hit_at + timedelta(seconds=30), 3),
        # Claim exactly at proof-candle close: supported.
        original(4, replay_activated_at=(AT + timedelta(minutes=30)).isoformat(),
                 replay_target_hits=[{"index": 1, "at": hit_at.isoformat()}]),
        claim(14, hit_at + timedelta(minutes=1), 4),
        # Fill proven but no target hit at all (e.g. closed on stop).
        original(5, reason="CLOSED_STOP",
                 replay_activated_at=(AT + timedelta(minutes=30)).isoformat()),
        claim(15, AT + timedelta(hours=4), 5),
        # Never activated: completed replay alone supports nothing.
        original(6, reason="NOT_ACTIVATED"),
        claim(16, AT + timedelta(hours=4), 6),
        # Activation after the recorded hit is not a proven fill before it.
        original(7, replay_activated_at=(AT + timedelta(hours=4)).isoformat(),
                 replay_target_hits=[{"index": 1, "at": hit_at.isoformat()}]),
        claim(17, AT + timedelta(hours=5), 7),
        # An update (not a success claim) keeps the replay-reason wording.
        original(8),
        row(18, AT + timedelta(hours=4), "update",
            {"message_id": "18", "state": "EXCLUDED", "reason": "UPDATE_OF_ORIGINAL",
             "classification": "UPDATE"}, reply_to=8),
    ]
    monkeypatch.setattr(audit, "_receipt_rows", lambda session, batch_id: rows)
    audit._link_updates_and_claims(None, 1)
    reread = {r.source_message_id: json.loads(json.dumps(r.metadata_json))["channel_audit_item"]
              for r in rows}
    assert reread[11]["claim_vs_replay"] == "ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED_NO_FILL_PROVEN"
    assert reread[12]["claim_vs_replay"] == "ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED_NO_TARGET_HIT_BEFORE_CLAIM"
    assert reread[13]["claim_vs_replay"] == "ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED_NO_TARGET_HIT_BEFORE_CLAIM"
    assert reread[14]["claim_vs_replay"] == "ORIGINAL_REPLAY_TP1_HIT"
    assert reread[14]["claim_target_hit_at"] == hit_at.isoformat()
    assert reread[15]["claim_vs_replay"] == "ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED_NO_TARGET_HIT_BEFORE_CLAIM"
    assert reread[16]["claim_vs_replay"] == "ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED_NO_FILL_PROVEN"
    assert reread[17]["claim_vs_replay"] == "ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED_NO_FILL_PROVEN"
    assert reread[18]["claim_vs_replay"] == "ORIGINAL_REPLAY_CLOSED_TARGETS"
    for message_id in (11, 12, 13, 15, 16, 17):
        assert "claim_target_hit_at" not in reread[message_id]


def test_reconciliation_never_writes_pending_receipt(monkeypatch):
    from types import SimpleNamespace
    batch = SimpleNamespace(id=5, metadata_json={"channel_audit": {"phase": "PROCESSING"}})
    monkeypatch.setattr(audit, "channel_audit_globally_paused", lambda session: True)
    monkeypatch.setattr(audit, "_lock_public_audit_capacity", lambda session: None)
    monkeypatch.setattr(audit, "inspect_public_audit_reconciliation",
                        lambda session, *, batch_id, lock=False: (batch, {
                            "retains_slot": True, "apply_token": "tok", "phase": "PROCESSING"}))
    monkeypatch.setattr(audit, "_settle_interrupted",
                        lambda *a, **k: pytest.fail("reconciliation settled a pending receipt"))
    session = SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
                              flush=lambda: None)
    result = audit.reconcile_stopped_public_audit(
        session, batch_id=5, token="tok", workers_verified_stopped=True, stop_evidence="verified")
    assert result["phase"] == "INTERRUPTED"
    assert batch.metadata_json["channel_audit"]["phase"] == "INTERRUPTED"


def test_ambiguous_percent_reason_is_specific_before_window_and_reader():
    from types import SimpleNamespace
    receipt = SimpleNamespace(
        metadata_json={}, validation_status="STAGED",
        raw_text="#BTCUSDT LONG SPOT\nEntry: 100\nSL: 90\nTP1: 10%",
        source_message_timestamp=AT)
    # Even inside the unfinished window the named reason is the ambiguity,
    # never a generic window/reader/levels reason.
    state, reason, classification = audit._initial_item(receipt, now=AT + timedelta(hours=1))
    assert state.value == "NON_AUDITABLE" and reason == "PERCENT_TARGET_AMBIGUOUS"
    assert classification["percent_target_ambiguous"]
    # Explicit beside bare: the named reason is still the ambiguity, never
    # a generic window/reader/levels reason behind the explicit line.
    receipt.raw_text = ("#BTCUSDT LONG SPOT\nEntry: 100\nSL: 90\n"
                        "Target price move: 10%\nTP2: 20%")
    state, reason, classification = audit._initial_item(receipt, now=AT + timedelta(hours=1))
    assert state.value == "NON_AUDITABLE" and reason == "PERCENT_TARGET_AMBIGUOUS"
    assert classification["percent_target_explicit"]
    assert classification["percent_target_ambiguous"]


@pytest.mark.asyncio
async def test_claim_comparison_survives_save_and_reread(isolated):
    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id

    def snapshot(source, *, on_progress, limits=None):
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), (
            PublicPostSnapshot(14, AT, RAW, False, False),
            PublicPostSnapshot(15, AT + timedelta(hours=2), "TP1 hit", False, False,
                               reply_to_message_id=14),
        ), 1, True)

    await audit.execute_public_audit(key, sessions=isolated, read_source=snapshot,
                                     extractor=fixture_reader, provider=PriceFixture())
    with isolated() as session:
        saved = audit.public_audit_status(session, actor_id=1, audit_id=key)
        claim = next(item for item in saved["items"] if item["message_id"] == "15")
        assert claim["linked_message_id"] == "14"
        assert claim["claimed_target_index"] == 1
        assert claim["claim_vs_replay"] == "ORIGINAL_REPLAY_TP1_HIT"
        original = next(item for item in saved["items"] if item["message_id"] == "14")
        assert datetime.fromisoformat(original["replay_activated_at"]) < datetime.fromisoformat(claim["claim_target_hit_at"])


@pytest.mark.asyncio
async def test_proven_profit_claim_rows_survive_ownership_history_without_inventing_results(isolated):
    from types import SimpleNamespace
    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id
    def snapshot(source, *, on_progress, limits=None):
        later = AT + timedelta(hours=2)
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), (
            PublicPostSnapshot(14, AT, RAW, False, False),
            PublicPostSnapshot(15, AT, '#SAMPLE', False, False),
            PublicPostSnapshot(16, later, '#SAMPLE تم تحقيق ربح بنسبة 150%', False, False, reply_to_message_id=15),
            PublicPostSnapshot(17, later, '#OTHER تم تحقيق ربح بنسبة 60%', False, False),
            PublicPostSnapshot(18, later, 'BTCUSDT تم تحقيق ربح بنسبة 80%', False, False, reply_to_message_id=14),
            PublicPostSnapshot(19, later, 'TP1 hit', False, False, reply_to_message_id=14),
        ), 1, True)
    seen = []
    async def reader(text, actor):
        seen.append(text)
        return await fixture_reader(text, actor) if text == RAW else (SimpleNamespace(outcome='NON_SIGNAL'), None)
    await audit.execute_public_audit(key, sessions=isolated, read_source=snapshot, extractor=reader, provider=PriceFixture())
    with isolated() as session:
        result = audit.public_audit_status(session, actor_id=1, audit_id=key)
        history = audit.list_owned_public_audits(session, actor_id=1)['audits'][0]
    claim = {i['message_id']: i for i in result['items'] if i.get('classification') == 'SUCCESS_CLAIM'}
    assert set(claim) == {'16','17','18','19'}
    assert claim['16']['linked_message_id'] == '15' and claim['16']['claim_unresolved_reason'] == 'ORIGINAL_TERMS_NOT_PROVEN'
    assert 'linked_message_id' not in claim['17'] and claim['17']['claim_unresolved_reason'] == 'ORIGINAL_REPLY_NOT_OBSERVED'
    assert claim['18']['linked_message_id'] == '14' and claim['18']['claim_unresolved_reason'] == 'CLAIM_PROFIT_BASIS_NOT_PROVEN'
    for identifier in ('16','17','18'):
        assert claim[identifier]['claim_vs_replay'] == 'ORIGINAL_NOT_VERIFIED' and 'claim_target_hit_at' not in claim[identifier]
    assert claim['19']['claim_vs_replay'] == 'ORIGINAL_REPLAY_TP1_HIT'
    assert set(seen) == {RAW,'#SAMPLE'}  # A claim never enters the AI reader or the replay denominator.
    assert result['report']['coverage'] == history['coverage'] == {'numerator':1,'denominator':2}
    assert result['report']['excluded'] == 4 and result['report']['sample_outcomes'] is None


def test_cross_channel_forwarded_reply_id_does_not_bind_to_local_post():
    from capitalguard.application.services.channel_audit_public_reader import _PreviewParser
    parser = _PreviewParser(SOURCE)
    parser.feed('<section class="js-message_history"><div class="js-widget_message" data-post="arabic_test/7">'
        '<a class="tgme_widget_message_reply js-reply_to" data-reply-to="3" href="https://t.me/other_source/3">orig</a>'
        '<div class="js-message_text">TP1 hit</div></div></section>')
    parser.close()
    assert parser.posts[7].reply_to_message_id is None


def test_saved_partial_replay_or_short_window_does_not_become_a_negative_verdict(monkeypatch):
    from types import SimpleNamespace
    def row(i, classification, state, reason, at=AT, parent=None, **fields):
        return SimpleNamespace(source_message_id=i, source_message_timestamp=at, source_reply_to_message_id=parent,
            raw_text='TP1 hit' if parent else RAW, metadata_json={'channel_audit_item': {
            'message_id':str(i),'classification':classification,'state':state,'reason':reason,**fields}})
    partial = row(1, 'COMPLETE', 'NON_AUDITABLE', 'REPLAY_NOT_FULLY_RESOLVED', asset='BTCUSDT',side='LONG')
    short = row(2, 'COMPLETE', 'FULL_REPLAY', 'FINAL_CLOSE', asset='BTCUSDT',side='LONG',
        market_coverage={'end':(AT + timedelta(hours=24)).isoformat()})
    a = row(3,'SUCCESS_CLAIM','EXCLUDED','SUCCESS_CLAIM', AT+timedelta(hours=2),1)
    b = row(4,'SUCCESS_CLAIM','EXCLUDED','SUCCESS_CLAIM', AT+timedelta(hours=25),2)
    monkeypatch.setattr(audit, '_receipt_rows', lambda *_: [partial,short,a,b])
    audit._link_updates_and_claims(None,1)
    for item, expected in ((a,'ORIGINAL_REPLAY_NOT_VERIFIED'),(b,'ORIGINAL_REPLAY_OUTSIDE_CLAIM_WINDOW')):
        saved = item.metadata_json['channel_audit_item']
        assert saved['claim_vs_replay'] == 'ORIGINAL_NOT_VERIFIED'
        assert saved['claim_unresolved_reason'] == expected
        assert 'claim_target_hit_at' not in saved


@pytest.mark.parametrize('text', ['إذا تم تحقيق ربح بنسبة 100% سننتظر', 'هدف الربح المرتقب 100%', 'لم يتم تحقيق ربح'])
def test_public_claim_detection_does_not_turn_a_plan_or_negation_into_a_claim(text):
    assert not audit._public_profit_claim(text)


@pytest.mark.parametrize('activation_minutes', [None, 181], ids=['missing-entry-fill', 'fill-after-target'])
def test_numbered_claim_requires_verified_fill_before_recorded_target(activation_minutes):
    hit_at = AT + timedelta(hours=3)
    original = {'state':'FULL_REPLAY','reason':'CLOSED_TARGETS',
                'replay_target_hits':[{'index':1,'at':hit_at.isoformat()}]}
    if activation_minutes is not None:
        original['replay_activated_at'] = (AT + timedelta(minutes=activation_minutes)).isoformat()
    claim = {'classification':'SUCCESS_CLAIM','claimed_target_index':1,'claim_vs_replay':'ORIGINAL_NOT_VERIFIED'}
    audit._apply_saved_claim_comparison(claim, original, text='TP1 hit', claim_at=hit_at+timedelta(minutes=5))
    assert claim['claim_vs_replay'] == 'ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED_NO_FILL_PROVEN'
    assert 'claim_target_hit_at' not in claim


@pytest.mark.parametrize("claim_text, target_index", [("TP1 hit", 1), ("target reached", None)],
                         ids=["numbered", "unnumbered"])
def test_equal_fill_and_target_timestamps_leave_claim_unresolved(claim_text, target_index):
    # Preserved #1064 claim semantics: when the saved replay really does carry equal
    # fill/target timestamps, touch order inside that candle is unproven, so neither
    # claim form is supported and no hit time is presented as proven.
    hit_at = AT + timedelta(minutes=1)
    original = {'state': 'FULL_REPLAY', 'reason': 'CLOSED_TARGETS',
                'replay_activated_at': hit_at.isoformat(),
                'replay_target_hits': [{'index': 1, 'at': hit_at.isoformat()}]}
    claim = {'classification': 'SUCCESS_CLAIM', 'claimed_target_index': target_index,
             'claim_vs_replay': 'ORIGINAL_NOT_VERIFIED'}
    audit._apply_saved_claim_comparison(claim, original, text=claim_text,
                                       claim_at=AT + timedelta(hours=2))
    assert claim['claim_vs_replay'] == 'ORIGINAL_NOT_VERIFIED'
    assert claim['claim_unresolved_reason'] == 'ORIGINAL_REPLAY_INTRACANDLE_ORDER_NOT_PROVEN'
    assert 'claim_target_hit_at' not in claim


@pytest.mark.parametrize('raw', [
    'إذا\nتم تحقيق ربح بنسبة 100% سننتظر',
    'لم\nيتم تحقيق ربح بنسبة 100%',
    'هل\nتم تحقيق ربح بنسبة 100%',
    'تم تحقيق ربح؟',
], ids=['multiline-condition', 'multiline-negation', 'multiline-question', 'question-mark'])
def test_public_profit_non_statements_are_not_excluded(raw):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=raw, metadata_json={}, validation_status='STAGED', source_message_timestamp=AT)
    assert audit._initial_item(receipt, now=AT + timedelta(days=2)) is None


@pytest.mark.asyncio
async def test_public_profit_note_does_not_exclude_a_complete_new_recommendation(isolated):
    mixed = 'تم تحقيق ربح في الصفقة السابقة\n' + RAW
    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id
    def snapshot(source, *, on_progress, limits=None):
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), (
            PublicPostSnapshot(1, AT, mixed, False, False),
        ), 1, True)
    async def reader(text, actor):
        assert text == mixed
        return await fixture_reader(text, actor, expected=mixed)
    await audit.execute_public_audit(key, sessions=isolated, read_source=snapshot, extractor=reader, provider=PriceFixture())
    with isolated() as session:
        result = audit.public_audit_status(session, actor_id=1, audit_id=key)
        history = audit.list_owned_public_audits(session, actor_id=1)['audits'][0]
    assert result['items'][0]['classification'] == 'COMPLETE'
    assert result['report']['excluded'] == 0
    assert result['report']['coverage'] == history['coverage'] == {'numerator':1,'denominator':1}


@pytest.mark.asyncio
@pytest.mark.parametrize("claim_text, target_index", [("TP1 hit", 1), ("target reached", None)],
                         ids=["numbered", "unnumbered"])
async def test_entry_candle_target_touch_counts_from_next_candle_after_saved_read(isolated, claim_text, target_index):
    # Contract updated for #1064 (waffarM decision 2026-12-22): a TOUCH fill has no
    # proven order against a target touched in the same candle, so that touch is not
    # counted there; the target counts from the first later candle that touches it.
    # Here the entry candle (12:01) also touches TP1, and 12:02 touches it again, so
    # TP1 is recorded at 12:02 -- strictly after the fill, which proves the order and
    # therefore supports the claim. The genuinely unresolved equal-timestamp claim
    # semantics stay covered by test_equal_fill_and_target_timestamps_leave_claim_unresolved.
    class TouchProvider:
        def fetch(self, **_kwargs):
            bars = [MarketCandle("BTCUSDT", "Spot", AT + timedelta(minutes=i), Decimal("105"),
                                 Decimal("106" if i == 0 else "111"),
                                 Decimal("102" if i == 0 else "99"), Decimal("105"), Decimal("1"),
                                 "CORE_FIXTURE_PRICE") for i in range(1441)]
            return bars, "fixture"

    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id

    def snapshot(source, *, on_progress, limits=None):
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), (
            PublicPostSnapshot(1, AT, RAW, False, False),
            PublicPostSnapshot(2, AT + timedelta(hours=2), claim_text, False, False, reply_to_message_id=1),
        ), 1, True)

    await audit.execute_public_audit(key, sessions=isolated, read_source=snapshot,
                                     extractor=fixture_reader, provider=TouchProvider())
    with isolated() as session:
        result = audit.public_audit_status(session, actor_id=1, audit_id=key)
        events = {event.event_type: event for event in session.scalars(select(HistoricalSignalEvent))}
        assert events["ACTIVATED"].event_data["fill_kind"] == "TOUCH"
        assert events["ACTIVATED"].event_timestamp.replace(tzinfo=timezone.utc) == AT + timedelta(minutes=1)
        assert events["TP1"].event_timestamp.replace(tzinfo=timezone.utc) == AT + timedelta(minutes=2)
        assert all(events[k].replay_status == "VERIFIED" for k in ("ACTIVATED", "TP1"))
    claim = next(item for item in result["items"] if item["message_id"] == "2")
    assert claim.get("claimed_target_index") == target_index
    assert claim["linked_message_id"] == "1"
    assert claim["claim_vs_replay"] == "ORIGINAL_REPLAY_TP1_HIT"
    assert "claim_unresolved_reason" not in claim
    assert datetime.fromisoformat(claim["claim_target_hit_at"]) == AT + timedelta(minutes=2)
    assert result["report"]["coverage"] == {"numerator": 1, "denominator": 1}


@pytest.mark.parametrize("text", [
    "تم تحقيق ربح في الصفقة السابقة / الدخول عند 100، الوقف عند 98، الهدف عند 110",
    "تم تحقيق ربح في الصفقة السابقة / Entry at 100 / Stop loss at 98 / Target at 110",
    "تم تحقيق ربح في حال أغلقنا الآن",
    "تم تحقيق ربح بشرط\nأن نغلق الآن",
], ids=["arabic-level-at", "english-level-at", "in-case", "provided-that"])
def test_profit_fallback_does_not_exclude_open_plans_or_conditional_text(text):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=text, metadata_json={}, validation_status="STAGED", source_message_timestamp=AT)
    assert audit._initial_item(receipt, now=AT + timedelta(days=2)) is None


@pytest.mark.parametrize("qualifier", ["عند سعر", "عند مستوى", "عند مستوى السعر", "عند السِّعر", "بسعر", "على سعر", "at a price of", "at price", "at level"])
def test_public_profit_fallback_preserves_written_price_level_variants(qualifier):
    from types import SimpleNamespace
    levels = f"الدخول {qualifier} 100، الوقف {qualifier} 98، الهدف {qualifier} 110"
    receipt = SimpleNamespace(raw_text="تم تحقيق ربح في الصفقة السابقة / " + levels, metadata_json={},
                              validation_status="STAGED", source_message_timestamp=AT)
    assert audit._initial_item(receipt, now=AT + timedelta(days=2)) is None


@pytest.mark.parametrize("condition", ["في حال", "في حالة", "في حاله", "في حَالَه", "في\nحاله", "بحاله", "في حالـه", "بشرط", "شريطه"])
def test_public_profit_fallback_keeps_common_conditional_spellings_out_of_claims(condition):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=f"تم تحقيق ربح {condition} الإغلاق الآن", metadata_json={},
                              validation_status="STAGED", source_message_timestamp=AT)
    assert audit._initial_item(receipt, now=AT + timedelta(days=2)) is None


@pytest.mark.parametrize(("variant", "phrase"), [
    ("article-ta", "في الحالة الإغلاق الآن"), ("article-ha", "في الحاله الإغلاق الآن"),
    ("attached-article", "بالحالة الإغلاق الآن"), ("on-condition", "على شرط الإغلاق"),
    ("bare-condition", "شرط الإغلاق"), ("conditional-adjective", "مشروطاً بالإغلاق"),
    ("when", "عندما نغلق"), ("once", "متى أغلقنا"),
], ids=lambda value: value if value.isascii() else "")
def test_review_matrix_condition_markers_preserve_the_normal_pipeline(variant, phrase):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=f"تم تحقيق ربح {phrase}", metadata_json={},
                              validation_status="STAGED", source_message_timestamp=AT)
    assert audit._initial_item(receipt, now=AT + timedelta(days=2)) is None, variant


@pytest.mark.parametrize(("variant", "line"), [
    ("entry-colon-price", "Entry: price 100"), ("entry-price", "entry price 100"),
    ("entry-price-colon", "entry price: 100"), ("target-price", "target price 110"),
    ("target-price-colon", "target price: 110"), ("stop-price", "stop price 98"),
    ("entry-level", "entry level 100"), ("target-level", "target level 110"),
    ("stop-loss", "stop-loss: 98"), ("take-profit", "take-profit: 110"),
    ("take-profit-spaced", "take profit 110"), ("entry-at-sign", "Entry @ 100"),
    ("tp-at-sign", "TP @ 110"), ("sl-at-sign", "SL @98"),
    ("ar-definite-ordinal", "الهدف الأول: 110"), ("ar-ordinal", "هدف أول 110"),
    ("our-target", "هدفنا 110"), ("our-entry", "دخولنا عند 100"), ("our-stop", "وقفنا 98"),
    ("ar-price-colon", "الدخول سعر: 100"), ("ar-from-price", "الدخول من سعر 100"),
    ("ar-to", "الهدف إلى 110"),
], ids=lambda value: value if value.isascii() else "")
def test_review_matrix_written_levels_preserve_the_normal_pipeline(variant, line):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=f"تم تحقيق ربح في الصفقة السابقة / {line}", metadata_json={},
                              validation_status="STAGED", source_message_timestamp=AT)
    assert audit._initial_item(receipt, now=AT + timedelta(days=2)) is None, variant


@pytest.mark.parametrize("suffix", [" في حاله الإغلاق", " بشرط الإغلاق", " / الدخول عند سعر 100", " / Entry: 100"])
def test_prior_profit_guard_controls_remain_unpromoted(suffix):
    assert not audit._public_profit_claim("تم تحقيق ربح" + suffix)


@pytest.mark.parametrize("text", ["تم تحقيق ربح بنسبة 20% في الصفقة السابقة", "#BTCUSDT\nتم تحقيق ربح بنسبة 20%"])
def test_plain_retrospective_profit_claim_remains_a_saved_exclusion(text):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=text, metadata_json={}, validation_status="STAGED", source_message_timestamp=AT)
    state, reason, label = audit._initial_item(receipt, now=AT + timedelta(days=2))
    assert state.value == "EXCLUDED" and reason == label["kind"] == "SUCCESS_CLAIM"


@pytest.mark.parametrize("suffix", [
    "وبشرط الإغلاق الآن", "فإذا أغلقنا", "ولو أغلقنا", "وعندما نغلق", "وفي حاله الإغلاق",
    "بالشرط أن نغلق", "بافتراض الإغلاق الآن", "رهناً بالإغلاق", "بمجرد أن نغلق",
    "حتى نغلق الآن", "طالما أغلقنا الآن",
])
def test_public_profit_veto_composes_arabic_connectors_and_condition_families(suffix):
    assert not audit._public_profit_claim(f"تم تحقيق ربح {suffix}")


@pytest.mark.parametrize("level", [
    "والدخول عند 100", "وهدفنا 110", "هدفه 110", "الستوب: 98", "جني الربح: 110",
    "إيقاف الخسارة: 98", "الشراء عند 100", "الخروج عند 110", "الهدف رقم 1: 110",
    "stop_loss: 98", "take_profit: 110", "entry_price: 100", "target1: 110",
    "entry zone: 100", "entry point: 100", "buy at 100", "exit price 110",
])
def test_public_profit_veto_composes_written_level_labels_and_notation(level):
    assert not audit._public_profit_claim(f"تم تحقيق ربح في الصفقة السابقة / {level}")


@pytest.mark.parametrize("suffix", ["في الحال", "بنسبة 20% إن شاء الله"])
def test_public_profit_completed_outcome_idioms_are_not_conditions(suffix):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=f"تم تحقيق ربح {suffix}", metadata_json={},
                              validation_status="STAGED", source_message_timestamp=AT)
    state, reason, label = audit._initial_item(receipt, now=AT + timedelta(days=2))
    assert state.value == "EXCLUDED" and reason == label["kind"] == "SUCCESS_CLAIM"


@pytest.mark.parametrize("suffix", ["في الحال إذا أغلقنا", "إن شاء الله ولو أغلقنا", "وإن شاء الله وبشرط الإغلاق"])
def test_public_profit_idiom_does_not_hide_an_independent_condition(suffix):
    assert not audit._public_profit_claim(f"تم تحقيق ربح {suffix}")


def test_public_profit_veto_is_compositional_for_affixes_and_structured_aliases():
    for stem in ("شرط", "افتراض", "رهن"):
        for prefix in ("", "ال", "و", "فال", "ب", "بال", "وب", "فب", "ل", "لل", "ك", "كال"):
            assert not audit._public_profit_claim(f"تم تحقيق ربح {prefix}{stem} الإغلاق")
    for stem in ("دخول", "هدف", "وقف", "خروج", "شراء", "بيع"):
        for label in (f"وال{stem}", f"فبال{stem}", f"و{stem}ها", f"ف{stem}هم", f"ب{stem}نا"):
            assert not audit._public_profit_claim(f"تم تحقيق ربح في الصفقة السابقة / {label} عند 110")
    for level in ("sell_at 100", "sell_price: 100", "exit_point 110", "stop_loss@98", "target2 level: 120"):
        assert not audit._public_profit_claim(f"تم تحقيق ربح إن شاء الله / {level}")


@pytest.mark.parametrize("suffix", [
    "بشريطتنا أن نغلق", "وبشريطته أن نغلق", "فبشريطتها أن نغلق", "بشريطتهم أن نغلق",
])
def test_public_profit_veto_uses_ta_construct_before_possessive_condition(suffix):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=f"تم تحقيق ربح {suffix}", metadata_json={},
                              validation_status="STAGED", source_message_timestamp=AT)
    assert audit._initial_item(receipt, now=AT + timedelta(days=2)) is None


@pytest.mark.parametrize("level", [
    "إيقاف خسارتنا: 98", "وإيقاف خسارته عند 98", "وقف خسارتها 98", "فوقف خسارتهم: 98",
    "جني ربحنا: 110", "وجني ربحها عند 110", "أخذ ربحهم: 110", "أخذ ربحه: 110",
])
def test_public_profit_veto_keeps_possessives_on_compound_level_nouns(level):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=f"تم تحقيق ربح في الصفقة السابقة / {level}", metadata_json={},
                              validation_status="STAGED", source_message_timestamp=AT)
    assert audit._initial_item(receipt, now=AT + timedelta(days=2)) is None


@pytest.mark.parametrize("marker", ["if", "when", "unless", "provided that", "assuming", "subject to", "in case",
                                    "once", "until", "as long as", "on condition that", "pending"])
def test_public_profit_veto_checks_english_conditional_families(marker):
    assert not audit._public_profit_claim(f"تم تحقيق ربح {marker} إغلاق")


@pytest.mark.parametrize("clause", [
    "بمجرد الإغلاق", "بمجرد ما نغلق", "عند الإغلاق", "وعند الإغلاق", "فعند الإغلاق", "بعد أن نغلق", "قبل أن نغلق",
    "مرهون على الإغلاق", "متوقف على الإغلاق", "يتوقف على الإغلاق", "اشتراط الإغلاق", "بشرطية الإغلاق", "حال الإغلاق",
    "لدى الإغلاق", "بانتظار الإغلاق", "في انتظار الإغلاق", "وشريطتنا أن نغلق", "شريطته أن نغلق",
])
def test_public_profit_veto_checks_arabic_timing_and_dependency_families(clause):
    assert not audit._public_profit_claim(f"تم تحقيق ربح {clause}")


@pytest.mark.parametrize("level", [
    "إيقاف خسارتنا: 98", "وقف خسارتنا: 98", "جني ربحنا: 110", "أخذ ربحنا: 110", "شراؤنا عند 100",
    "جني الأرباح: 110", "أخذ الأرباح: 110", "التيك بروفيت: 110", "الستوب لوس: 98", "الإغلاق عند 110",
    "تصفية عند 110", "الهدف رقم واحد: 110",
])
def test_public_profit_veto_checks_compound_level_alias_families(level):
    assert not audit._public_profit_claim(f"تم تحقيق ربح في الصفقة السابقة / {level}")


@pytest.mark.parametrize("level", [
    "هدف1: 110", "دخول100", "entry100", "sl98", "tp110", "target110", "هدف (110)", "entry (100)",
    "هدف|110", "هدف/110", "هدف ~110", "entry ~100",
])
def test_public_profit_veto_checks_attached_numbers_and_level_separators(level):
    assert not audit._public_profit_claim(f"تم تحقيق ربح في الصفقة السابقة / {level}")


@pytest.mark.parametrize("level", ["stoploss: 98", "takeprofit: 110", "buying at 100", "entry range: 100",
                                    "entry is 100", "target is 100", "stop is 100", "target number one: 110"])
def test_public_profit_veto_checks_english_structured_level_families(level):
    assert not audit._public_profit_claim(f"تم تحقيق ربح في الصفقة السابقة / {level}")



@pytest.mark.parametrize("text", [
    "في حاله الإغلاق\nTP1 hit",
    "هل تحقق الهدف؟\nTP1 hit",
    "الدخول عند سعر 100\nTP1 hit",
])
def test_target_hit_line_inside_condition_question_or_plan_is_not_excluded_claim(text):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=text, metadata_json={}, validation_status="STAGED",
                              source_message_timestamp=AT)
    # Veto runs before the shared multi-line claim label is accepted: the
    # post enters ordinary extraction/replay, so even an unresolved reading
    # remains in the denominator instead of EXCLUDED/SUCCESS_CLAIM.
    assert audit._initial_item(receipt, now=AT + timedelta(days=2)) is None
    unresolved = audit._report_item("1", audit.AuditItemState.NON_AUDITABLE,
                                    "STANDALONE_LEVELS_NOT_PROVEN", classification="REVIEW_REQUIRED")
    assert audit._summarize([unresolved], scope_complete=True)["denominator"] == 1


def test_plain_target_hit_line_remains_excluded_success_claim():
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text="TP1 hit", metadata_json={}, validation_status="STAGED",
                              source_message_timestamp=AT)
    state, reason, label = audit._initial_item(receipt, now=AT + timedelta(days=2))
    assert state.value == "EXCLUDED" and reason == label["kind"] == "SUCCESS_CLAIM"


@pytest.mark.parametrize("text", [
    # Same clean closed card, percent result stated before its explicitly
    # actual/historical exit: line order never changes classification.
    "Trade closed\nResult: +6%\nActual Exit: 115",
    "Trade closed\nResult: +6%\nHistorical Exit: 115",
    "تم إغلاق الصفقة\nالنتيجة: +6%\nسعر الخروج الفعلي: 115",
    "تم إغلاق الصفقة\nالنتيجة: +6%\nالخروج الفعلي: 115",
])
def test_closed_card_percent_before_actual_exit_remains_excluded(text):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=text, metadata_json={}, validation_status="STAGED",
                              source_message_timestamp=AT)
    state, reason, label = audit._initial_item(receipt, now=AT + timedelta(days=2))
    assert state.value == "EXCLUDED" and reason == label["kind"] == "SUCCESS_CLAIM"
    assert audit._audit_classification(text)["kind"] == "SUCCESS_CLAIM"
    # No numbered target is claimed in these cards, so no target index.
    assert label["claimed_target_index"] is None


@pytest.mark.parametrize("text", [
    "Trade closed\nExit: 115",
    "تم إغلاق الصفقة\nسعر الخروج: 115",
])
def test_explicit_closed_result_card_with_labelled_exit_remains_excluded_claim(text):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=text, metadata_json={}, validation_status="STAGED",
                              source_message_timestamp=AT)
    # The labelled exit price is the stated result, not a written plan level:
    # the written-level veto must not swallow an explicit result card.
    state, reason, label = audit._initial_item(receipt, now=AT + timedelta(days=2))
    assert state.value == "EXCLUDED" and reason == label["kind"] == "SUCCESS_CLAIM"
    # The closed-card exemption is for the claim label only; the public
    # profit-claim gate keeps its existing written-level veto.
    assert not audit._public_profit_claim("تم تحقيق ربح\nTrade closed\nExit: 115")


@pytest.mark.parametrize("text", [
    "في حاله الإغلاق\nTP1 hit",
    "هل تحقق الهدف؟\nTP1 hit",
    RAW + "\nTP1 hit",
])
def test_saved_vetoed_claim_is_never_linked_compared_or_excluded(monkeypatch, text):
    from types import SimpleNamespace

    def row(message_id, at, body, item, reply_to=None):
        return SimpleNamespace(source_message_id=message_id, source_message_timestamp=at,
                               source_reply_to_message_id=reply_to,
                               raw_text=body, metadata_json={"channel_audit_item": item})

    original = row(1, AT, RAW, {"message_id": "1", "state": "FULL_REPLAY", "reason": "CLOSED_TARGETS",
                                "classification": "COMPLETE", "asset": "BTCUSDT", "side": "LONG",
                                "replay_activated_at": (AT + timedelta(minutes=30)).isoformat(),
                                "replay_target_hits": [{"index": 1, "at": (AT + timedelta(hours=1)).isoformat()}]})
    # Saved exactly as the faulty replay path left it: non-auditable receipt
    # carrying a SUCCESS_CLAIM label and claimed target, replying to a valid
    # original whose TP1 was hit. It must not claim that hit.
    vetoed = row(2, AT + timedelta(hours=2), text,
                 {"message_id": "2", "state": "NON_AUDITABLE", "reason": "STANDALONE_LEVELS_NOT_PROVEN",
                  "classification": "SUCCESS_CLAIM", "claimed_target_index": 1,
                  "claim_vs_replay": "ORIGINAL_REPLAY_TP1_HIT"}, reply_to=1)
    monkeypatch.setattr(audit, "_receipt_rows", lambda session, batch_id: [original, vetoed])
    audit._link_updates_and_claims(None, 1)
    item = vetoed.metadata_json["channel_audit_item"]
    assert item["classification"] == "REVIEW_REQUIRED"
    for field in ("linked_message_id", "claim_vs_replay", "claim_target_hit_at",
                  "claim_unresolved_reason", "claimed_target_index"):
        assert field not in item
    summary = audit._summarize([original.metadata_json["channel_audit_item"], item], scope_complete=True)
    assert summary["denominator"] == 2 and summary["excluded"] == 0


def test_vetoed_post_with_valid_reader_terms_relabels_as_own_plan_not_claim():
    projection = {"status": "SUCCESS", "canonical": {"asset": "BTCUSDT", "side": "LONG", "entry": 100,
                  "stop_loss": 90, "targets": [{"price": 110}]}}
    for text in ("في حاله الإغلاق\nTP1 hit", "هل تحقق الهدف؟\nTP1 hit", RAW + "\nTP1 hit"):
        label = audit._audit_classification(text, projection)
        assert label["kind"] == "COMPLETE"
        assert label["claimed_target_index"] is None and label["claim_comparison"] is None


@pytest.mark.asyncio
async def test_written_plan_reply_with_target_line_stays_in_coverage_without_claim(isolated):
    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id
    plan = RAW + "\nTP1 hit"

    def snapshot(source, *, on_progress, limits=None):
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), (
            PublicPostSnapshot(1, AT, RAW, False, False),
            PublicPostSnapshot(2, AT + timedelta(hours=2), plan, False, False, reply_to_message_id=1),
        ), 1, True)

    async def extractor(text, actor):
        return await fixture_reader(text, actor, expected=text)

    await audit.execute_public_audit(key, sessions=isolated, read_source=snapshot,
                                     extractor=extractor, provider=PriceFixture())
    with isolated() as session:
        result = audit.public_audit_status(session, actor_id=1, audit_id=key)
    items = {item["message_id"]: item for item in result["items"]}
    reply = items["2"]
    # End to end after re-reading: no claim label, link or comparison, and
    # the post stays in the coverage denominator beside the original.
    assert reply.get("classification") != "SUCCESS_CLAIM"
    assert reply["state"] != "EXCLUDED"
    for field in ("linked_message_id", "claim_vs_replay", "claim_target_hit_at",
                  "claim_unresolved_reason", "claimed_target_index"):
        assert field not in reply
    assert result["report"]["denominator"] == 2
    assert result["report"]["excluded"] == 0


@pytest.mark.parametrize("text", [
    # Condition/question about closing with an isolated TP1 line: the claim
    # veto must not let the shared update wording re-enter as an excluded
    # UPDATE_OF_ORIGINAL that never reaches the reader.
    "إن أغلقنا الصفقة بإغلاق الهدف\nTP1 hit",
    "إن أغلقنا الصفقة بإغلاق الهدف\nTP1",
    "هل إغلاق الصفقة عند الهدف مناسب؟\nTP1 hit",
    "هل إغلاق الصفقة عند الهدف مناسب؟\nTP1",
    # Closed-result card mixed with prospective written entry/stop/target:
    # the exit-price exemption is scoped to the stated result only.
    "Trade closed\nExit: 115\nEntry: 100\nSL: 90\nTP1: 110\nTP1 hit",
    "تم إغلاق الصفقة\nسعر الخروج: 115\nدخول: 100\nوقف: 90\nهدف: 110\nTP1 hit",
])
def test_condition_question_or_mixed_card_is_not_excluded_update_or_claim(text):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=text, metadata_json={}, validation_status="STAGED",
                              source_message_timestamp=AT)
    # None sends the post to the reader/ordinary path and keeps it in the
    # denominator; it is neither an excluded claim nor an excluded update.
    assert audit._initial_item(receipt, now=AT + timedelta(days=2)) is None
    assert audit._audit_classification(text)["kind"] == "REVIEW_REQUIRED"


@pytest.mark.parametrize("text", ["تحديث: إغلاق الصفقة", "Update: close the position"])
def test_genuine_explicit_update_remains_excluded_update(text):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=text, metadata_json={}, validation_status="STAGED",
                              source_message_timestamp=AT)
    state, reason, label = audit._initial_item(receipt, now=AT + timedelta(days=2))
    assert state.value == "EXCLUDED" and reason == "UPDATE_OF_ORIGINAL"
    assert label["kind"] == "UPDATE"


def test_saved_seven_post_receipt_keeps_vetoed_posts_in_denominator(monkeypatch):
    from types import SimpleNamespace

    def row(message_id, at, body, item, reply_to=None):
        return SimpleNamespace(source_message_id=message_id, source_message_timestamp=at,
                               source_reply_to_message_id=reply_to,
                               raw_text=body, metadata_json={"channel_audit_item": item})

    original = row(1, AT, RAW, {"message_id": "1", "state": "FULL_REPLAY", "reason": "CLOSED_TARGETS",
                                "classification": "COMPLETE", "asset": "BTCUSDT", "side": "LONG",
                                "replay_activated_at": (AT + timedelta(minutes=30)).isoformat(),
                                "replay_target_hits": [{"index": 1, "at": (AT + timedelta(hours=1)).isoformat()}]})
    # Saved exactly as the faulty paths left them: condition/question replies
    # excluded as UPDATE and already linked/compared, the mixed closed card
    # excluded as a claim granted the original TP1 hit.
    vetoed = [
        row(2, AT + timedelta(hours=2), "إن أغلقنا الصفقة بإغلاق الهدف\nTP1 hit",
            {"message_id": "2", "state": "EXCLUDED", "reason": "UPDATE_OF_ORIGINAL",
             "classification": "UPDATE", "linked_message_id": "1",
             "claim_vs_replay": "ORIGINAL_REPLAY_CLOSED_TARGETS"}, reply_to=1),
        row(3, AT + timedelta(hours=2), "هل إغلاق الصفقة عند الهدف مناسب؟\nTP1 hit",
            {"message_id": "3", "state": "EXCLUDED", "reason": "UPDATE_OF_ORIGINAL",
             "classification": "UPDATE", "linked_message_id": "1",
             "claim_vs_replay": "ORIGINAL_REPLAY_CLOSED_TARGETS"}, reply_to=1),
        row(4, AT + timedelta(hours=2),
            "Trade closed\nExit: 115\nEntry: 100\nSL: 90\nTP1: 110\nTP1 hit",
            {"message_id": "4", "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
             "classification": "SUCCESS_CLAIM", "claimed_target_index": 1, "linked_message_id": "1",
             "claim_vs_replay": "ORIGINAL_REPLAY_TP1_HIT"}, reply_to=1),
    ]
    # Clean explicit claims stay excluded, linked and compared as before.
    claims = [
        row(5, AT + timedelta(hours=2), "Trade closed\nExit: 115",
            {"message_id": "5", "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
             "classification": "SUCCESS_CLAIM"}, reply_to=1),
        row(6, AT + timedelta(hours=2), "تم إغلاق الصفقة\nسعر الخروج: 115",
            {"message_id": "6", "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
             "classification": "SUCCESS_CLAIM"}, reply_to=1),
        row(7, AT + timedelta(hours=2), "TP1 hit",
            {"message_id": "7", "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
             "classification": "SUCCESS_CLAIM", "claimed_target_index": 1}, reply_to=1),
    ]
    rows = [original, *vetoed, *claims]
    monkeypatch.setattr(audit, "_receipt_rows", lambda session, batch_id: rows)
    audit._link_updates_and_claims(None, 1)
    for receipt in vetoed:
        item = receipt.metadata_json["channel_audit_item"]
        assert item["classification"] == "REVIEW_REQUIRED"
        assert item["state"] == "NON_AUDITABLE"
        assert item["reason"] == "STANDALONE_LEVELS_NOT_PROVEN"
        for field in ("linked_message_id", "claim_vs_replay", "claim_target_hit_at",
                      "claim_unresolved_reason", "claimed_target_index"):
            assert field not in item
    for receipt in claims:
        item = receipt.metadata_json["channel_audit_item"]
        assert item["state"] == "EXCLUDED" and item["classification"] == "SUCCESS_CLAIM"
        assert item["linked_message_id"] == "1"
        assert item["claim_vs_replay"] == "ORIGINAL_REPLAY_TP1_HIT"
    summary = audit._summarize([r.metadata_json["channel_audit_item"] for r in rows], scope_complete=True)
    # The vetoed condition/question/mixed posts are back in the denominator:
    # 7 observed, only the 3 clean claims excluded, denominator 4.
    assert summary["observed"] == 7
    assert summary["excluded"] == 3
    assert summary["denominator"] == 4


def test_saved_genuine_update_stays_linked_and_compared(monkeypatch):
    from types import SimpleNamespace

    def row(message_id, at, body, item, reply_to=None):
        return SimpleNamespace(source_message_id=message_id, source_message_timestamp=at,
                               source_reply_to_message_id=reply_to,
                               raw_text=body, metadata_json={"channel_audit_item": item})

    original = row(1, AT, RAW, {"message_id": "1", "state": "FULL_REPLAY", "reason": "CLOSED_TARGETS",
                                "classification": "COMPLETE", "asset": "BTCUSDT", "side": "LONG",
                                "replay_activated_at": (AT + timedelta(minutes=30)).isoformat(),
                                "replay_target_hits": [{"index": 1, "at": (AT + timedelta(hours=1)).isoformat()}]})
    update = row(2, AT + timedelta(hours=2), "تحديث: إغلاق الصفقة",
                 {"message_id": "2", "state": "EXCLUDED", "reason": "UPDATE_OF_ORIGINAL",
                  "classification": "UPDATE"}, reply_to=1)
    monkeypatch.setattr(audit, "_receipt_rows", lambda session, batch_id: [original, update])
    audit._link_updates_and_claims(None, 1)
    item = update.metadata_json["channel_audit_item"]
    assert item["state"] == "EXCLUDED" and item["classification"] == "UPDATE"
    assert item["linked_message_id"] == "1"
    assert item["claim_vs_replay"] == "ORIGINAL_REPLAY_CLOSED_TARGETS"


def test_vetoed_update_and_mixed_card_with_valid_reader_terms_relabel_as_own_plan():
    projection = {"status": "SUCCESS", "canonical": {"asset": "BTCUSDT", "side": "LONG", "entry": 100,
                  "stop_loss": 90, "targets": [{"price": 110}]}}
    for text in ("إن أغلقنا الصفقة بإغلاق الهدف\nTP1 hit",
                 "هل إغلاق الصفقة عند الهدف مناسب؟\nTP1 hit",
                 "Trade closed\nExit: 115\nEntry: 100\nSL: 90\nTP1: 110\nTP1 hit",
                 "تم إغلاق الصفقة\nسعر الخروج: 115\nدخول: 100\nوقف: 90\nهدف: 110\nTP1 hit"):
        label = audit._audit_classification(text, projection)
        assert label["kind"] == "COMPLETE"
        assert label["claimed_target_index"] is None and label["claim_comparison"] is None


@pytest.mark.asyncio
async def test_seven_post_audit_keeps_condition_question_and_mixed_in_denominator(isolated):
    from types import SimpleNamespace
    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id
    condition = "إن أغلقنا الصفقة بإغلاق الهدف\nTP1 hit"
    question = "هل إغلاق الصفقة عند الهدف مناسب؟\nTP1 hit"
    mixed = "Trade closed\nExit: 115\nEntry: 100\nSL: 90\nTP1: 110\nTP1 hit"
    posts = (
        PublicPostSnapshot(1, AT, RAW, False, False),
        PublicPostSnapshot(2, AT + timedelta(hours=2), condition, False, False, reply_to_message_id=1),
        PublicPostSnapshot(3, AT + timedelta(hours=2), question, False, False, reply_to_message_id=1),
        PublicPostSnapshot(4, AT + timedelta(hours=2), mixed, False, False, reply_to_message_id=1),
        PublicPostSnapshot(5, AT + timedelta(hours=2), "Trade closed\nExit: 115", False, False,
                           reply_to_message_id=1),
        PublicPostSnapshot(6, AT + timedelta(hours=2), "تم إغلاق الصفقة\nسعر الخروج: 115", False, False,
                           reply_to_message_id=1),
        PublicPostSnapshot(7, AT + timedelta(hours=2), "TP1 hit", False, False, reply_to_message_id=1),
    )

    def snapshot(source, *, on_progress, limits=None):
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), posts, 1, True)

    read_texts = []

    async def extractor(text, actor):
        read_texts.append(text)
        return await fixture_reader(text, actor) if text == RAW else (SimpleNamespace(outcome="NON_SIGNAL"), None)

    await audit.execute_public_audit(key, sessions=isolated, read_source=snapshot,
                                     extractor=extractor, provider=PriceFixture())
    with isolated() as session:
        result = audit.public_audit_status(session, actor_id=1, audit_id=key)
    items = {item["message_id"]: item for item in result["items"]}
    # The vetoed posts reached the reader instead of being excluded at
    # intake as UPDATE/SUCCESS_CLAIM; the clean claims never did.
    assert {condition, question, mixed} <= set(read_texts)
    assert "Trade closed\nExit: 115" not in read_texts and "TP1 hit" not in read_texts
    for message_id in ("2", "3", "4"):
        item = items[message_id]
        assert item["state"] != "EXCLUDED"
        assert item.get("classification") not in {"SUCCESS_CLAIM", "UPDATE"}
        for field in ("linked_message_id", "claim_vs_replay", "claim_target_hit_at",
                      "claim_unresolved_reason", "claimed_target_index"):
            assert field not in item
    for message_id in ("5", "6", "7"):
        assert items[message_id]["state"] == "EXCLUDED"
        assert items[message_id]["classification"] == "SUCCESS_CLAIM"
    assert result["report"]["observed"] == 7
    assert result["report"]["excluded"] == 3
    assert result["report"]["denominator"] == 4


@pytest.mark.parametrize("text", [
    # Closed card (exit 115) followed by the next recommendation carrying
    # its own exit-labelled level (120): only the card's one proven exit is
    # exempt, the second exit is a prospective written level.
    "Trade closed\nExit: 115\nNext recommendation\nExit: 120",
    "تم إغلاق الصفقة\nسعر الخروج: 115\nالتوصية التالية\nسعر الخروج: 120",
    "Trade closed\nExit: 115\nNext recommendation\nExit: 120\nTP1 hit",
    "تم إغلاق الصفقة\nسعر الخروج: 115\nالتوصية التالية\nسعر الخروج: 120\nTP1 hit",
    "Trade closed\nExit price: 115\nNext recommendation\nExit price: 120",
    "تم إغلاق الصفقة\nسعر الإغلاق: 115\nالتوصية التالية\nسعر الإغلاق: 120",
])
def test_closed_card_with_second_exit_level_is_not_excluded_claim_or_update(text):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=text, metadata_json={}, validation_status="STAGED",
                              source_message_timestamp=AT)
    # None sends the mixed post to the reader/ordinary path and keeps it in
    # the denominator; it is neither an excluded claim nor an excluded update.
    assert audit._initial_item(receipt, now=AT + timedelta(days=2)) is None
    assert audit._audit_classification(text)["kind"] == "REVIEW_REQUIRED"
    projection = {"status": "SUCCESS", "canonical": {"asset": "BTCUSDT", "side": "LONG", "entry": 100,
                  "stop_loss": 90, "targets": [{"price": 110}]}}
    label = audit._audit_classification(text, projection)
    assert label["kind"] == "COMPLETE"
    assert label["claimed_target_index"] is None and label["claim_comparison"] is None


def test_saved_closed_card_with_second_exit_is_never_linked_compared_or_excluded(monkeypatch):
    from types import SimpleNamespace

    def row(message_id, at, body, item, reply_to=None):
        return SimpleNamespace(source_message_id=message_id, source_message_timestamp=at,
                               source_reply_to_message_id=reply_to,
                               raw_text=body, metadata_json={"channel_audit_item": item})

    original = row(1, AT, RAW, {"message_id": "1", "state": "FULL_REPLAY", "reason": "CLOSED_TARGETS",
                                "classification": "COMPLETE", "asset": "BTCUSDT", "side": "LONG",
                                "replay_activated_at": (AT + timedelta(minutes=30)).isoformat(),
                                "replay_target_hits": [{"index": 1, "at": (AT + timedelta(hours=1)).isoformat()}]})
    # Saved exactly as the faulty exemption left them: mixed closed-card
    # posts excluded as claims, linked to the original and granted its TP1.
    mixed = [
        row(2, AT + timedelta(hours=2), "Trade closed\nExit: 115\nNext recommendation\nExit: 120",
            {"message_id": "2", "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
             "classification": "SUCCESS_CLAIM", "claimed_target_index": 1, "linked_message_id": "1",
             "claim_vs_replay": "ORIGINAL_REPLAY_TP1_HIT"}, reply_to=1),
        row(3, AT + timedelta(hours=2), "تم إغلاق الصفقة\nسعر الخروج: 115\nالتوصية التالية\nسعر الخروج: 120",
            {"message_id": "3", "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
             "classification": "SUCCESS_CLAIM", "claimed_target_index": 1, "linked_message_id": "1",
             "claim_vs_replay": "ORIGINAL_REPLAY_TP1_HIT"}, reply_to=1),
    ]
    # Clean explicit closed cards stay excluded, linked and compared.
    claims = [
        row(4, AT + timedelta(hours=2), "Trade closed\nExit: 115",
            {"message_id": "4", "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
             "classification": "SUCCESS_CLAIM"}, reply_to=1),
        row(5, AT + timedelta(hours=2), "تم إغلاق الصفقة\nسعر الخروج: 115",
            {"message_id": "5", "state": "EXCLUDED", "reason": "SUCCESS_CLAIM",
             "classification": "SUCCESS_CLAIM"}, reply_to=1),
    ]
    rows = [original, *mixed, *claims]
    monkeypatch.setattr(audit, "_receipt_rows", lambda session, batch_id: rows)
    audit._link_updates_and_claims(None, 1)
    for receipt in mixed:
        item = receipt.metadata_json["channel_audit_item"]
        assert item["classification"] == "REVIEW_REQUIRED"
        assert item["state"] == "NON_AUDITABLE"
        assert item["reason"] == "STANDALONE_LEVELS_NOT_PROVEN"
        for field in ("linked_message_id", "claim_vs_replay", "claim_target_hit_at",
                      "claim_unresolved_reason", "claimed_target_index"):
            assert field not in item
    for receipt in claims:
        item = receipt.metadata_json["channel_audit_item"]
        assert item["state"] == "EXCLUDED" and item["classification"] == "SUCCESS_CLAIM"
        assert item["linked_message_id"] == "1"
        assert item["claim_vs_replay"] == "ORIGINAL_REPLAY_TP1_HIT"
    summary = audit._summarize([r.metadata_json["channel_audit_item"] for r in rows], scope_complete=True)
    assert summary["observed"] == 5
    assert summary["excluded"] == 2
    assert summary["denominator"] == 3


@pytest.mark.asyncio
async def test_closed_card_with_second_exit_reaches_reader_and_stays_in_denominator(isolated):
    from types import SimpleNamespace
    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id
    mixed_en = "Trade closed\nExit: 115\nNext recommendation\nExit: 120"
    mixed_ar = "تم إغلاق الصفقة\nسعر الخروج: 115\nالتوصية التالية\nسعر الخروج: 120"
    posts = (
        PublicPostSnapshot(1, AT, RAW, False, False),
        PublicPostSnapshot(2, AT + timedelta(hours=2), mixed_en, False, False, reply_to_message_id=1),
        PublicPostSnapshot(3, AT + timedelta(hours=2), mixed_ar, False, False, reply_to_message_id=1),
        PublicPostSnapshot(4, AT + timedelta(hours=2), "Trade closed\nExit: 115", False, False,
                           reply_to_message_id=1),
        PublicPostSnapshot(5, AT + timedelta(hours=2), "تم إغلاق الصفقة\nسعر الخروج: 115", False, False,
                           reply_to_message_id=1),
    )

    def snapshot(source, *, on_progress, limits=None):
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), posts, 1, True)

    read_texts = []

    async def extractor(text, actor):
        read_texts.append(text)
        return await fixture_reader(text, actor) if text == RAW else (SimpleNamespace(outcome="NON_SIGNAL"), None)

    await audit.execute_public_audit(key, sessions=isolated, read_source=snapshot,
                                     extractor=extractor, provider=PriceFixture())
    with isolated() as session:
        result = audit.public_audit_status(session, actor_id=1, audit_id=key)
    items = {item["message_id"]: item for item in result["items"]}
    # The mixed posts reached the reader instead of being excluded at intake
    # as SUCCESS_CLAIM; the clean closed cards never did.
    assert {mixed_en, mixed_ar} <= set(read_texts)
    assert "Trade closed\nExit: 115" not in read_texts
    assert "تم إغلاق الصفقة\nسعر الخروج: 115" not in read_texts
    for message_id in ("2", "3"):
        item = items[message_id]
        assert item["state"] != "EXCLUDED"
        assert item.get("classification") not in {"SUCCESS_CLAIM", "UPDATE"}
        for field in ("linked_message_id", "claim_vs_replay", "claim_target_hit_at",
                      "claim_unresolved_reason", "claimed_target_index"):
            assert field not in item
    for message_id in ("4", "5"):
        assert items[message_id]["state"] == "EXCLUDED"
        assert items[message_id]["classification"] == "SUCCESS_CLAIM"
    assert result["report"]["observed"] == 5
    assert result["report"]["excluded"] == 2
    assert result["report"]["denominator"] == 3
@pytest.mark.parametrize("text", [
    "Trade closed\nResult: +6%\nNext recommendation\nExit: 120",
    "Trade closed\nResult: +6%\nExit: 120",
    "تم إغلاق الصفقة\nالنتيجة: +6%\nالتوصية التالية\nسعر الخروج: 120",
    "Trade closed\nResult: +6%\nدخول بعد 100",
    "هل نغلق الصفقة عند الهدف؟",
])
def test_percent_card_next_plan_and_closing_question_reach_reader(text):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=text, metadata_json={}, validation_status="STAGED",
                              source_message_timestamp=AT)
    # The next plan's exit/entry level is not bound to the percent card's
    # closed span, and a closing question is not excluded analysis: both
    # enter ordinary extraction and remain in the denominator unresolved.
    assert audit._initial_item(receipt, now=AT + timedelta(days=2)) is None
    assert audit._audit_classification(text)["kind"] == "REVIEW_REQUIRED"


@pytest.mark.parametrize("text", [
    "Trade closed\nExit: 115\nResult: +6%",
    "تم إغلاق الصفقة\nسعر الخروج: 115\nالنتيجة: +6%",
])
def test_closed_card_exit_before_percent_result_remains_excluded(text):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=text, metadata_json={}, validation_status="STAGED",
                              source_message_timestamp=AT)
    state, reason, label = audit._initial_item(receipt, now=AT + timedelta(days=2))
    assert state.value == "EXCLUDED" and reason == label["kind"] == "SUCCESS_CLAIM"



@pytest.mark.parametrize("text", [
    # Analytical Arabic closing question carrying an Arabic target line:
    # the shared classifier first derives SUCCESS_CLAIM from the target
    # line, so the veto must suppress the analysis label in that same
    # branch or the post is excluded ANALYSIS_WITHOUT_NUMBERS at intake
    # and never reaches the reader.
    "تحليل\nهل نغلق الصفقة عند الهدف؟\nتحقق الهدف",
    "تحليل\nهل نغلق الصفقة؟\nتم تحقيق الهدف",
    "تحليل السوق\nهل نغلق الصفقة عند الهدف؟\nتحقق الهدف",
])
def test_analysis_closing_question_with_arabic_target_line_reaches_reader(text):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=text, metadata_json={}, validation_status="STAGED",
                              source_message_timestamp=AT)
    # None sends the post to the reader/ordinary path before any exclusion;
    # it stays in the denominator with no claim/update/analysis label and
    # no claimed target to link or compare.
    assert audit._initial_item(receipt, now=AT + timedelta(days=2)) is None
    label = audit._audit_classification(text)
    assert label["kind"] == "REVIEW_REQUIRED"
    assert label["claimed_target_index"] is None and label["claim_comparison"] is None


@pytest.mark.parametrize("text,reason", [
    # Plain analysis with no condition/question keeps its excluded label:
    # suppressing analysis is scoped to the non-statement veto only.
    ("تحليل السوق دون أرقام واضحة", "ANALYSIS_WITHOUT_NUMBERS"),
    ("تحليل\nتحقق الهدف", "SUCCESS_CLAIM"),
])
def test_plain_analysis_and_unquestioned_target_line_stay_excluded(text, reason):
    from types import SimpleNamespace
    receipt = SimpleNamespace(raw_text=text, metadata_json={}, validation_status="STAGED",
                              source_message_timestamp=AT)
    state, initial_reason, label = audit._initial_item(receipt, now=AT + timedelta(days=2))
    assert state.value == "EXCLUDED" and initial_reason == reason
    assert label["kind"] == reason


@pytest.mark.asyncio
async def test_analysis_closing_question_is_read_and_kept_in_denominator(isolated):
    from types import SimpleNamespace
    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id
    question = "تحليل\nهل نغلق الصفقة عند الهدف؟\nتحقق الهدف"
    posts = (
        PublicPostSnapshot(1, AT, RAW, False, False),
        PublicPostSnapshot(101, AT + timedelta(hours=2), question, False, False, reply_to_message_id=1),
        PublicPostSnapshot(102, AT + timedelta(hours=2), "في حاله الإغلاق\nTP1 hit", False, False,
                           reply_to_message_id=1),
        PublicPostSnapshot(103, AT + timedelta(hours=2), "Trade closed\nResult: +6%\nExit: 120", False, False,
                           reply_to_message_id=1),
    )

    def snapshot(source, *, on_progress, limits=None):
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), posts, 1, True)

    read_texts = []

    async def extractor(text, actor):
        read_texts.append(text)
        return await fixture_reader(text, actor) if text == RAW else (SimpleNamespace(outcome="NON_SIGNAL"), None)

    await audit.execute_public_audit(key, sessions=isolated, read_source=snapshot,
                                     extractor=extractor, provider=PriceFixture())
    with isolated() as session:
        result = audit.public_audit_status(session, actor_id=1, audit_id=key)
    items = {item["message_id"]: item for item in result["items"]}
    # The analytical closing question reached the reader itself instead of
    # being excluded at intake and only relabelled by the link pass.
    assert question in read_texts
    item = items["101"]
    assert item["state"] == "NON_AUDITABLE"
    assert item.get("classification") not in {"SUCCESS_CLAIM", "UPDATE", "ANALYSIS_WITHOUT_NUMBERS"}
    for field in ("linked_message_id", "claim_vs_replay", "claim_target_hit_at",
                  "claim_unresolved_reason", "claimed_target_index"):
        assert field not in item
    assert result["report"]["observed"] == 4
    assert result["report"]["excluded"] == 0
    assert result["report"]["denominator"] == 4


def test_public_profit_separate_waiting_status_is_not_a_closing_condition():
    assert audit._public_profit_claim("#BTCUSDT #ETHUSDT\nتم تحقيق ربح في بعضها والبقية في الانتظار")


def test_regular_public_audit_price_fixture_has_valid_ohlc():
    candles, _ = PriceFixture().fetch()
    assert all(c.low <= min(c.open, c.close) <= max(c.open, c.close) <= c.high for c in candles)


@pytest.mark.asyncio
async def test_duplicate_success_claim_remains_visible_without_a_second_proven_hit(isolated):
    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id

    def snapshot(source, *, on_progress, limits=None):
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), (
            PublicPostSnapshot(1, AT, RAW, False, False),
            PublicPostSnapshot(2, AT + timedelta(hours=2), "TP1 hit", False, False, reply_to_message_id=1),
            PublicPostSnapshot(3, AT + timedelta(hours=3), "TP1 hit", False, False, reply_to_message_id=1),
        ), 1, True)

    await audit.execute_public_audit(key, sessions=isolated, read_source=snapshot,
                                     extractor=fixture_reader, provider=PriceFixture())
    with isolated() as session:
        result = audit.public_audit_status(session, actor_id=1, audit_id=key)
    items = {item["message_id"]: item for item in result["items"]}
    duplicate = next(item for item in items.values() if item["reason"] == "DUPLICATE_TEXT")
    first = next(item for item in items.values() if item["reason"] == "SUCCESS_CLAIM")
    assert first["claim_vs_replay"] == "ORIGINAL_REPLAY_TP1_HIT" and first["claim_target_hit_at"]
    assert duplicate["classification"] == "SUCCESS_CLAIM"
    assert duplicate["claim_vs_replay"] == "ORIGINAL_NOT_VERIFIED"
    assert duplicate["claim_unresolved_reason"] == "CLAIM_DUPLICATE_TEXT"
    assert "claim_target_hit_at" not in duplicate
    assert result["report"]["coverage"] == {"numerator": 1, "denominator": 1}


@pytest.mark.asyncio
async def test_reader_contract_failure_is_saved_per_post_and_does_not_stop_next_post(isolated):
    from capitalguard.application.services.historical_ai_routing import NON_SIGNAL, PROVIDER_FAILURE, RoutingDecision

    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id

    posts = (
        PublicPostSnapshot(29, AT, "#ISLAND", False, False),
        PublicPostSnapshot(28, AT, "رسالة عامة عن السوق", False, False),
        PublicPostSnapshot(27, AT, "رد على أخبار السوق", False, False),
        PublicPostSnapshot(26, AT, None, False, False),
        PublicPostSnapshot(25, None, "غياب وقت النشر", False, False),
    )
    calls = []

    def snapshot(source, *, on_progress, limits=None):
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), posts, 1, True)

    async def extractor(body, _actor):
        calls.append(body)
        n = len(calls)
        outcome, failure = [(NON_SIGNAL, "AI_MALFORMED_OUTPUT"), (PROVIDER_FAILURE, "AI_DEADLINE"), (NON_SIGNAL, "AI_NO_SIGNAL")][n - 1]
        return RoutingDecision(outcome, False, "UNPARSED", "fixture", {}, failure), None

    await audit.execute_public_audit(key, sessions=isolated, read_source=snapshot, extractor=extractor)
    assert calls == [post.raw_text for post in posts[:3]]
    with isolated() as session:
        saved = audit.public_audit_status(session, actor_id=1, audit_id=key)
        assert saved["phase"] == "FINISHED"
        assert saved["report"]["coverage"] == {"numerator": 0, "denominator": 5}
        assert [(r["reason"], r["audit_detail"]) for r in saved["items"]] == [
            ("EXTRACTION_UNAVAILABLE", "READER_OUTPUT_UNUSABLE"),
            ("EXTRACTION_UNAVAILABLE", "READER_TIMED_OUT"),
            ("STANDALONE_LEVELS_NOT_PROVEN", "READER_NO_STANDALONE_PLAN"),
            ("TEXT_OR_TIMESTAMP_UNAVAILABLE", "PUBLIC_TEXT_MISSING"),
            ("TEXT_OR_TIMESTAMP_UNAVAILABLE", "PUBLISH_TIME_MISSING"),
        ]
        assert all(r["price_source"] is None and "replay_activated_at" not in r for r in saved["items"])
        assert session.scalars(select(HistoricalReplayRun)).first() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,reason,first,second", [
    ("SINGLE_TRUTH_READER_DISABLED", "EXTRACTION_UNAVAILABLE", "READER_NOT_AVAILABLE", "READ_SKIPPED_UNAVAILABLE"),
    # AI_PROVIDER_RATE_LIMITED no longer stops the sample (receipt 838):
    # it pauses and retries, covered in test_channel_audit_processing_batch.
])
async def test_explicit_reader_stop_marks_which_subsequent_posts_never_reached_it(isolated, failure, reason, first, second):
    from capitalguard.application.services.historical_ai_routing import PROVIDER_FAILURE, RoutingDecision

    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id

    def snapshot(source, *, on_progress, limits=None):
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), (
            PublicPostSnapshot(33, AT, "#AAA", False, False),
            PublicPostSnapshot(32, AT, "#BBB", False, False),
        ), 1, True)

    called = []

    async def extractor(body, _actor):
        called.append(body)
        return RoutingDecision(PROVIDER_FAILURE, False, "UNPARSED", "fixture", {}, failure), None

    await audit.execute_public_audit(key, sessions=isolated, read_source=snapshot, extractor=extractor)
    assert called == ["#AAA"]
    with isolated() as session:
        saved = audit.public_audit_status(session, actor_id=1, audit_id=key)
        assert saved["report"]["coverage"] == {"numerator": 0, "denominator": 2}
        assert [(item["reason"], item["audit_detail"]) for item in saved["items"]] == [(reason, first), (reason, second)]
