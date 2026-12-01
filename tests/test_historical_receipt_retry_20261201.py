import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from capitalguard.infrastructure.db.models.historical_forwarding import HistoricalForwardReceipt as R
from capitalguard.interfaces.telegram import historical_receipt_retry as rr

FAIL_REC = {"mode": "SHADOW", "failure_class": "AI_PROVIDER_UNAVAILABLE"}
OK_REC = {"mode": "SHADOW", "failure_class": None, "outcome": "AI_PARSED"}


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    R.__table__.create(engine)
    sess = Session(engine)

    @contextmanager
    def scope():
        try:
            yield sess
            sess.commit()
        except Exception:
            sess.rollback()
            raise

    monkeypatch.setattr(rr, "session_scope", scope)
    monkeypatch.setattr(rr, "_PAUSE", {"until": 0.0})
    return sess


def _add(db, rid=1, status="STAGED", age=900, meta=None, text="BTC long"):
    base = {"intake_mode": "DIRECT_AUTO", "ai_routing": FAIL_REC}
    db.add(R(id=rid, batch_id=1, receiver_chat_id=7, receiver_message_id=70 + rid, source_origin_type="X", content_hash=f"h{rid}",
             validation_status=status, raw_text=text, forwarding_user_id=5, metadata_json=meta if meta is not None else base,
             created_at=_now() - timedelta(seconds=age)))
    db.commit()


class Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, **kw):
        self.sent.append(kw["text"])


def _patch_ai(monkeypatch, record):
    import capitalguard.application.services.historical_ai_shadow as sh
    import capitalguard.interfaces.telegram.historical_forwarding_handler as h

    async def fake_shadow(*a, **k):
        return record

    monkeypatch.setenv("AI_SERVICE_URL", "http://ai")
    monkeypatch.setattr(sh, "run_shadow", fake_shadow)
    monkeypatch.setattr(h, "_rematerialize_after_shadow", lambda rid: "REMATERIALIZED")
    monkeypatch.setattr("capitalguard.application.services.historical_parser_service.HistoricalParserService.parse", lambda self, t: SimpleNamespace(data={}))


def test_is_due_rules():
    n = _now()
    meta = {"ai_routing": FAIL_REC}
    assert rr.is_due(meta, n - timedelta(seconds=300), n)
    assert not rr.is_due(meta, n - timedelta(seconds=60), n)            # too young
    assert not rr.is_due(meta, n - timedelta(seconds=90000), n)         # too old
    assert not rr.is_due({"ai_routing": {"failure_class": None}}, n - timedelta(seconds=300), n)  # not a provider failure
    assert not rr.is_due({**meta, "ai_retry": {"n": 3}}, n - timedelta(seconds=900), n)           # tries used
    assert not rr.is_due({**meta, "ai_retry": {"n": 1, "last_at": (n - timedelta(seconds=100)).isoformat()}}, n - timedelta(seconds=900), n)
    assert rr.is_due({**meta, "ai_retry": {"n": 1, "last_at": (n - timedelta(seconds=700)).isoformat()}}, n - timedelta(seconds=900), n)
    assert not rr.is_due({**meta, "ai_retry": {"notified": "OK"}}, n - timedelta(seconds=900), n)


def test_sweep_is_noop_when_flag_off(db, monkeypatch):
    monkeypatch.delenv(rr.ENABLED_ENV, raising=False)
    _add(db)
    bot = Bot()
    asyncio.run(rr.sweep_callback(SimpleNamespace(bot=bot)))
    assert bot.sent == [] and "ai_retry" not in (db.get(R, 1).metadata_json or {})


def test_text_success_lands_once_and_never_again(db, monkeypatch):
    _add(db)
    _patch_ai(monkeypatch, OK_REC)
    bot = Bot()
    assert asyncio.run(rr.attempt(1, bot)) == "LANDED"
    assert len(bot.sent) == 1 and db.get(R, 1).metadata_json["ai_routing"] == OK_REC
    assert asyncio.run(rr.attempt(1, bot)) == "SKIPPED" and len(bot.sent) == 1


def test_no_replace_after_user_decision(db, monkeypatch):
    _add(db, status="INGESTED")
    _patch_ai(monkeypatch, OK_REC)
    bot = Bot()
    assert asyncio.run(rr.attempt(1, bot)) == "SKIPPED"
    assert bot.sent == [] and db.get(R, 1).metadata_json["ai_routing"] == FAIL_REC


def test_still_failing_gives_up_with_one_final_note_then_no_success_note(db, monkeypatch):
    _add(db, meta={"intake_mode": "DIRECT_AUTO", "ai_routing": FAIL_REC, "ai_retry": {"n": 2, "last_at": (_now() - timedelta(seconds=3600)).isoformat()}})
    _patch_ai(monkeypatch, FAIL_REC)
    bot = Bot()
    assert asyncio.run(rr.attempt(1, bot)) == "GAVE_UP"
    assert bot.sent == [rr.FOLLOWUP_FAIL_AR]
    # a later success after the final note: no second message
    assert asyncio.run(rr.attempt(1, bot)) == "SKIPPED" and len(bot.sent) == 1


def test_image_file_gone_is_final_not_endless(db, monkeypatch):
    meta = {"intake_mode": "DIRECT_AUTO", "ai_read_failure": {"class": "provider_unavailable"}, "media": {"file_id": "F"}}
    _add(db, meta=meta)

    async def gone(self, user_id, file_id):
        return {"status": "error", "error_code": "telegram_file_unavailable"}

    monkeypatch.setattr("capitalguard.application.services.image_parsing_service.ImageParsingService.parse_image_from_file_id", gone)
    bot = Bot()
    assert asyncio.run(rr.attempt(1, bot)) == "GAVE_UP"
    assert bot.sent == [rr.FOLLOWUP_FAIL_AR]
    assert asyncio.run(rr.attempt(1, bot)) == "SKIPPED" and len(bot.sent) == 1


def test_provider_failure_pauses_sweeps_and_retries_later(db, monkeypatch):
    _add(db)
    _patch_ai(monkeypatch, FAIL_REC)
    assert asyncio.run(rr.attempt(1, Bot())) == "RETRY_LATER"
    assert rr._paused() is True
    assert db.get(R, 1).metadata_json["ai_retry"]["n"] == 1  # the try is counted before the call, not after


def test_old_failed_receipt_is_marked_left_without_message(db):
    _add(db, age=100000)
    assert rr._abandon_old() == 1
    assert db.get(R, 1).metadata_json["ai_retry"]["notified"] == "LEFT"
