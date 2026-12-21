"""Deferred-read gate (AWAITING_AI_READ): one test per accepted transition T1-T8, the single-writer claim guard,
the provider/content caps, and the counters. Oversight decisions: D1 'has a read' = ai_routing record exists and is
not a provider failure; old approvals without a coverage snapshot settle to REVIEW_REQUIRED, never auto-ingest."""
import asyncio
import copy
import hashlib
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256
from capitalguard.application.services.historical_evidence_ingestion_service import HistoricalEvidenceIngestionService
from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.infrastructure.db.models import HistoricalForwardReceipt
from capitalguard.interfaces.telegram import historical_receipt_retry as rr

RAW = "#BTCUSDT LONG Entry 69000 Stop 68000 TP1 70000"


def _usable_rec(text=RAW):
    return {"mode": "SHADOW", "failure_class": None, "outcome": "AI_PARSED", "resolution": "RESOLVED",
            "unresolved_reasons": [], "raw_text_sha256": raw_text_sha256(text)}


def _failed_rec(cls="AI_PROVIDER_UNAVAILABLE"):
    return {"mode": "SHADOW", "failure_class": cls, "raw_text_sha256": raw_text_sha256(RAW)}


def _batch(db, review_extra=None, status="VALIDATED", approved=True):
    review = {"approved": approved, "reviewer_user_id": 99}
    review.update(review_extra or {})
    batch = HistoricalSignalService().create_import_batch(
        db, source_kind="TELEGRAM_FORWARD", manifest=[{"message_id": 1}], metadata={"owner_review": review})
    batch.accepted_records = 1
    batch.status = status
    db.flush()
    return batch


def _receipt(db, batch, rid=None, status="AWAITING_AI_READ", meta=None, age=900, raw=RAW, sid=77):
    r = HistoricalForwardReceipt(
        batch_id=batch.id, forwarding_user_id=99, receiver_chat_id=500, receiver_message_id=sid,
        source_chat_id=-100123, source_message_id=sid, source_message_revision=0, source_origin_type="CHANNEL",
        source_message_timestamp=datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc), raw_text=raw,
        content_hash=hashlib.sha256(raw.encode()).hexdigest(), validation_status=status,
        metadata_json=meta if meta is not None else {"ai_deferred": {"at": "2026-12-05T00:00:00+00:00"}, "ai_routing": _failed_rec()},
        created_at=datetime.now(timezone.utc) - timedelta(seconds=age))
    if rid is not None:
        r.id = rid
    db.add(r)
    db.flush()
    return r


@pytest.fixture
def rr_db(db_session, monkeypatch):
    """Route the sweeper's session_scope at the test session (commit is harmless inside the test transaction)."""
    @contextmanager
    def scope():
        yield db_session
        db_session.commit()

    monkeypatch.setattr(rr, "session_scope", scope)
    monkeypatch.setattr(rr, "_PAUSE", {"until": 0.0})
    return db_session


# ---- T1/T2: the ingestion gate ----

def test_t1_usable_read_ingests(db_session):
    batch = _batch(db_session, review_extra={"receipt_ids": [], "manifest_hash": "x"})
    _receipt(db_session, batch, status="STAGED", meta={"ai_routing": _usable_rec()})
    assert HistoricalEvidenceIngestionService().ingest_reviewed_batch(
        db_session, batch_id=batch.id, reviewer_user_id=99) == (1, 0, 0)


@pytest.mark.parametrize("meta", [
    {},                                                            # no record at all
    {"ai_routing": _failed_rec("AI_PROVIDER_RATE_LIMITED")},       # provider failure
    {"ai_routing": _failed_rec("AI_EMPTY_READ")},                  # empty read
    {"ai_routing": _failed_rec("AI_MALFORMED_OUTPUT")},            # malformed answer
    {"ai_routing": {**_usable_rec(), "raw_text_sha256": "0" * 64}},  # read for a different text
])
def test_t2_no_usable_read_defers_never_ingests(db_session, meta):
    batch = _batch(db_session)
    receipt = _receipt(db_session, batch, status="STAGED", meta=meta)
    assert HistoricalEvidenceIngestionService().ingest_reviewed_batch(
        db_session, batch_id=batch.id, reviewer_user_id=99) == (0, 0, 1)
    assert receipt.validation_status == "AWAITING_AI_READ"
    assert receipt.evidence_id is None
    assert "ai_deferred" in receipt.metadata_json


def test_t7_batch_counts_surface_deferred(db_session):
    batch = _batch(db_session)
    _receipt(db_session, batch, status="STAGED", meta={"ai_routing": _usable_rec()})
    _receipt(db_session, batch, status="STAGED", meta={}, sid=78)
    ingested, skipped, deferred = HistoricalEvidenceIngestionService().ingest_reviewed_batch(
        db_session, batch_id=batch.id, reviewer_user_id=99)
    assert (ingested, skipped, deferred) == (1, 0, 1)


# ---- T3/T4/T5: settlement after a deferred read lands ----

def _patch_shadow(monkeypatch, record):
    import capitalguard.application.services.historical_ai_shadow as sh
    import capitalguard.interfaces.telegram.historical_forwarding_handler as h

    async def fake_shadow(*a, **k):
        return record

    monkeypatch.setenv("AI_SERVICE_URL", "http://ai")
    monkeypatch.setattr(sh, "run_shadow", fake_shadow)
    monkeypatch.setattr(h, "_rematerialize_after_read", lambda rid: "REMATERIALIZED")


def test_t3_t4_deferred_receipt_auto_ingests_only_under_unchanged_approval(rr_db, monkeypatch):
    batch = _batch(rr_db)
    receipt = _receipt(rr_db, batch)
    meta = copy.deepcopy(batch.metadata_json)
    meta["owner_review"]["receipt_ids"] = [receipt.id]
    meta["owner_review"]["manifest_hash"] = batch.manifest_hash
    batch.metadata_json = meta
    # The real state at settlement time: the batch already flipped to EVIDENCE_INGESTED when the other receipts
    # ingested. The coverage and manifest checks above are what still guard this path.
    batch.status = "EVIDENCE_INGESTED"
    rr_db.commit()
    _patch_shadow(monkeypatch, _usable_rec())
    result = asyncio.run(rr.attempt(receipt.id, bot=SimpleNamespace()))
    rr_db.expire_all()
    assert result == "INGESTED", str(rr_db.get(HistoricalForwardReceipt, receipt.id).metadata_json)
    rr_db.expire_all()
    r = rr_db.get(HistoricalForwardReceipt, receipt.id)
    assert r.validation_status == "INGESTED"
    assert r.evidence_id is not None
    assert r.metadata_json["auto_ingested_after_defer"] is True


def test_t5_old_approval_without_snapshot_goes_to_review_required(rr_db, monkeypatch):
    batch = _batch(rr_db)  # owner_review carries no receipt_ids/manifest_hash, like the old 18
    receipt = _receipt(rr_db, batch)
    rr_db.commit()
    _patch_shadow(monkeypatch, _usable_rec())
    result = asyncio.run(rr.attempt(receipt.id, bot=SimpleNamespace()))
    assert result == "REVIEW_REQUIRED"
    rr_db.expire_all()
    r = rr_db.get(HistoricalForwardReceipt, receipt.id)
    assert r.validation_status == "REVIEW_REQUIRED"
    assert r.evidence_id is None
    reasons = r.metadata_json["ai_deferred_review"]["reasons"]
    assert "RECEIPT_NOT_COVERED" in reasons and "BATCH_CHANGED" in reasons


def test_t5_changed_batch_manifest_goes_to_review_required(rr_db, monkeypatch):
    batch = _batch(rr_db)
    receipt = _receipt(rr_db, batch)
    meta = copy.deepcopy(batch.metadata_json)
    meta["owner_review"]["receipt_ids"] = [receipt.id]
    meta["owner_review"]["manifest_hash"] = "stale-" + (batch.manifest_hash or "")
    batch.metadata_json = meta
    rr_db.commit()
    _patch_shadow(monkeypatch, _usable_rec())
    assert asyncio.run(rr.attempt(receipt.id, bot=SimpleNamespace())) == "REVIEW_REQUIRED"
    rr_db.expire_all()
    r = rr_db.get(HistoricalForwardReceipt, receipt.id)
    assert r.validation_status == "REVIEW_REQUIRED" and r.evidence_id is None
    assert "BATCH_CHANGED" in r.metadata_json["ai_deferred_review"]["reasons"]


def test_settle_without_usable_read_goes_to_review_required(rr_db):
    batch = _batch(rr_db)
    receipt = _receipt(rr_db, batch)
    meta = copy.deepcopy(batch.metadata_json)
    meta["owner_review"]["receipt_ids"] = [receipt.id]
    meta["owner_review"]["manifest_hash"] = batch.manifest_hash
    batch.metadata_json = meta
    rr_db.commit()
    # Directly: the stored record is still a provider failure (no read landed).
    assert rr._settle_awaiting(receipt.id) == "REVIEW_REQUIRED"
    assert "NO_USABLE_READ" in rr_db.get(HistoricalForwardReceipt, receipt.id).metadata_json["ai_deferred_review"]["reasons"]


def test_failed_deferred_try_is_not_gave_up_and_marks_class(rr_db, monkeypatch):
    batch = _batch(rr_db)
    receipt = _receipt(rr_db, batch)
    rr_db.commit()
    _patch_shadow(monkeypatch, _failed_rec("AI_PROVIDER_RATE_LIMITED"))
    assert asyncio.run(rr.attempt(receipt.id, bot=SimpleNamespace())) == "RETRY_LATER"
    rr_db.expire_all()
    state = rr_db.get(HistoricalForwardReceipt, receipt.id).metadata_json["ai_retry"]
    assert state["last_class"] == "AI_PROVIDER_RATE_LIMITED" and state["n"] == 1


# ---- T6: the caps and the exhaust pass ----

def test_t6_exhaust_respects_content_and_provider_caps(rr_db):
    batch = _batch(rr_db)
    content = _receipt(rr_db, batch, sid=11, status="AWAITING_AI_READ", meta={
        "ai_retry": {"n": rr.AWAITING_CONTENT_MAX_ATTEMPTS, "last_class": "AI_EMPTY_READ",
                     "last_at": datetime.now(timezone.utc).isoformat()}})
    hard = _receipt(rr_db, batch, sid=12, status="AWAITING_AI_READ", meta={
        "ai_retry": {"n": rr.AWAITING_MAX_ATTEMPTS, "last_class": "AI_PROVIDER_RATE_LIMITED",
                     "last_at": datetime.now(timezone.utc).isoformat()}})
    aged = _receipt(rr_db, batch, sid=13, status="AWAITING_AI_READ", age=rr.AWAITING_PROVIDER_MAX_AGE_SECONDS + 100, meta={
        "ai_retry": {"n": 3, "last_class": "AI_PROVIDER_UNAVAILABLE",
                     "last_at": datetime.now(timezone.utc).isoformat()}})
    young = _receipt(rr_db, batch, sid=14, status="AWAITING_AI_READ", age=3600, meta={
        "ai_retry": {"n": 2, "last_class": "AI_PROVIDER_RATE_LIMITED",
                     "last_at": datetime.now(timezone.utc).isoformat()}})
    rr_db.commit()
    done, pending = rr._exhaust_awaiting()
    assert set(done) == {content.id, hard.id, aged.id}
    assert set(pending) == set(done)  # newly exhausted receipts await the admin notice
    assert rr_db.get(HistoricalForwardReceipt, young.id).validation_status == "AWAITING_AI_READ"
    assert rr_db.get(HistoricalForwardReceipt, content.id).validation_status == "AI_READ_EXHAUSTED"
    rr._mark_exhaust_notice(pending)
    done2, pending2 = rr._exhaust_awaiting()
    assert done2 == [] and pending2 == []  # noticed: nothing pending, no repeated notice


def test_t6_sweep_sends_the_one_time_admin_notice(rr_db, monkeypatch):
    batch = _batch(rr_db)
    _receipt(rr_db, batch, meta={"ai_retry": {"n": rr.AWAITING_MAX_ATTEMPTS,
                                              "last_at": datetime.now(timezone.utc).isoformat()}})
    rr_db.commit()
    monkeypatch.setenv(rr.ENABLED_ENV, "1")
    from capitalguard.config import settings
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "123", raising=False)

    class Bot:
        def __init__(self):
            self.sent = []

        async def send_message(self, **kw):
            self.sent.append(kw["text"])

    bot = Bot()
    asyncio.run(rr.sweep_callback(SimpleNamespace(bot=bot)))
    assert len(bot.sent) == 1 and "AI_READ_EXHAUSTED" not in bot.sent[0] and "1" in bot.sent[0] and "استنفد محاولات القراءة" in bot.sent[0]
    asyncio.run(rr.sweep_callback(SimpleNamespace(bot=bot)))
    assert len(bot.sent) == 1  # no repeated notice once the send succeeded


def test_t6_failed_notice_send_is_retried_not_lost(rr_db, monkeypatch):
    batch = _batch(rr_db)
    _receipt(rr_db, batch, meta={"ai_retry": {"n": rr.AWAITING_MAX_ATTEMPTS,
                                              "last_at": datetime.now(timezone.utc).isoformat()}})
    rr_db.commit()
    monkeypatch.setenv(rr.ENABLED_ENV, "1")
    from capitalguard.config import settings
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "123", raising=False)

    class FlakyBot:
        def __init__(self):
            self.calls = 0
            self.sent = []

        async def send_message(self, **kw):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("telegram down")
            self.sent.append(kw["text"])

    bot = FlakyBot()
    asyncio.run(rr.sweep_callback(SimpleNamespace(bot=bot)))
    assert bot.sent == []  # the failed send is not marked
    asyncio.run(rr.sweep_callback(SimpleNamespace(bot=bot)))
    assert len(bot.sent) == 1  # the next sweep retries the notice
    asyncio.run(rr.sweep_callback(SimpleNamespace(bot=bot)))
    assert len(bot.sent) == 1  # and then it is done


# ---- due rules, single writer, T8 ----

def test_is_due_awaiting_rules():
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    created = now - timedelta(hours=2)
    assert rr.is_due_awaiting({}, created, now)                                  # first re-read
    assert not rr.is_due_awaiting({}, now - timedelta(seconds=60), now)          # too young
    assert not rr.is_due_awaiting({}, now - timedelta(seconds=rr.AWAITING_PROVIDER_MAX_AGE_SECONDS + 1), now)  # provider window over
    assert not rr.is_due_awaiting({"ai_retry": {"n": rr.AWAITING_MAX_ATTEMPTS}}, created, now)                 # hard cap
    assert not rr.is_due_awaiting({"ai_retry": {"n": rr.AWAITING_CONTENT_MAX_ATTEMPTS, "last_class": "AI_EMPTY_READ"}}, created, now)
    # growing spacing: n=2 needs DELAYS_SECONDS[2], later n needs the steady 4h spacing
    assert not rr.is_due_awaiting({"ai_retry": {"n": 2, "last_at": (now - timedelta(seconds=rr.DELAYS_SECONDS[2] - 5)).isoformat()}}, created, now)
    assert rr.is_due_awaiting({"ai_retry": {"n": 2, "last_at": (now - timedelta(seconds=rr.DELAYS_SECONDS[2] + 1)).isoformat()}}, created, now)
    assert not rr.is_due_awaiting({"ai_retry": {"n": 20, "last_at": (now - timedelta(seconds=rr.AWAITING_STEADY_SPACING_SECONDS - 5)).isoformat()}}, created, now)
    assert rr.is_due_awaiting({"ai_retry": {"n": 20, "last_at": (now - timedelta(seconds=rr.AWAITING_STEADY_SPACING_SECONDS + 1)).isoformat()}}, created, now)


def test_single_writer_second_claim_returns_none(rr_db):
    batch = _batch(rr_db)
    receipt = _receipt(rr_db, batch)
    rr_db.commit()
    job = rr._claim(receipt.id)
    assert job is not None and job["vstatus"] == "AWAITING_AI_READ" and job["kind"] == "TEXT" and job["n"] == 1
    assert rr._claim(receipt.id) is None  # just claimed: the same transaction re-check keeps a second writer out


def test_claim_of_content_failed_deferral_is_a_text_reread(rr_db):
    batch = _batch(rr_db)
    receipt = _receipt(rr_db, batch, meta={"ai_routing": _failed_rec("AI_EMPTY_READ"),
                                           "ai_retry": {"n": 0}, "ai_deferred": {}})
    rr_db.commit()
    job = rr._claim(receipt.id)
    assert job is not None and job["kind"] == "TEXT"  # a content failure never blocks the bounded re-read


def test_t8_direct_auto_candidates_unchanged(rr_db):
    direct = _receipt(rr_db, _batch(rr_db), sid=21, status="STAGED",
                      meta={"intake_mode": "DIRECT_AUTO", "ai_routing": _failed_rec()}, age=900)
    reviewed = _receipt(rr_db, _batch(rr_db), sid=22, status="STAGED", meta={"ai_routing": _failed_rec()}, age=900)
    awaiting = _receipt(rr_db, _batch(rr_db), sid=23, status="AWAITING_AI_READ",
                        meta={"ai_deferred": {}, "ai_routing": _failed_rec()}, age=900)
    rr_db.commit()
    ids = set(rr._candidate_ids())
    assert direct.id in ids and awaiting.id in ids
    assert reviewed.id not in ids  # a STAGED receipt from the reviewed path stays out (owner approval owns it)


def test_ingest_failure_inside_settle_goes_to_review_required_not_read_attempt(rr_db, monkeypatch):
    batch = _batch(rr_db)
    receipt = _receipt(rr_db, batch)
    meta = copy.deepcopy(batch.metadata_json)
    meta["owner_review"]["receipt_ids"] = [receipt.id]
    meta["owner_review"]["manifest_hash"] = batch.manifest_hash
    batch.metadata_json = meta
    batch.status = "EVIDENCE_INGESTED"
    rr_db.commit()
    _patch_shadow(monkeypatch, _usable_rec())
    from capitalguard.application.services.historical_evidence_ingestion_service import HistoricalEvidenceIngestionService

    def boom(*a, **k):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(HistoricalEvidenceIngestionService, "ingest_reviewed_receipt", boom)
    assert asyncio.run(rr.attempt(receipt.id, bot=SimpleNamespace())) == "REVIEW_REQUIRED"
    rr_db.expire_all()
    r = rr_db.get(HistoricalForwardReceipt, receipt.id)
    review = r.metadata_json["ai_deferred_review"]
    assert r.validation_status == "REVIEW_REQUIRED"
    assert review["reasons"] == ["INGEST_FAILED"] and review["error_type"] == "RuntimeError"
    # the read itself landed and stays stored: the failure is the ingest, not the read
    assert r.metadata_json["ai_routing"]["failure_class"] is None


def test_empty_read_after_retry_uses_content_cap_never_straight_to_review(rr_db, monkeypatch):
    batch = _batch(rr_db)
    receipt = _receipt(rr_db, batch)
    rr_db.commit()
    _patch_shadow(monkeypatch, _failed_rec("AI_EMPTY_READ"))
    for expected_n in (1, 2):
        # force due again for the second try
        meta = copy.deepcopy(rr_db.get(HistoricalForwardReceipt, receipt.id).metadata_json)
        meta.setdefault("ai_retry", {})["last_at"] = "2026-01-01T00:00:00+00:00"
        rr_db.get(HistoricalForwardReceipt, receipt.id).metadata_json = meta
        rr_db.commit()
        assert asyncio.run(rr.attempt(receipt.id, bot=SimpleNamespace())) == "RETRY_LATER"
        rr_db.expire_all()
        r = rr_db.get(HistoricalForwardReceipt, receipt.id)
        assert r.validation_status == "AWAITING_AI_READ"  # never straight to REVIEW_REQUIRED
        assert r.metadata_json["ai_retry"]["last_class"] == "AI_EMPTY_READ"
        assert r.metadata_json["ai_retry"]["n"] == expected_n
        assert r.metadata_json["ai_routing"]["failure_class"] == "AI_PROVIDER_UNAVAILABLE"  # old record kept
    done, pending = rr._exhaust_awaiting()
    assert done == [receipt.id]  # content cap reached: explicit exhaustion, never deletion


def test_claim_recheck_rejects_decided_or_linked_receipt(rr_db):
    """Mutation guard: removing the state re-check inside _claim must fail this test."""
    batch = _batch(rr_db)
    decided = _receipt(rr_db, batch, sid=31, status="INGESTED")
    linked = _receipt(rr_db, batch, sid=32, status="AWAITING_AI_READ")
    linked.evidence_id = 4242
    rejected = _receipt(rr_db, batch, sid=33, status="REVIEW_REQUIRED")
    rr_db.commit()
    assert rr._claim(decided.id) is None
    assert rr._claim(linked.id) is None
    assert rr._claim(rejected.id) is None
