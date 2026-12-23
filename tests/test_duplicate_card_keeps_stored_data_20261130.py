"""A duplicate re-forward of a post whose first reading never became a signal must still show the stored values."""
from tests.test_historical_forwarding_auto_progression import (
    ForwardedMessageInput, HistoricalForwardingService, SOURCE_TIME, _auto_batch)

PROJECTION = {"status": "NEEDS_COMPLETION", "canonical": {"asset": None, "direction": "LONG", "entry": "0.0235", "stop_loss": "0.0230", "targets": ["0.0244", "0.0248"], "market": None}}


def _seed_ai_reading(db_session, receipt, revision):
    """Store the AI reading the live intake would have stored, then re-materialize.

    Current contract: local interpreters were abolished by the owner's
    decision of 2026-12-22 19:52 (Aden) — AI alone interprets/reads,
    system logic never interprets (repair plan stage 8). A bare receipt
    therefore no longer becomes a signal through a local parse; only the
    stored AI reading (``ai_routing`` AI_FIRST + ``decision_reading`` on a
    DIRECT_AUTO receipt) is consumed. Tests that need the first forward
    to have become a signal seed that reading explicitly.
    """
    from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256
    from capitalguard.application.services.historical_semantic_materialization_service import (
        HistoricalSemanticMaterializationService)
    reading = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90",
               "market": "FUTURES", "targets": [{"price": "110"}]}
    record = {"mode": "AI_FIRST", "outcome": "AI_PARSED", "final_reading": reading,
              "raw_text_sha256": raw_text_sha256(receipt.raw_text),
              "contract": {"fields": {k: {"status": "EXTRACTED", "value": reading.get(k)}
                                      for k in ("side", "asset", "entry", "stop_loss", "market")},
                           "missing": [], "conflicting": []},
              "gate": {"applied": False, "unverified": []}}
    receipt.metadata_json = {**(receipt.metadata_json or {}), "intake_mode": "DIRECT_AUTO",
                             "ai_routing": record, "decision_reading": reading}
    db_session.flush()
    HistoricalSemanticMaterializationService().materialize_revision(
        db_session, revision_id=revision.id, default_market="FUTURES")
    db_session.flush()


def _duplicate(db_session, batch, receiver_message_id=8001):
    svc = HistoricalForwardingService()
    dup_batch = svc.start_batch(db_session, channel_catalog_id=batch.channel_catalog_id, requested_by_user_id=77,
                                expected_source_chat_id=-1007001, mode="SINGLE", max_records=1)
    return svc.stage_message(db_session, batch_id=dup_batch.id, message=ForwardedMessageInput(
        receiver_chat_id=701, receiver_message_id=receiver_message_id, forwarding_user_id=77, source_chat_id=-1007001,
        source_message_id=7001, source_origin_type="CHANNEL", source_message_timestamp=SOURCE_TIME,
        raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", metadata={"source_title": "Canonical historical source"}))


def test_forward_of_a_post_that_never_became_evidence_is_a_new_observation_not_a_duplicate(db_session):
    """Before the fix this was marked DUPLICATE and could only show the first, older reading."""
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    receipt.metadata_json = {**(receipt.metadata_json or {}), "semantic_projection": PROJECTION}
    db_session.flush()
    assert revision.evidence_id is None
    dup = _duplicate(db_session, batch)
    assert dup.validation_status != "DUPLICATE"
    assert "duplicate_resolution" not in (dup.metadata_json or {})


def test_new_observation_adopts_the_evidence_less_revision(db_session):
    from sqlalchemy import select
    from capitalguard.infrastructure.db.models import HistoricalMessageRevision
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    first = _duplicate(db_session, batch)
    assert first.validation_status == "STAGED"
    again = _duplicate(db_session, batch, receiver_message_id=8002)  # a new Telegram delivery of the same source
    assert again.validation_status == "STAGED"
    rev = db_session.execute(select(HistoricalMessageRevision).where(
        HistoricalMessageRevision.content_hash == again.content_hash)).scalar_one()
    assert rev.evidence_id is None and rev.receipt_id == again.id


def _finalize_dup_card(monkeypatch, resolution, real_card=False, db_session=None, validation_status="DUPLICATE"):
    import asyncio
    from contextlib import contextmanager
    from types import SimpleNamespace
    from tests.test_historical_ai_shadow import h, BARE

    class Session:
        def get(self, model, rid):
            return SimpleNamespace(metadata_json={})

    @contextmanager
    def scope():
        yield (db_session if db_session is not None else Session())

    record = {"raw_text": BARE, "metadata": {"forwarding_receipt_id": 5, "validation_status": validation_status, "duplicate_resolution": resolution}}
    preview = SimpleNamespace(manifest={"records": [record]}, total_records=1, rejected_records=0, duplicate_records=1)

    class Ingest:
        def preview(self, session, batch_id):
            return preview

    class Fwd:
        def auto_progress_canonical_batch(self, session, batch_id):
            return {"status": "ALREADY_REGISTERED", "items": []}

    seen = {}

    def spy_card(data, **kw):
        seen["data"] = dict(data)
        return SimpleNamespace(text="t", reply_markup=None)

    async def send(*a, **k):
        seen.setdefault("sent", []).append(k)
        return True

    monkeypatch.setattr(h, "session_scope", scope)
    monkeypatch.setattr(h, "FrictionlessIngestionService", Ingest)
    monkeypatch.setattr(h, "HistoricalForwardingService", Fwd)
    if not real_card:
        monkeypatch.setattr(h, "build_single_result_card", spy_card)
    monkeypatch.setattr(h, "_label_possible_duplicates", lambda *a, **k: None)
    monkeypatch.setattr(h, "_send_historical_html", send)
    monkeypatch.setattr(h, "_safe_edit_historical_message", send)
    ctx = SimpleNamespace(job=SimpleNamespace(data={"batch_id": 1, "chat_id": 2}), user_data={}, bot=SimpleNamespace())
    asyncio.run(h._finalize_auto_batch_job(ctx))
    return seen


def test_duplicate_card_shows_values_from_first_receipt_when_no_signal_existed(monkeypatch):
    res = {"status": "ALREADY_REGISTERED", "canonical_signal": None, "replay": None, "previous_semantic_projection": PROJECTION}
    data = _finalize_dup_card(monkeypatch, res)["data"]
    assert data.get("entry") == "0.0235" and data.get("stop_loss") == "0.0230"
    assert [str(t.get("price") if isinstance(t, dict) else t) for t in data["targets"]] == ["0.0244", "0.0248"]
    assert data.get("side") == "LONG"


def test_duplicate_card_without_any_stored_reading_stays_empty(monkeypatch):
    res = {"status": "ALREADY_REGISTERED", "canonical_signal": None, "replay": None, "previous_semantic_projection": {}}
    data = _finalize_dup_card(monkeypatch, res).get("data") or {}
    assert not data.get("entry")


def test_signal_present_ignores_a_different_previous_projection(monkeypatch):
    other = {"status": "SUCCESS", "canonical": {"asset": "OTHERUSDT", "direction": "SHORT", "entry": "9", "stop_loss": "10", "targets": ["8"], "market": "SPOT", "entry_high": "9.5"}}
    res = {"status": "ALREADY_REGISTERED", "replay": None, "previous_semantic_projection": other,
           "canonical_signal": {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90", "targets": [{"price": "110"}], "market": "FUTURES"}}
    data = _finalize_dup_card(monkeypatch, res)["data"]
    assert data["asset"] == "BTCUSDT" and str(data["entry"]) == "100" and data.get("side") == "LONG"
    assert not data.get("entry_high")  # a field that exists only in the other projection must not leak in


def test_service_returns_no_previous_reading_when_a_signal_exists(db_session):
    from datetime import timedelta
    from tests.test_historical_forwarding_auto_progression import FakeProvider, _candles
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    _seed_ai_reading(db_session, receipt, revision)
    HistoricalForwardingService().auto_progress_canonical_batch(db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3, provider=FakeProvider(_candles(high=111)))
    receipt.metadata_json = {**(receipt.metadata_json or {}), "semantic_projection": PROJECTION}
    db_session.flush()
    res = _duplicate(db_session, batch).metadata_json["duplicate_resolution"]
    assert res["canonical_signal"] is not None
    assert res["previous_semantic_projection"] == {} and res["previous_decision_reading"] == {}


def test_another_users_stored_reading_is_not_used(db_session):
    batch, receipt, _, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    receipt.metadata_json = {**(receipt.metadata_json or {}), "semantic_projection": PROJECTION}
    receipt.forwarding_user_id = 999  # the first card belonged to someone else; the re-forwarder is user 77
    db_session.flush()
    md = _duplicate(db_session, batch).metadata_json or {}
    # it is now a new observation: nothing of the other user's stored reading is carried over
    assert "duplicate_resolution" not in md and "semantic_projection" not in md


def test_duplicate_card_with_real_builder_has_no_action_buttons_and_creates_no_rows(monkeypatch, db_session):
    from sqlalchemy import func, select
    from capitalguard.infrastructure.db.models import HistoricalRecommendationDraft, HistoricalSignalMaterialization, Recommendation
    models = (Recommendation, HistoricalSignalMaterialization, HistoricalRecommendationDraft)
    before = [db_session.execute(select(func.count()).select_from(m)).scalar() for m in models]
    res = {"status": "ALREADY_REGISTERED", "canonical_signal": None, "replay": None, "previous_semantic_projection": PROJECTION}
    seen = _finalize_dup_card(monkeypatch, res, real_card=True, db_session=db_session)
    sent = seen["sent"]
    assert sent, "a card was sent"
    for k in sent:
        markup = k.get("reply_markup")
        labels = [] if markup is None else [b.callback_data or "" for row in markup.inline_keyboard for b in row]
        assert not any(x.split(":")[0].lower() in {"create", "confirm", "save", "activate", "publish"} or "confirm" in x.lower() or "create" in x.lower() or "save" in x.lower() for x in labels), labels
    assert "0.0235" in " ".join(str(k.get("text")) for k in sent)
    after = [db_session.execute(select(func.count()).select_from(m)).scalar() for m in models]
    assert after == before



def test_duplicate_card_builder_returns_no_action_keyboard_directly():
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    cand = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90", "targets": [{"price": "110"}], "market": "FUTURES",
            "_duplicate_resolution": {"status": "ALREADY_REGISTERED"}}
    view = build_single_result_card(cand, replay_result={"duplicate": True, "status": "ALREADY_REGISTERED"})
    markup = view.reply_markup
    data = [] if markup is None else [b.callback_data or "" for row in markup.inline_keyboard for b in row]
    assert not any(w in d.lower() for d in data for w in ("create", "confirm", "save", "activate", "publish")), data


def _dup_with_signal(db_session, proj_canonical, user=None):
    from datetime import timedelta
    from tests.test_historical_forwarding_auto_progression import FakeProvider, _candles
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    _seed_ai_reading(db_session, receipt, revision)
    HistoricalForwardingService().auto_progress_canonical_batch(db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3, provider=FakeProvider(_candles(high=111)))
    receipt.metadata_json = {**(receipt.metadata_json or {}), "semantic_projection": {"status": "SUCCESS", "canonical": proj_canonical}}
    if user is not None:
        receipt.forwarding_user_id = user
    db_session.flush()
    return _duplicate(db_session, batch).metadata_json["duplicate_resolution"]


def test_duplicate_with_signal_gets_entry_range_and_plain_numbers(db_session):
    res = _dup_with_signal(db_session, {"entry": "100", "stop_loss": "90", "entry_high": "102"})
    sig = res["canonical_signal"]
    assert sig["entry_high"] == "102" and sig["entry"] == "100" and sig["stop_loss"] == "90"


def test_duplicate_range_not_added_when_entry_differs_or_other_user(db_session):
    assert "entry_high" not in _dup_with_signal(db_session, {"entry": "101", "entry_high": "102"})["canonical_signal"]


def test_duplicate_range_not_taken_from_another_users_receipt(db_session):
    assert "entry_high" not in _dup_with_signal(db_session, {"entry": "100", "stop_loss": "90", "entry_high": "102"}, user=999)["canonical_signal"]


def test_duplicate_range_with_unparseable_entry_is_skipped(db_session):
    assert "entry_high" not in _dup_with_signal(db_session, {"entry": "abc", "entry_high": "102"})["canonical_signal"]


def test_duplicate_card_with_signal_prints_the_entry_range(monkeypatch, db_session):
    res = {"status": "ALREADY_REGISTERED", "replay": None, "previous_semantic_projection": {},
           "canonical_signal": {"asset": "SOLUSDT", "side": "LONG", "entry": "150", "entry_high": "152", "stop_loss": "146",
                                "targets": [{"price": "156"}, {"price": "160"}], "market": "SPOT"}}
    text = " ".join(str(k.get("text")) for k in _finalize_dup_card(monkeypatch, res, real_card=True, db_session=db_session)["sent"])
    assert "150 - 152" in text and "150.00000000" not in text
    res["canonical_signal"] = {**res["canonical_signal"], "entry_high": None}
    text = " ".join(str(k.get("text")) for k in _finalize_dup_card(monkeypatch, res, real_card=True, db_session=db_session)["sent"])
    assert "150 - 152" not in text


def test_duplicate_range_not_added_when_stop_differs(db_session):
    assert "entry_high" not in _dup_with_signal(db_session, {"entry": "100", "stop_loss": "95", "entry_high": "102"})["canonical_signal"]


def test_duplicate_range_not_added_when_stop_is_missing(db_session):
    assert "entry_high" not in _dup_with_signal(db_session, {"entry": "100", "entry_high": "102"})["canonical_signal"]
