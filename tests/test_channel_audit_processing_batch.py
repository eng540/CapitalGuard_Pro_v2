"""Receipt 838 batch: bounded reader parallelism, honest 429 pause,
follow-up bypass with claim veto intact, busy-before-scope routing."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException, Response
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services import channel_audit_service as audit
from capitalguard.application.services.channel_audit_public_reader import PublicChannelSnapshot, PublicPostSnapshot
from capitalguard.application.services.channel_audit_scope import PublicChannelSource
from capitalguard.infrastructure.db.models import Base, User
from capitalguard.interfaces.api.routers import channel_audit as router

AT = datetime(2024, 4, 3, 12, tzinfo=timezone.utc)
SOURCE = PublicChannelSource.from_input("https://t.me/arabic_test")
PLAN = "شراء BTCUSDT SPOT\nدخول: 100\nوقف: 90\nهدف: 110"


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
        session.add(User(id=1, telegram_user_id=111))
    return sessions


def _snapshot(posts):
    def read(source, *, on_progress, limits=None):
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), tuple(posts), 1, False)
    return read


def _no_signal():
    return SimpleNamespace(outcome="NON_SIGNAL", failure_class="AI_NO_SIGNAL", retry_after_seconds=None), None


@pytest.mark.asyncio
async def test_reader_parallelism_is_bounded_at_three(isolated):
    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id
    posts = [PublicPostSnapshot(100 + i, AT + timedelta(minutes=i), PLAN + f"\nملاحظة {i}", False, False) for i in range(9)]
    live = {"now": 0, "max": 0, "calls": 0}

    async def extractor(_text, _actor):
        live["calls"] += 1
        live["now"] += 1
        live["max"] = max(live["max"], live["now"])
        await asyncio.sleep(0.05)
        live["now"] -= 1
        return _no_signal()

    await audit.execute_public_audit(key, sessions=isolated, read_source=_snapshot(posts), extractor=extractor)
    # Deterministic bound proof: every post read, concurrency above serial
    # and never above three. (Wall-clock elapsed is load-dependent and
    # proves nothing the concurrency counter does not.)
    assert live["calls"] == 9
    assert 2 <= live["max"] <= 3
    with isolated() as session:
        status = audit.public_audit_status(session, actor_id=1, audit_id=key)
    assert status["phase"] == "FINISHED"
    assert status["report"]["pending"] == 0


@pytest.mark.asyncio
async def test_rate_limit_pauses_and_resumes_without_executing_sample(isolated):
    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id
    posts = [PublicPostSnapshot(200 + i, AT + timedelta(minutes=i), PLAN + f"\nملاحظة {i}", False, False) for i in range(4)]
    calls = {"n": 0}

    async def extractor(_text, _actor):
        calls["n"] += 1
        if calls["n"] == 1:
            return SimpleNamespace(outcome="PROVIDER_FAILURE",
                                   failure_class="AI_PROVIDER_RATE_LIMITED",
                                   retry_after_seconds=0.01), None
        return _no_signal()

    await audit.execute_public_audit(key, sessions=isolated, read_source=_snapshot(posts), extractor=extractor)
    assert calls["n"] == 5  # one pause + retry, every post still read
    with isolated() as session:
        status = audit.public_audit_status(session, actor_id=1, audit_id=key)
    reasons = [item["reason"] for item in status["items"]]
    assert "EXTRACTION_RATE_LIMITED" not in reasons
    assert status["report"]["pending"] == 0


@pytest.mark.asyncio
async def test_followup_bypasses_reader_but_written_plan_veto_reaches_it(isolated):
    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id
    recent = datetime.now(timezone.utc) - timedelta(hours=1)
    posts = [
        PublicPostSnapshot(301, recent, "TP1 hit ✅ +12%", False, False),
        PublicPostSnapshot(302, AT, PLAN + "\nTP1 hit", False, False),
    ]
    seen = []

    async def extractor(text, _actor):
        seen.append(text)
        return _no_signal()

    await audit.execute_public_audit(key, sessions=isolated, read_source=_snapshot(posts), extractor=extractor)
    assert seen == [PLAN + "\nTP1 hit"]  # follow-up excluded pre-reader; plan veto intact
    with isolated() as session:
        status = audit.public_audit_status(session, actor_id=1, audit_id=key)
    by_id = {item["message_id"]: item for item in status["items"]}
    assert by_id["301"]["state"] == "EXCLUDED"
    assert status["report"]["denominator"] == 1


def test_busy_is_reported_as_busy_not_scope(monkeypatch):
    monkeypatch.setattr(router, "_authenticate", lambda request, response: None)
    monkeypatch.setattr(router, "_require_workspace_actor",
                        lambda session, telegram_id, audit: SimpleNamespace(id=1))

    def busy(session, *, actor_id, source, agreed_limits):
        raise audit.ChannelAuditBusy("cooldown")
    monkeypatch.setattr(router, "reserve_public_audit", busy)
    command = router.AuditStart(actor_telegram_id=111, link="https://t.me/arabic_test")
    with pytest.raises(HTTPException) as caught:
        router.start_public(command, SimpleNamespace(headers={}), Response(), BackgroundTasks())
    assert caught.value.status_code == 429
    # Stage 7: Arabic refusal naming the limit/wait; code preserved.
    assert caught.value.detail["code"] == "CHANNEL_AUDIT_BUSY"
    assert caught.value.detail["message_ar"]
    assert caught.value.detail["reading_consumed"] is False


@pytest.mark.asyncio
async def test_emoji_separated_plan_with_claim_line_reaches_reader(isolated):
    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=SOURCE).id
    plan = "BTCUSDT LONG SPOT\nدخول ✔️ 100\nوقف ✔️ 90\nهدف ✔️ 110\nTP1 hit"
    seen = []

    async def extractor(text, _actor):
        seen.append(text)
        return _no_signal()

    posts = [PublicPostSnapshot(401, AT, plan, False, False)]
    await audit.execute_public_audit(key, sessions=isolated, read_source=_snapshot(posts), extractor=extractor)
    assert seen == [plan]


@pytest.mark.asyncio
async def test_permanent_http_reply_is_not_retried():
    from capitalguard.application.services.historical_ai_routing import AiProviderError
    from capitalguard.application.services.historical_ai_shadow import with_retry
    calls = {"n": 0}

    async def permanent(_text):
        calls["n"] += 1
        error = AiProviderError("http_error")
        error.retryable = False
        raise error

    with pytest.raises(AiProviderError):
        await with_retry(permanent, (0.01,), transient_only=True)("x")
    assert calls["n"] == 1
