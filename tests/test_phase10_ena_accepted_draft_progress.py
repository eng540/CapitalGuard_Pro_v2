"""Phase 10 / ENA (receipt 688): a re-forward whose shared revision draft was
already ACCEPTED by an earlier attempt must progress on the fresh complete
reading, not stay STAGED behind the generic reason. Drafts a reviewer closed
against progression (REJECTED / SUPERSEDED / CANCELLED) block by name, and
every named block reason renders its own Arabic line, never the generic one.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select

from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256
from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
from capitalguard.application.services.historical_market_replay_service import MarketCandle
from capitalguard.application.services.historical_message_foundation_service import HistoricalMessageFoundationService
from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.infrastructure.db.models import (
    ChannelCatalog,
    HistoricalForwardReceipt,
    HistoricalRecommendationDraft,
    HistoricalSignal,
    HistoricalSignalMaterialization,
)
from capitalguard.interfaces.telegram.presentation_adapter import (
    _partial_reason_line,
    build_single_result_card,
)

SRC = datetime(2026, 12, 12, 7, 53, 6, tzinfo=timezone.utc)
TEXT = ("ENA Long \n\nLev - 5x\n\n\U0001f4a0 Entry 1 -\u00a0 0.1 CMP (50%) \n\n"
        "\U0001f4a0 Entry 2 -\u00a0 0.094  (50%) \n\n"
        "\U0001f3af Targets\u00a0 - 0.106 - 0.112 - 0.12 - 0.15 (25% Each)\n\n"
        "\u26d4\ufe0f Stoploss - H1 close below $0.087\n\n@CryptoSignals")
GENERIC = "تعذّر تأكيد مطابقة القيم"


def _reading(shares):
    return {"side": "LONG", "asset": "ENAUSDT", "entry": "0.1",
            "targets": [{"price": p, "pct_observed": shares, "close_percent": 25.0 if shares else None}
                        for p in ("0.106", "0.112", "0.12", "0.15")],
            "leverage": "5x", "stop_loss": "0.087", "entry_high": "0.094", "entry_kind": "LADDER",
            "stop_close": "1h", "entry_levels": [{"price": "0.1", "weight_pct": "50"},
                                                 {"price": "0.094", "weight_pct": "50"}]}


def _record(shares):
    r = _reading(shares)
    return {"mode": "AI_FIRST", "outcome": "AI_PARSED", "final_reading": r,
            "raw_text_sha256": raw_text_sha256(TEXT),
            "contract": {"fields": {k: {"status": "EXTRACTED", "value": r.get(k)}
                                    for k in ("side", "asset", "entry", "leverage", "stop_loss")},
                         "missing": [], "conflicting": []},
            "gate": {"applied": False, "unverified": []}}


class FakeProvider:
    def fetch(self, **kwargs):
        return [MarketCandle(asset="ENAUSDT", market="Futures",
                             open_time=SRC + timedelta(minutes=i),
                             open=Decimal("0.1"), high=Decimal("0.107"),
                             low=Decimal("0.099"), close=Decimal("0.106"),
                             volume=Decimal("1"), data_source="FAKE")
                for i in range(5)], "fake://x"


def _catalog(db):
    catalog = ChannelCatalog(telegram_channel_id=-1001791805388, channel_code="PREMIUM",
                             public_ref="PREMIUM", title="Premium Club", is_active=True)
    db.add(catalog)
    db.flush()
    return catalog


def _forward(db, catalog, shares, receiver_msg, reading=None, user=77):
    batch = HistoricalSignalService().create_import_batch(
        db, source_kind="TELEGRAM_FORWARD", manifest=[{"message_id": 6839}],
        channel_catalog_id=catalog.id,
        metadata={"mode": "AUTO", "source_chat_id": catalog.telegram_channel_id,
                  "claim_status": "UNCLAIMED", "canonical_channel_catalog_id": catalog.id,
                  "discovery_source": "DIRECT_FORWARD"})
    batch.status = "DRY_RUN"
    batch.requested_by_user_id = user
    batch.total_records = 1
    batch.accepted_records = 1
    receipt = HistoricalForwardReceipt(
        batch_id=batch.id, forwarding_user_id=user, receiver_chat_id=700,
        receiver_message_id=receiver_msg, source_chat_id=catalog.telegram_channel_id,
        source_message_id=6839, source_message_revision=0, source_origin_type="CHANNEL",
        source_message_timestamp=SRC, raw_text=TEXT,
        content_hash=HistoricalForwardingService._source_content_hash(TEXT, {}),
        validation_status="STAGED",
        metadata_json={"event_kind": "INITIAL_SIGNAL", "intake_mode": "DIRECT_AUTO",
                       "ai_routing": _record(shares),
                       "decision_reading": reading if reading is not None else _reading(shares)})
    db.add(receipt)
    db.flush()
    revision = HistoricalMessageFoundationService().record_receipt(db, receipt=receipt)
    HistoricalSemanticMaterializationService().materialize_revision(
        db, revision_id=revision.id, default_market="FUTURES")
    db.flush()
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db, batch_id=batch.id, replay_end=SRC + timedelta(minutes=10), limit=5, provider=FakeProvider())
    return receipt, result


def _draft(db):
    return db.execute(select(HistoricalRecommendationDraft)).scalars().first()


def test_ena_reforward_with_previously_accepted_draft_progresses(db_session):
    catalog = _catalog(db_session)
    first, first_result = _forward(db_session, catalog, shares=False, receiver_msg=15000)
    assert first_result["progressed"] == 1
    draft = _draft(db_session)
    assert draft is not None and draft.status == "ACCEPTED"

    # ENA receipt 688 shape: fresh complete reading (shares observed) on a
    # re-forward of the same source message, draft already ACCEPTED.
    second, second_result = _forward(db_session, catalog, shares=True, receiver_msg=15390)
    item = second_result["items"][0]
    assert item["materialization_status"] == "MATERIALIZED", item
    assert second_result["progressed"] == 1 and second_result["review_required"] == 0
    assert second.validation_status != "STAGED"
    assert second.evidence_id is not None
    # The existing acceptance record is never overwritten by the re-forward.
    assert _draft(db_session).status == "ACCEPTED"
    # The simulation input is the fresh complete reading, not the earlier
    # incomplete one: weighted entry, 25% observed share per target, H1 stop.
    signal = db_session.get(HistoricalSignal, item["signal_id"])
    assert signal is not None
    materialization = db_session.execute(
        select(HistoricalSignalMaterialization).where(
            HistoricalSignalMaterialization.signal_id == signal.id)).scalar_one()
    # Original record untouched: its stored targets still carry no shares.
    assert [t.get("close_percent") for t in signal.targets] == [None, None, None, None]
    # Measurement reprocessed from the fresh reading, lineage declared,
    # duplicate outside the denominator.
    assert item["reprocess_lineage"]["denominator"] == 0
    assert item["reprocess_lineage"]["shares_pct"] == ["25.0"] * 4
    assert [t["close_percent"] for t in item["reprocess_targets"]] == [25.0] * 4
    assert item["reprocess_entry_levels"] == [
        {"price": "0.1", "weight_pct": "50"}, {"price": "0.094", "weight_pct": "50"}]
    measurement = item["measurement"]
    assert measurement["shares_axis"]["status"] == "COMPLETE"
    assert [t["share_pct"] for t in measurement["shares_axis"]["targets"]] == ["25"] * 4
    assert measurement["result_contract"]["denominator"] == 0
    assert (materialization.provenance_json or {}).get("stop_close") == "1h"
    assert [(lv["price"], lv["weight_pct"]) for lv in measurement["entry_levels"]] == [
        ("0.10", "50.00"), ("0.094", "50.00")]


def test_ena_accepted_draft_without_evidence_materializes_fresh_reading(db_session):
    """Live receipt-688 shape: earlier attempt accepted the shared draft but
    never created evidence/materialization; the re-forward's fresh complete
    reading is what materializes and is measured."""
    catalog = _catalog(db_session)
    # Stage the first attempt without auto-progress: revision + draft only.
    batch = HistoricalSignalService().create_import_batch(
        db_session, source_kind="TELEGRAM_FORWARD", manifest=[{"message_id": 6839}],
        channel_catalog_id=catalog.id,
        metadata={"mode": "AUTO", "source_chat_id": catalog.telegram_channel_id,
                  "claim_status": "UNCLAIMED", "canonical_channel_catalog_id": catalog.id,
                  "discovery_source": "DIRECT_FORWARD"})
    batch.status = "DRY_RUN"
    batch.requested_by_user_id = 77
    batch.total_records = 1
    batch.accepted_records = 1
    first = HistoricalForwardReceipt(
        batch_id=batch.id, forwarding_user_id=77, receiver_chat_id=700,
        receiver_message_id=15000, source_chat_id=catalog.telegram_channel_id,
        source_message_id=6839, source_message_revision=0, source_origin_type="CHANNEL",
        source_message_timestamp=SRC, raw_text=TEXT,
        content_hash=HistoricalForwardingService._source_content_hash(TEXT, {}),
        validation_status="STAGED",
        metadata_json={"event_kind": "INITIAL_SIGNAL", "intake_mode": "DIRECT_AUTO",
                       "ai_routing": _record(False), "decision_reading": _reading(False)})
    db_session.add(first)
    db_session.flush()
    revision = HistoricalMessageFoundationService().record_receipt(db_session, receipt=first)
    HistoricalSemanticMaterializationService().materialize_revision(
        db_session, revision_id=revision.id, default_market="FUTURES")
    db_session.flush()
    draft = _draft(db_session)
    assert draft is not None
    draft.status = "ACCEPTED"
    # Live receipt-689 shape: a documented correction on the shared draft and
    # leverage 5x with no written market — Futures is inferred, not blocked
    # as "market unspecified".
    draft.override_json = {"actor_type": "USER_CORRECTION", "fields": {"leverage": "5x"}}
    db_session.flush()
    assert db_session.execute(select(HistoricalSignalMaterialization)).scalars().first() is None

    second, result = _forward(db_session, catalog, shares=True, receiver_msg=15390)
    item = result["items"][0]
    assert item["materialization_status"] == "MATERIALIZED", item
    assert second.evidence_id is not None
    signal = db_session.get(HistoricalSignal, item["signal_id"])
    assert [t.get("close_percent") for t in signal.targets] == [25.0, 25.0, 25.0, 25.0]
    assert all(t.get("pct_observed") is True for t in signal.targets)
    materialization = db_session.execute(
        select(HistoricalSignalMaterialization).where(
            HistoricalSignalMaterialization.signal_id == signal.id)).scalar_one()
    assert (materialization.provenance_json or {}).get("stop_close") == "1h"
    assert (materialization.provenance_json or {}).get("entry_levels") == [
        {"price": "0.1", "weight_pct": "50"}, {"price": "0.094", "weight_pct": "50"}]
    assert item["measurement"]["shares_axis"]["status"] == "COMPLETE"
    assert str(signal.market).upper() == "FUTURES"
    # Inferred from leverage, never attributed to the written text.
    assert (materialization.provenance_json or {}).get("market_source") == "INFERRED_FROM_LEVERAGE"
    assert item["market_source"] == "INFERRED_FROM_LEVERAGE"
    contract = item["measurement"]["result_contract"]
    assert contract["market_basis"] == "INFERRED_FROM_LEVERAGE"
    # Re-forward after registration (duplicate path) keeps the same basis.
    resolution = HistoricalForwardingService()._duplicate_resolution(
        db_session, source_chat_id=catalog.telegram_channel_id, source_message_id=6839,
        requesting_user_id=77, fresh_reading=_reading(True))
    assert resolution is not None
    dup_contract = resolution["replay"]["measurement"]["result_contract"]
    assert dup_contract["market_basis"] == "INFERRED_FROM_LEVERAGE"
    assert resolution["replay"]["market_source"] == "INFERRED_FROM_LEVERAGE"


def test_plan_mismatch_never_inherits_old_events(db_session):
    """Same target prices, different entry weights: old simulated events must
    not be re-measured as if from the fresh plan; reuse is named instead."""
    catalog = _catalog(db_session)
    _forward(db_session, catalog, shares=False, receiver_msg=15000)
    fresh = _reading(True)
    fresh["entry_levels"] = [{"price": "0.1", "weight_pct": "70"},
                             {"price": "0.094", "weight_pct": "30"}]
    second, result = _forward(db_session, catalog, shares=True, receiver_msg=15390, reading=fresh)
    item = result["items"][0]
    assert item["materialization_status"] == "MATERIALIZED"
    assert "reprocess_lineage" not in item
    assert item["record_reuse"] == "PRE_EXISTING_MATERIALIZATION_PLAN_MISMATCH"
    assert item["measurement"]["shares_axis"]["status"] == "UNKNOWN"
    signal = db_session.get(HistoricalSignal, item["signal_id"])
    assert [t.get("close_percent") for t in signal.targets] == [None, None, None, None]
    # The final card names the measurement as a different previous plan.
    card = build_single_result_card(
        {"asset": "ENAUSDT", "side": "LONG", "entry": "0.1", "stop_loss": "0.087",
         "targets": [{"price": p, "close_percent": 25.0}
                     for p in ("0.106", "0.112", "0.12", "0.15")]},
        temporal_route="HISTORICAL_CANDIDATE",
        replay_result=item,
    )
    assert "نتيجة خطة سابقة مختلفة" in card.text
    assert "لم تُحاكَ القراءة الحالية" in card.text


def test_rejected_draft_blocks_by_name(db_session):
    catalog = _catalog(db_session)
    _forward(db_session, catalog, shares=False, receiver_msg=15000)
    draft = _draft(db_session)
    draft.status = "REJECTED"
    db_session.flush()
    second, result = _forward(db_session, catalog, shares=True, receiver_msg=15390)
    item = result["items"][0]
    assert item["materialization_status"] == "BLOCKED"
    assert item["reason"] == "AUTO_PROGRESS_BLOCKED:DRAFT_REJECTED"
    assert second.validation_status == "STAGED" and second.evidence_id is None


def test_superseded_draft_blocks_by_name(db_session):
    catalog = _catalog(db_session)
    _forward(db_session, catalog, shares=False, receiver_msg=15000)
    draft = _draft(db_session)
    draft.status = "SUPERSEDED"
    db_session.flush()
    second, result = _forward(db_session, catalog, shares=True, receiver_msg=15390)
    item = result["items"][0]
    assert item["materialization_status"] == "BLOCKED"
    assert item["reason"] == "AUTO_PROGRESS_BLOCKED:DRAFT_SUPERSEDED"
    assert second.validation_status == "STAGED" and second.evidence_id is None


def test_named_block_reasons_never_render_generic():
    reasons = [
        "AUTO_PROGRESS_BLOCKED:DRAFT_REJECTED",
        "AUTO_PROGRESS_BLOCKED:DRAFT_SUPERSEDED",
        "AUTO_PROGRESS_BLOCKED:DRAFT_REVIEW_REQUIRED",
        "AUTO_PROGRESS_BLOCKED:CANDIDATE_PROVENANCE_INCOMPLETE",
        "AUTO_PROGRESS_BLOCKED:CANDIDATE_REVIEW_REQUIRED",
        "AUTO_PROGRESS_BLOCKED:EVIDENCE_NOT_CREATED",
        "MATERIALIZATION_BLOCKED:AI_READING_MISSING",
        "MATERIALIZATION_BLOCKED:SINGLE_TRUTH_REVIEW_REQUIRED",
        "MATERIALIZATION_BLOCKED:SEMANTIC_REVIEW_REQUIRED",
        "MATERIALIZATION_BLOCKED:DRAFT_NOT_ACCEPTED",
        "MATERIALIZATION_BLOCKED:PROVENANCE_INCOMPLETE",
    ]
    lines = [_partial_reason_line({"status": "REVIEW_REQUIRED", "reason": r}) for r in reasons]
    for reason, line in zip(reasons, lines):
        assert line.startswith("لا محاكاة بعد:"), (reason, line)
        assert GENERIC not in line, (reason, line)
    assert len(set(lines)) == len(lines)
    correction = _partial_reason_line({
        "status": "REVIEW_REQUIRED",
        "reason": "MATERIALIZATION_BLOCKED:CORRECTION_INCONSISTENT:السوق غير محدد."})
    assert "قيم التصحيح الموثق غير متسقة" in correction and GENERIC not in correction



def test_adapt_keeps_ai_reading_leverage_for_market_inference():
    """Receipt-691 layer: the non-authoritative AI_FIRST adapter dropped the
    AI reading's leverage (adapt leverage=None, caller never passed it), so
    leverage=>Futures inference never fired and the market stayed unspecified
    despite a complete reading with Lev 5x and no written market."""
    from capitalguard.application.services.historical_ai_first_adapter import adapt
    from capitalguard.application.services.historical_single_truth import projection_from_record

    out = adapt(_record(True), TEXT)
    assert out is not None
    assert out["reading"]["leverage"] == "5x"
    assert out["reading"]["market"] is None  # not written; never attributed to the text
    projection = projection_from_record(out, {}, None)
    assert projection["status"] == "SUCCESS"
    assert projection["canonical"]["market"] == "FUTURES"
    assert projection["market_resolution"] == {"value": "FUTURES", "source": "INFERRED_FROM_LEVERAGE"}


def test_ena_reforward_after_evidence_progresses_fresh_reading(db_session, monkeypatch):
    """Live receipt-691 shape: evidence for the canonical message already
    exists (an earlier attempt), the shared draft is ACCEPTED with a
    documented correction carrying leverage, and the earlier receipt's
    reading is not the authoritative direct-auto one. A fresh complete
    re-forward (Lev 5x, no written market, 25% shares) must materialize and
    simulate from the fresh reading with Futures inferred from leverage —
    not block as 'market unspecified' from the stale revision receipt."""
    from capitalguard.config import settings
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", True)
    catalog = _catalog(db_session)
    batch = HistoricalSignalService().create_import_batch(
        db_session, source_kind="TELEGRAM_FORWARD", manifest=[{"message_id": 6839}],
        channel_catalog_id=catalog.id,
        metadata={"mode": "AUTO", "source_chat_id": catalog.telegram_channel_id,
                  "claim_status": "UNCLAIMED", "canonical_channel_catalog_id": catalog.id,
                  "discovery_source": "DIRECT_FORWARD"})
    batch.status = "DRY_RUN"
    batch.requested_by_user_id = 77
    batch.total_records = 1
    batch.accepted_records = 1
    # Earlier receipt: complete values but no shares, and NOT direct-auto
    # intake, so its reading goes through the adapter path.
    first = HistoricalForwardReceipt(
        batch_id=batch.id, forwarding_user_id=77, receiver_chat_id=700,
        receiver_message_id=15000, source_chat_id=catalog.telegram_channel_id,
        source_message_id=6839, source_message_revision=0, source_origin_type="CHANNEL",
        source_message_timestamp=SRC, raw_text=TEXT,
        content_hash=HistoricalForwardingService._source_content_hash(TEXT, {}),
        validation_status="STAGED",
        metadata_json={"event_kind": "INITIAL_SIGNAL",
                       "ai_routing": _record(False), "decision_reading": _reading(False)})
    db_session.add(first)
    db_session.flush()
    revision = HistoricalMessageFoundationService().record_receipt(db_session, receipt=first)
    HistoricalSemanticMaterializationService().materialize_revision(
        db_session, revision_id=revision.id, default_market="FUTURES")
    db_session.flush()
    draft = _draft(db_session)
    assert draft is not None
    draft.status = "ACCEPTED"
    draft.override_json = {"actor_type": "USER_CORRECTION", "actor_user_id": 77,
                           "fields": {"leverage": "5x"}}
    # Earlier attempt already created evidence for the canonical message but
    # never materialized: the revision keeps pointing at the earlier receipt.
    evidence = HistoricalSignalService().ingest_evidence(
        db_session, source_kind="TELEGRAM_FORWARD", batch_id=None,
        channel_catalog_id=catalog.id, telegram_channel_id=catalog.telegram_channel_id,
        telegram_message_id=6839, message_timestamp=SRC, raw_text=TEXT)
    revision.evidence_id = evidence.id
    first.evidence_id = evidence.id
    first.validation_status = "INGESTED"
    db_session.flush()
    assert db_session.execute(select(HistoricalSignalMaterialization)).scalars().first() is None

    second, result = _forward(db_session, catalog, shares=True, receiver_msg=15428)
    item = result["items"][0]
    assert item["materialization_status"] == "MATERIALIZED", item.get("reason")
    assert result["progressed"] == 1 and result["review_required"] == 0
    signal = db_session.get(HistoricalSignal, item["signal_id"])
    assert [t.get("close_percent") for t in signal.targets] == [25.0, 25.0, 25.0, 25.0]
    assert str(signal.market).upper() == "FUTURES"
    materialization = db_session.execute(
        select(HistoricalSignalMaterialization).where(
            HistoricalSignalMaterialization.signal_id == signal.id)).scalar_one()
    # Inferred from leverage, never WRITTEN and never USER_CONFIRMED.
    assert (materialization.provenance_json or {}).get("market_source") == "INFERRED_FROM_LEVERAGE"
    assert item["market_source"] == "INFERRED_FROM_LEVERAGE"
    assert item["measurement"]["result_contract"]["market_basis"] == "INFERRED_FROM_LEVERAGE"
    assert item["measurement"]["shares_axis"]["status"] == "COMPLETE"
    # Reviewer hold 15433: the original revision link is unchanged (still
    # the earlier receipt), while the materialization records the fresh
    # receipt as the actual reading source of the measurement.
    db_session.refresh(revision)
    assert revision.receipt_id == first.id
    assert materialization.revision_id == revision.id
    assert (materialization.provenance_json or {}).get("effective_receipt_id") == second.id
    assert item["effective_receipt_id"] == second.id
    # The duplicate path retrieves the run's reading from the effective
    # (fresh) receipt, not the revision's stale earlier one: its market
    # basis and shares are the fresh complete reading's.
    resolution = HistoricalForwardingService()._duplicate_resolution(
        db_session, source_chat_id=catalog.telegram_channel_id, source_message_id=6839,
        requesting_user_id=77, fresh_reading=_reading(True))
    assert resolution is not None
    assert resolution["effective_receipt_id"] == second.id
    assert resolution["replay"]["effective_receipt_id"] == second.id
    assert resolution["replay"]["market_source"] == "INFERRED_FROM_LEVERAGE"
    dup_measurement = resolution["replay"]["measurement"]
    assert dup_measurement["result_contract"]["market_basis"] == "INFERRED_FROM_LEVERAGE"
    assert dup_measurement["shares_axis"]["status"] == "COMPLETE"
    assert [t["share_pct"] for t in dup_measurement["shares_axis"]["targets"]] == ["25"] * 4
    # Stored-item retrieval for the fresh receipt finds its run too.
    stored = HistoricalForwardingService._item_from_db(db_session, second)
    assert stored["materialization_status"] == "MATERIALIZED"
    assert stored["effective_receipt_id"] == second.id


def _staged_first_attempt(db, catalog, *, correction_fields, correction_actor=77):
    """Earlier attempt: accepted shared draft with a documented correction,
    evidence exists, revision still points at the earlier receipt."""
    batch = HistoricalSignalService().create_import_batch(
        db, source_kind="TELEGRAM_FORWARD", manifest=[{"message_id": 6839}],
        channel_catalog_id=catalog.id,
        metadata={"mode": "AUTO", "source_chat_id": catalog.telegram_channel_id,
                  "claim_status": "UNCLAIMED", "canonical_channel_catalog_id": catalog.id,
                  "discovery_source": "DIRECT_FORWARD"})
    batch.status = "DRY_RUN"
    batch.requested_by_user_id = correction_actor
    batch.total_records = 1
    batch.accepted_records = 1
    first = HistoricalForwardReceipt(
        batch_id=batch.id, forwarding_user_id=correction_actor, receiver_chat_id=700,
        receiver_message_id=15000, source_chat_id=catalog.telegram_channel_id,
        source_message_id=6839, source_message_revision=0, source_origin_type="CHANNEL",
        source_message_timestamp=SRC, raw_text=TEXT,
        content_hash=HistoricalForwardingService._source_content_hash(TEXT, {}),
        validation_status="STAGED",
        metadata_json={"event_kind": "INITIAL_SIGNAL",
                       "ai_routing": _record(False), "decision_reading": _reading(False)})
    db.add(first)
    db.flush()
    revision = HistoricalMessageFoundationService().record_receipt(db, receipt=first)
    HistoricalSemanticMaterializationService().materialize_revision(
        db, revision_id=revision.id, default_market="FUTURES")
    db.flush()
    draft = _draft(db)
    assert draft is not None
    draft.status = "ACCEPTED"
    draft.override_json = {"actor_type": "USER_CORRECTION", "actor_user_id": correction_actor,
                           "fields": correction_fields}
    evidence = HistoricalSignalService().ingest_evidence(
        db, source_kind="TELEGRAM_FORWARD", batch_id=None,
        channel_catalog_id=catalog.id, telegram_channel_id=catalog.telegram_channel_id,
        telegram_message_id=6839, message_timestamp=SRC, raw_text=TEXT)
    revision.evidence_id = evidence.id
    first.evidence_id = evidence.id
    first.validation_status = "INGESTED"
    db.flush()
    return first, revision


def test_correction_market_not_user_confirmed_for_other_account(db_session, monkeypatch):
    """Reviewer warning 15433: a documented correction's market belongs to
    its actor. Another account's fresh forward of the same message must not
    inherit it as USER_CONFIRMED; leverage infers Futures instead. The
    actor's own forward keeps USER_CONFIRMED."""
    from capitalguard.config import settings
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", True)
    catalog = _catalog(db_session)
    first, revision = _staged_first_attempt(
        db_session, catalog,
        correction_fields={"market": "FUTURES", "leverage": "5x"}, correction_actor=77)
    # Different account (88) re-forwards the same canonical message.
    second, result = _forward(db_session, catalog, shares=True, receiver_msg=15428, user=88)
    item = result["items"][0]
    assert item["materialization_status"] == "MATERIALIZED", item.get("reason")
    signal = db_session.get(HistoricalSignal, item["signal_id"])
    assert str(signal.market).upper() == "FUTURES"
    materialization = db_session.execute(
        select(HistoricalSignalMaterialization).where(
            HistoricalSignalMaterialization.signal_id == signal.id)).scalar_one()
    assert (materialization.provenance_json or {}).get("market_source") == "INFERRED_FROM_LEVERAGE"
    assert item["market_source"] == "INFERRED_FROM_LEVERAGE"
    assert item["measurement"]["result_contract"]["market_basis"] == "INFERRED_FROM_LEVERAGE"
    assert (materialization.provenance_json or {}).get("effective_receipt_id") == second.id
    db_session.refresh(revision)
    assert revision.receipt_id == first.id


def test_correction_market_user_confirmed_for_own_account(db_session, monkeypatch):
    from capitalguard.config import settings
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", True)
    catalog = _catalog(db_session)
    _staged_first_attempt(
        db_session, catalog,
        correction_fields={"market": "FUTURES", "leverage": "5x"}, correction_actor=77)
    second, result = _forward(db_session, catalog, shares=True, receiver_msg=15428, user=77)
    item = result["items"][0]
    assert item["materialization_status"] == "MATERIALIZED", item.get("reason")
    signal = db_session.get(HistoricalSignal, item["signal_id"])
    materialization = db_session.execute(
        select(HistoricalSignalMaterialization).where(
            HistoricalSignalMaterialization.signal_id == signal.id)).scalar_one()
    assert (materialization.provenance_json or {}).get("market_source") == "USER_CONFIRMED"
    assert item["market_source"] == "USER_CONFIRMED"
    assert item["measurement"]["result_contract"]["market_basis"] == "USER_CONFIRMED"
    assert (materialization.provenance_json or {}).get("effective_receipt_id") == second.id
