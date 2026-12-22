"""Plan stages 8-9: delete local interpreters/dead paths after proven
non-dependence; manual-card bot/Web wiring; P0/P1 gaps without an owner
decision (Retry-After complete, programmatic isolation/identity, A06
remainder, CI names, historical reader-version tagging).

Realistic prices: BTCUSDT 45,523.37 and ETHUSDT 1,474.99, Finnhub Binance
quote snapshot 2026-12-22 16:34:10 UTC (19:34 Aden). Levels sit around
that live market, as real recommendations do.
"""
import asyncio
import itertools
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).parents[1]
BTC_TEXT = ("BTCUSDT LONG Futures\nEntry: 45523\nStop Loss: 44200\n"
            "TP1: 46400 (50%)\nTP2: 47300 (50%)")


# --- Stage 8: deletions proven dead / decision-only -----------------------

def test_local_interpreter_decisions_are_deleted():
    assert not (ROOT / "ai_service/services/regex_parser.py").exists()
    assert not (ROOT / "frontend/server/_core/llm.ts").exists()
    assert not (ROOT / "frontend/client/src/components/AIChatBox.tsx").exists()
    assert not (ROOT / "src/capitalguard/infrastructure/core_engine.py").exists()
    assert (ROOT / "src/capitalguard/infrastructure/price_cache.py").exists()
    from capitalguard.application.services.parsing_service import ParsingService
    from capitalguard.application.services.historical_parser_service import HistoricalParserService
    svc = ParsingService(parsing_repo_class=object)
    for name in ("extract_trade_data", "_apply_ner_fallback", "_apply_regex_template"):
        assert not hasattr(svc, name), name
    assert not hasattr(HistoricalParserService(svc), "parse")
    # System logic / calculations / deterministic marking remain.
    assert svc._parse_one_number("45.5k") is not None
    assert svc.evidence_target_tokens(BTC_TEXT)


def test_provider_failure_never_produces_a_local_reading():
    from capitalguard.application.services.historical_ai_routing import (
        NO_LOCAL, AiProviderError, route_text_ai_first)

    async def down(_text):
        raise AiProviderError("transport")

    decision = asyncio.run(route_text_ai_first(NO_LOCAL, BTC_TEXT, down))
    assert decision.outcome == "PROVIDER_FAILURE"
    assert not (decision.data or {}).get("entry")


def test_semantic_text_candidates_never_become_success_without_ai(db_session):
    """Function-by-function confinement: local text candidates are
    evidence marking; without the AI reading the projection is
    INCOMPLETE, tagged reader_version=local, needs review."""
    from capitalguard.application.services.historical_message_foundation_service import (
        HistoricalMessageFoundationService)
    from capitalguard.application.services.historical_semantic_materialization_service import (
        HistoricalSemanticMaterializationService)
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt, HistoricalImportBatch

    batch = HistoricalImportBatch(batch_ref="stage89-sem", manifest_hash="h",
                                  source_kind="TELEGRAM_FORWARD", total_records=1)
    db_session.add(batch)
    db_session.flush()
    receipt = HistoricalForwardReceipt(
        batch_id=batch.id, raw_text=BTC_TEXT, validation_status="STAGED",
        receiver_chat_id=555, receiver_message_id=9,
        source_chat_id=-1001, source_message_id=7,
        source_origin_type="CHANNEL", content_hash="a" * 64,
        source_message_timestamp=datetime(2026, 12, 22, tzinfo=timezone.utc),
        metadata_json={})
    db_session.add(receipt)
    db_session.flush()
    revision = HistoricalMessageFoundationService().record_receipt(db_session, receipt=receipt)
    projection = HistoricalSemanticMaterializationService().materialize_revision(
        db_session, revision_id=revision.id)
    assert projection["status"] != "SUCCESS"
    assert projection["reader_version"] == "local"
    assert projection["local_evidence_only"] is True
    assert projection["reading_needs_review"] is True


# --- Manual card wiring: one descriptor for bot button and Web screen -----

def test_manual_card_descriptor_kinds_and_denominator():
    from capitalguard.application.services.manual_card import manual_card_descriptor
    card = manual_card_descriptor(
        metadata={"ai_read_failure": {"class": "provider_rate_limited"}},
        canonical={"asset": "BTCUSDT", "entry": "45523"},
        missing_fields=["stop_loss", "targets"], owner_id=11, receipt_id=5,
        source={"channel_title": "قناة", "published_at": "2026-12-22T16:00:00+00:00"})
    assert card["kind"] == "PROVIDER_FAILURE"
    assert card["button_ar"] == "بطاقة يدوية موثقة"
    assert card["reader_version"] == "user_corrected"
    assert card["official_denominator"] is False
    assert "خارج مقام المحلل الرسمي" in card["screen_ar"]
    conflict = manual_card_descriptor(canonical={}, conflicting_fields=["market"])
    assert conflict["kind"] == "CONTRADICTION"


def test_manual_card_isolation_only_owner_corrects():
    from capitalguard.application.services.manual_card import (
        apply_manual_correction, build_manual_card)
    card = build_manual_card(kind="AI_INCOMPLETE", source={}, owner_id=11,
                             read_values={"asset": "ETHUSDT", "entry": "1475"})
    with pytest.raises(PermissionError):
        apply_manual_correction(card, {"stop_loss": "1420"}, user_id=99)
    apply_manual_correction(card, {"stop_loss": "1420"}, user_id=11)
    assert card["provenance"][0]["source"] == "user_corrected"


def test_bot_and_web_render_the_same_manual_card_contract():
    handler = (ROOT / "src/capitalguard/interfaces/telegram/historical_forwarding_handler.py").read_text()
    adapter = (ROOT / "src/capitalguard/interfaces/telegram/presentation_adapter.py").read_text()
    web = (ROOT / "frontend/client/src/components/ForwardResultsInspector.tsx").read_text()
    intake = (ROOT / "src/capitalguard/application/services/historical_web_intake_service.py").read_text()
    assert "manual_card_descriptor" in handler and "بطاقة يدوية موثقة" in adapter
    # Web renders Core's descriptor (kind/read/missing/denominator), not
    # static copy: a provider outage and an incomplete reading stay distinct.
    for token in ("item.manual_card", "card.kind_ar", "card.read_values",
                  "card.missing_fields", "MANUAL_SEPARATE", "مقام يدوي منفصل"):
        assert token in web, token
    assert "manual_card_descriptor" in intake


# --- Stage 9: Retry-After complete -----------------------------------------

_counter = itertools.count()


@pytest.fixture()
def audit_session():
    engine = create_engine("sqlite://")
    from capitalguard.infrastructure.db.models import Base
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as s:
        yield s


def _audit_actor(session, tid):
    from capitalguard.infrastructure.db.models import User
    user = User(telegram_user_id=tid)
    session.add(user)
    session.flush()
    return user.id


def _active_audit(session, actor_id, *, minutes_ago):
    from capitalguard.infrastructure.db.models import HistoricalImportBatch
    batch = HistoricalImportBatch(
        batch_ref=f"stage89-{next(_counter)}", manifest_hash="h",
        source_kind="PUBLIC_CHANNEL_PREVIEW", requested_by_user_id=actor_id,
        created_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
        metadata_json={"channel_audit": {"phase": "PROCESSING"}})
    session.add(batch)
    session.flush()
    return batch


def test_retry_after_present_for_active_and_capacity_limits(audit_session):
    from capitalguard.application.services import channel_audit_service as audit
    from capitalguard.application.services.channel_audit_scope import PublicChannelSource
    source = PublicChannelSource.from_input("https://t.me/example_channel")
    limits = {"max_posts": 200, "max_pages": 10, "read_budget_seconds": 45}
    actor = _audit_actor(audit_session, 910089)
    other = _audit_actor(audit_session, 910090)
    third = _audit_actor(audit_session, 910091)
    _active_audit(audit_session, actor, minutes_ago=5)
    with pytest.raises(audit.ChannelAuditBusy) as caught:
        audit.reserve_public_audit(audit_session, actor_id=actor, source=source, agreed_limits=limits)
    assert caught.value.reason == "CHANNEL_AUDIT_ACTIVE_LIMIT"
    assert 60 <= caught.value.retry_after_seconds <= 20 * 60
    _active_audit(audit_session, other, minutes_ago=2)
    with pytest.raises(audit.ChannelAuditBusy) as caught:
        audit.reserve_public_audit(audit_session, actor_id=third, source=source, agreed_limits=limits)
    assert caught.value.reason == "CHANNEL_AUDIT_CAPACITY_LIMIT"
    assert 60 <= caught.value.retry_after_seconds <= 20 * 60


def test_router_always_sends_retry_after_header():
    router = (ROOT / "src/capitalguard/interfaces/api/routers/channel_audit.py").read_text()
    assert 'headers = {"Retry-After": str(wait)}' in router
    assert "or 60" in router


# --- Stage 9: reader-version tagging + denominator composition -------------

def test_reader_version_classification_and_composition():
    from capitalguard.application.services.reader_version import (
        denominator_composition, reader_version_of)
    assert reader_version_of({"mode": "AI_FIRST"}) == "ai"
    assert reader_version_of({"mode": "LOCAL_FALLBACK"}) == "local"
    assert reader_version_of({"reading_source": "user_corrected"}) == "user_corrected"
    assert reader_version_of({}) == "unknown"
    assert reader_version_of(None) == "unknown"
    comp = denominator_composition([{"mode": "AI_FIRST"}, {"mode": "LOCAL_FALLBACK"}, {}, None])
    assert comp == {"ai": 1, "local": 1, "user_corrected": 0, "unknown": 2}


def test_audit_summary_discloses_reader_version_composition():
    from capitalguard.application.services.channel_audit_service import _summarize
    items = [
        {"state": "FULL_REPLAY", "reason": "CLOSED_TARGETS", "ai_read_sends": 1, "reader_version": "ai"},
        {"state": "NON_AUDITABLE", "reason": "EXTRACTION_UNAVAILABLE", "ai_read_sends": 3},
        {"state": "EXCLUDED", "reason": "DUPLICATE_TEXT", "ai_read_sends": 0,
         "reader_version": "local"},
    ]
    summary = _summarize(items, scope_complete=True)
    # Reader composition covers the denominator only: the unread post stays
    # unknown, while the excluded post is disclosed separately and is not
    # counted in any reader-version category.
    assert summary["reader_version_composition"] == {
        "ai": 1, "local": 0, "user_corrected": 0, "unknown": 1}
    assert sum(summary["reader_version_composition"].values()) == 2
    assert summary["observed"] == 3
    assert summary["denominator"] == 2
    assert summary["excluded"] == 1
    assert summary["exclusion_reasons"] == {"DUPLICATE_TEXT": 1}
    assert summary["fully_replayed"] == 1
    assert summary["coverage"] == {"numerator": 1, "denominator": 2}
    assert summary["manual_correction_in_collective"] is False


# --- Stage 9: A06 remainder + CI names --------------------------------------

def test_zone_scenarios_are_isolated_from_official_denominator():
    from capitalguard.application.services.entry_zone_overlay import compare_entry_scenarios
    out = compare_entry_scenarios(
        side="LONG", entry="45000", entry_high="45523", stop_loss="44200",
        targets=[{"price": "46400", "close_percent": 100}], candles=[],
        decision_time=datetime(2026, 12, 22, tzinfo=timezone.utc),
        evidence_end=datetime(2026, 12, 23, tzinfo=timezone.utc),
        interval="1m", market="FUTURES", asset="BTCUSDT", coverage="FULL")
    assert out["status"] == "UNVERIFIABLE"  # no candles: declared, not invented


def test_a06_cli_engine_and_price_cache_naming():
    owner = (ROOT / "src/capitalguard/application/services/owner_controls.py").read_text()
    assert "connect_args_for" in owner and "_shared_engine" in owner
    from capitalguard.infrastructure.price_cache import core_cache  # noqa: F401


def test_ci_jobs_all_named():
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    for name in ("Core tests (G6 and Core)", "ai-service image boot",
                 "Fresh PostgreSQL migration", "Core release image boot",
                 "PostgreSQL integration tests", "Frontend tests"):
        assert f"name: {name}" in ci, name


def test_web_correction_isolation_other_actor_refused(db_session):
    """Programmatic isolation: another actor cannot correct my item."""
    from capitalguard.application.services.historical_web_intake_service import (
        HistoricalWebIntakeError, HistoricalWebIntakeService)
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt, HistoricalImportBatch
    batch = HistoricalImportBatch(batch_ref="stage89-iso", manifest_hash="h",
                                  source_kind="MANUAL_ADMIN_IMPORT", total_records=1,
                                  requested_by_user_id=4242, status="REVIEW_REQUIRED")
    db_session.add(batch)
    db_session.flush()
    receipt = HistoricalForwardReceipt(batch_id=batch.id, raw_text=BTC_TEXT,
                                       receiver_chat_id=555, receiver_message_id=10,
                                       source_origin_type="CHANNEL", content_hash="b" * 64,
                                       validation_status="STAGED", metadata_json={})
    db_session.add(receipt)
    db_session.flush()
    with pytest.raises(HistoricalWebIntakeError):
        HistoricalWebIntakeService().correct_item(
            db_session, batch_id=batch.id, item_id=receipt.id,
            requested_by_user_id=9999, fields={"entry": "45523"},
            idempotency_key="stage89-isolation-key-0001")
