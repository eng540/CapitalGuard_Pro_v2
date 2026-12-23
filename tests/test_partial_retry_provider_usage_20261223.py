"""PARTIAL durable resume + provider usage measurement (reviewer 2026-12-23 05:43 Aden).

Acceptance: a complete-scope receipt with one read post and one re-readable
post gets a proven due time and a durable work record after Retry-After that
survives restart; two competing workers never claim the same work; resume
runs under the same owner/id/scope/sample, picks only due rows, never
re-reads a success or repeats settlement; PARTIAL is never called scheduled
without a work record; pause/restriction and 3.3 limits are checked before
any send; only the post's remaining attempts are spent; STALLED carries a
named reason when attempts are exhausted. Provider measurement separates
posts, Core sends and provider attempts, attributes measurement per send
without duplication, and a missing part keeps the matching total null.
"""
import asyncio
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services import channel_audit_service as audit
from capitalguard.application.services.channel_audit_public_reader import (
    PublicChannelSnapshot, PublicPostSnapshot,
)
from capitalguard.application.services.channel_audit_scope import PublicChannelSource
from capitalguard.infrastructure.db.models import Base, HistoricalImportBatch, User
from capitalguard.infrastructure.db.models.channel_audit_retry_job import ChannelAuditRetryJob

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
        session.add(User(id=2, telegram_user_id=222))
    return sessions


def _snapshot(posts):
    def read(source, *, on_progress, limits=None):
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), tuple(posts), 1, True)
    return read


def _posts():
    return [
        PublicPostSnapshot(401, AT, PLAN + "\nأ", False, False),
        PublicPostSnapshot(402, AT + timedelta(minutes=1), PLAN + "\nب", False, False),
    ]


def _decision(outcome, failure=None, hint=None):
    return SimpleNamespace(outcome=outcome, failure_class=failure, retry_after_seconds=hint)


async def _guarded_extractor(script, seen):
    """Extractor double that spends sends through the real attempt guard."""
    async def extractor(text, _actor):
        await audit._guard_attempt()
        # Each send carries the measurement ai-service returns for it:
        # 1 provider attempt, full tokens, reported cost.
        audit._record_send_usage(audit._AUDIT_ATTEMPTS.get(), {
            "provider_calls": 1, "prompt_tokens": 100, "completion_tokens": 20,
            "total_tokens": 120, "cost": 0.001, "currency": "USD",
            "usage_complete": True, "cost_complete": True,
            "unavailable_reason": None})
        seen.append(text)
        return script(text)
    return extractor


async def _run_partial(isolated, actor_id=1):
    """One read post, one rate-limited post: FINISHED/PARTIAL with a job."""
    with isolated() as session:
        key = audit.reserve_public_audit(session, actor_id=actor_id, source=SOURCE).id
    seen = []

    def script(text):
        if text.endswith("أ"):
            return _decision("NON_SIGNAL", "AI_NO_SIGNAL"), None
        return _decision("PROVIDER_FAILURE", "AI_PROVIDER_RATE_LIMITED", hint=0.01), None

    extractor = await _guarded_extractor(script, seen)
    await audit.execute_public_audit(key, sessions=isolated, read_source=_snapshot(_posts()),
                                     extractor=extractor)
    return key, seen


def _status(isolated, key):
    with isolated() as session:
        return audit.public_audit_status(session, actor_id=1, audit_id=key)


def _job(isolated, key):
    with isolated() as session:
        job = session.query(ChannelAuditRetryJob).filter_by(batch_id=key).one_or_none()
        if job is None:
            return None
        return {"status": job.status, "due_at": job.next_attempt_at,
                "receipt_ids": list(job.receipt_ids or []),
                "actor_id": job.actor_id, "rounds": job.rounds,
                "last_reason": job.last_reason}


@pytest.mark.asyncio
async def test_finish_schedules_durable_retry_job_after_retry_after(isolated):
    key, _seen = await _run_partial(isolated)
    status = _status(isolated, key)
    assert status["phase"] == "FINISHED"
    assert status["report"]["audit_state"] == "PARTIAL"
    job = _job(isolated, key)
    assert job and job["status"] == "SCHEDULED"
    assert job["actor_id"] == 1
    assert job["receipt_ids"] and len(job["receipt_ids"]) == 1  # only the unread post
    due = job["due_at"] if job["due_at"].tzinfo else job["due_at"].replace(tzinfo=timezone.utc)
    assert due > datetime.now(timezone.utc) - timedelta(seconds=5)
    assert status["queue"]["retry_available"] is True
    assert status["queue"]["retry_due_at"] == due.isoformat()


@pytest.mark.asyncio
async def test_partial_without_work_record_is_never_called_scheduled(isolated):
    key, _seen = await _run_partial(isolated)
    # Legacy shape: retry_available flag set, no durable job. The report must
    # not claim a scheduled retry it cannot prove.
    with isolated() as session:
        session.query(ChannelAuditRetryJob).filter_by(batch_id=key).delete()
        batch = session.get(HistoricalImportBatch, key)
        meta = dict((batch.metadata_json or {}).get("channel_audit") or {})
        meta["retry_available"] = True
        batch.metadata_json = {**(batch.metadata_json or {}), "channel_audit": meta}
    status = _status(isolated, key)
    assert status["queue"]["retry_available"] is False
    assert status["report"]["audit_state"] == "STALLED"


@pytest.mark.asyncio
async def test_two_workers_never_claim_the_same_retry(isolated):
    key, _seen = await _run_partial(isolated)
    job = _job(isolated, key)
    due = (job["due_at"] if job["due_at"].tzinfo else job["due_at"].replace(tzinfo=timezone.utc)) + timedelta(seconds=1)
    claims = [audit.claim_due_audit_retry(isolated, batch_id=key, now=due),
              audit.claim_due_audit_retry(isolated, batch_id=key, now=due)]
    assert sum(1 for claim in claims if claim) == 1
    # A claim before the due time is refused outright.
    key2, _ = await _run_partial(isolated, actor_id=2)
    early = datetime.now(timezone.utc)
    assert audit.claim_due_audit_retry(isolated, batch_id=key2, now=early) is None


@pytest.mark.asyncio
async def test_resume_rereads_only_due_row_same_sample_and_settles_once(isolated):
    key, seen = await _run_partial(isolated)
    before = _status(isolated, key)
    assert before["report"]["split_denominator"]["denominator"] == 2
    job = _job(isolated, key)
    due = (job["due_at"] if job["due_at"].tzinfo else job["due_at"].replace(tzinfo=timezone.utc)) + timedelta(seconds=1)
    resume_seen = []

    def script(text):
        return _decision("NON_SIGNAL", "AI_NO_SIGNAL"), None

    extractor = await _guarded_extractor(script, resume_seen)
    ran = await audit.resume_due_audit_retries(
        sessions=isolated, extractor=extractor, now=due)
    assert ran == 1
    # Only the unread post is re-read; the successful post is untouched.
    assert len(resume_seen) == 1 and resume_seen[0].endswith("ب")
    after = _status(isolated, key)
    assert after["phase"] == "FINISHED"
    assert after["report"]["audit_state"] == "COMPLETED"
    assert after["report"]["split_denominator"]["denominator"] == 2  # same sample
    by_id = {item["message_id"]: item for item in after["items"]}
    assert by_id["401"]["ai_read_sends"] == 1
    # 402 spent 2 sends in-run (429 + one retry) and exactly 1 on resume:
    # its remaining attempt, never a fresh allowance.
    assert by_id["402"]["ai_read_sends"] == 3
    assert after["queue"]["retry_available"] is False
    # Measurement settled per post and accumulated across the resume:
    # 4 sends total, each 1 provider attempt / 120 tokens / $0.001.
    assert by_id["402"]["provider_calls"] == 3
    assert by_id["402"]["provider_usage"]["total_tokens"] == 360
    assert after["ai_cost"]["reader_sends"] == 4
    assert after["ai_cost"]["provider_calls"] == 4
    assert after["ai_cost"]["provider_tokens"] == 480
    assert abs(after["ai_cost"]["provider_cost"] - 0.004) < 1e-12
    # Nothing left to claim: a second sweep is a no-op, no duplicate settlement.
    assert await audit.resume_due_audit_retries(
        sessions=isolated, extractor=extractor, now=due + timedelta(hours=1)) == 0
    assert len(resume_seen) == 1


@pytest.mark.asyncio
async def test_resume_exhaustion_ends_stalled_with_named_reason(isolated):
    key, _seen = await _run_partial(isolated)
    job = _job(isolated, key)
    due = (job["due_at"] if job["due_at"].tzinfo else job["due_at"].replace(tzinfo=timezone.utc)) + timedelta(seconds=1)
    seen = []

    def script(text):
        return _decision("PROVIDER_FAILURE", "AI_PROVIDER_RATE_LIMITED", hint=0.01), None

    extractor = await _guarded_extractor(script, seen)
    assert await audit.resume_due_audit_retries(
        sessions=isolated, extractor=extractor, now=due) == 1
    # The post had one attempt left; resume spent exactly that one send
    # (no in-run 429 requeue beyond the per-post cap).
    assert len(seen) == 1
    status = _status(isolated, key)
    assert status["report"]["audit_state"] == "STALLED"
    assert status["queue"]["retry_available"] is False
    assert status["queue"]["retry_stalled_reason"] == "READER_ATTEMPTS_EXHAUSTED"
    assert _job(isolated, key)["status"] == "EXHAUSTED"


@pytest.mark.asyncio
async def test_resume_checks_pause_and_active_limits_before_any_send(isolated, monkeypatch):
    key, _seen = await _run_partial(isolated)
    job = _job(isolated, key)
    due = (job["due_at"] if job["due_at"].tzinfo else job["due_at"].replace(tzinfo=timezone.utc)) + timedelta(seconds=1)
    seen = []

    def script(text):
        return _decision("NON_SIGNAL", "AI_NO_SIGNAL"), None

    extractor = await _guarded_extractor(script, seen)
    # Owner global pause: no send, job stays scheduled for later.
    monkeypatch.setattr(audit, "channel_audit_globally_paused", lambda session: True)
    assert await audit.resume_due_audit_retries(
        sessions=isolated, extractor=extractor, now=due) == 0
    assert seen == []
    assert _job(isolated, key)["status"] == "SCHEDULED"
    monkeypatch.setattr(audit, "channel_audit_globally_paused", lambda session: False)
    # Another active audit for the same actor (3.3: one running per account)
    # defers the resume before any send.
    with isolated() as session:
        # Backdate the finished audit past the start cooldown so the new
        # reservation is refused only by the active limit it then holds.
        batch = session.get(HistoricalImportBatch, key)
        batch.created_at = datetime.now(timezone.utc) - timedelta(minutes=11)
    with isolated() as session:
        audit.reserve_public_audit(session, actor_id=1, source=SOURCE)
    assert await audit.resume_due_audit_retries(
        sessions=isolated, extractor=extractor, now=due) == 0
    assert seen == []
    assert _job(isolated, key)["status"] == "SCHEDULED"


def test_provider_usage_accumulates_per_send_without_duplication():
    budget = {"sends": 0, "core_requests": 0, "retries": 0}
    # Send 1: 429 after 2 provider attempts, no usage reported by provider.
    audit._record_send_usage(budget, {"provider_calls": 2, "prompt_tokens": None,
                                      "completion_tokens": None, "total_tokens": None,
                                      "cost": None, "currency": None,
                                      "unavailable_reason": "PROVIDER_USAGE_NOT_REPORTED"})
    # Send 2: success, 1 attempt with full usage and reported cost.
    audit._record_send_usage(budget, {"provider_calls": 1, "prompt_tokens": 100,
                                      "completion_tokens": 20, "total_tokens": 120,
                                      "cost": 0.001, "currency": "USD",
                                      "unavailable_reason": None})
    budget["sends"] = 2
    calls, usage = audit._budget_provider_measurement(budget)
    assert calls == 3  # every provider attempt across both sends
    # Tokens/cost: one send reported none, so totals stay null, never partial.
    assert usage["total_tokens"] is None and usage["cost"] is None
    assert usage["unavailable_reason"] == "PROVIDER_USAGE_NOT_REPORTED"
    # A send with no measurement at all makes even the call count unknown.
    budget2 = {"sends": 1}
    audit._record_send_usage(budget2, None)
    calls2, usage2 = audit._budget_provider_measurement(budget2)
    assert calls2 is None and usage2 is None


def test_ai_cost_totals_cover_every_send_or_stay_null():
    base = {"state": "NON_AUDITABLE", "reason": "EXTRACTION_UNAVAILABLE",
            "ai_read_sends": 1, "core_requests": 1,
            "provider_calls": 2, "provider_calls_source": "measured"}
    full = {**base, "provider_usage": {"total_tokens": 120, "cost": 0.001,
                                       "currency": "USD", "usage_complete": True,
                                       "cost_complete": True}}
    cost = audit._ai_cost([full], {"phase": "FINISHED", "scope_complete": True})
    assert cost["provider_tokens"] == 120
    assert cost["provider_cost"] == 0.001
    assert cost["provider_cost_currency"] == "USD"
    incomplete = {**base, "provider_usage": {"total_tokens": None, "cost": None,
                                             "currency": None, "usage_complete": False,
                                             "cost_complete": False,
                                             "unavailable_reason": "PROVIDER_USAGE_NOT_REPORTED"}}
    cost = audit._ai_cost([incomplete], {"phase": "FINISHED", "scope_complete": True})
    assert cost["provider_tokens"] is None and cost["provider_cost"] is None
    assert cost["provider_usage_unavailable_reason"] == "PROVIDER_USAGE_NOT_REPORTED"


def test_ai_service_measures_attempts_tokens_and_cost_per_request(monkeypatch):
    sys.path.insert(0, "ai_service")
    from services import parsing_utils

    usage = parsing_utils.begin_provider_usage()
    try:
        parsing_utils.record_provider_attempt(
            {"usage": {"prompt_tokens": 100, "completion_tokens": 20,
                       "total_tokens": 120, "cost": 0.001}})
        parsing_utils.record_provider_attempt(None)  # 429 body without usage
    finally:
        parsing_utils.end_provider_usage()
    measured = parsing_utils.provider_usage_summary(usage)
    assert measured["provider_calls"] == 2
    # Second attempt reported no usage: token/cost totals are null with a
    # named reason, never the first attempt presented as the whole.
    assert measured["total_tokens"] is None and measured["cost"] is None
    assert measured["unavailable_reason"] == "PROVIDER_USAGE_NOT_REPORTED"

    usage = parsing_utils.begin_provider_usage()
    try:
        parsing_utils.record_provider_attempt(
            {"usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 10,
                               "totalTokenCount": 60}})
    finally:
        parsing_utils.end_provider_usage()
    measured = parsing_utils.provider_usage_summary(usage)
    assert measured["provider_calls"] == 1
    assert measured["total_tokens"] == 60
    # Google-shaped reply reports tokens but no cost: cost null, named.
    assert measured["cost"] is None
    assert measured["unavailable_reason"] == "PROVIDER_COST_NOT_REPORTED"


@pytest.mark.asyncio
async def test_claim_admission_is_atomic_and_pause_after_claim_burns_nothing(isolated, monkeypatch):
    key, _seen = await _run_partial(isolated)
    job = _job(isolated, key)
    due = (job["due_at"] if job["due_at"].tzinfo else job["due_at"].replace(tzinfo=timezone.utc)) + timedelta(seconds=1)
    # A second due job for the same actor cannot also be admitted while
    # the first claim holds the one-per-account slot.
    key2, _ = await _run_partial(isolated, actor_id=2)
    with isolated() as session:
        job2 = session.query(ChannelAuditRetryJob).filter_by(batch_id=key2).one()
        job2.actor_id = 1
    claim = audit.claim_due_audit_retry(isolated, batch_id=key, now=due)
    assert claim
    assert audit.claim_due_audit_retry(isolated, batch_id=key2, now=due) is None
    assert _job(isolated, key2)["status"] == "SCHEDULED"
    # Owner pauses after the claim: the send boundary refuses without
    # burning the post's remaining attempt, and the job reschedules.
    monkeypatch.setattr(audit, "channel_audit_globally_paused", lambda session: True)
    seen = []
    extractor = await _guarded_extractor(
        lambda text: (_decision("NON_SIGNAL", "AI_NO_SIGNAL"), None), seen)
    await audit.execute_public_audit(
        key, sessions=isolated, extractor=extractor,
        _resume_claim_token=claim["claim_token"])
    assert seen == []
    status = _status(isolated, key)
    by_id = {item["message_id"]: item for item in status["items"]}
    assert by_id["402"]["ai_read_sends"] == 2  # untouched
    assert _job(isolated, key)["status"] == "SCHEDULED"


@pytest.mark.asyncio
async def test_crash_after_send_never_respends_or_invents_measurement(isolated):
    key, _seen = await _run_partial(isolated)
    job = _job(isolated, key)
    due = (job["due_at"] if job["due_at"].tzinfo else job["due_at"].replace(tzinfo=timezone.utc)) + timedelta(seconds=1)

    async def crashing_extractor(text, _actor):
        await audit._guard_attempt()  # third send leaves, then the worker dies
        raise RuntimeError("worker died before settlement")

    assert await audit.resume_due_audit_retries(
        sessions=isolated, extractor=crashing_extractor, now=due) == 1
    status = _status(isolated, key)
    by_id = {item["message_id"]: item for item in status["items"]}
    # The spent attempt survived the crash in the durable item.
    assert by_id["402"]["ai_read_sends"] == 3
    assert by_id["402"]["provider_calls"] is None
    # Lease expires; takeover must not send a fourth time.
    with isolated() as session:
        job_row = session.query(ChannelAuditRetryJob).filter_by(batch_id=key).one()
        job_row.lease_until = datetime.now(timezone.utc) - timedelta(seconds=1)
        if job_row.status == "SCHEDULED":
            job_row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    seen = []
    extractor = await _guarded_extractor(
        lambda text: (_decision("NON_SIGNAL", "AI_NO_SIGNAL"), None), seen)
    await audit.resume_due_audit_retries(
        sessions=isolated, extractor=extractor,
        now=datetime.now(timezone.utc) + timedelta(seconds=1))
    assert seen == []
    status = _status(isolated, key)
    by_id = {item["message_id"]: item for item in status["items"]}
    assert by_id["402"]["ai_read_sends"] == 3
    assert status["ai_cost"]["provider_calls"] is None
    assert status["ai_cost"]["provider_tokens"] is None
    assert _job(isolated, key)["status"] == "EXHAUSTED"


@pytest.mark.asyncio
async def test_replay_only_failure_is_never_reread_and_one_send_per_round(isolated):
    key, _seen = await _run_partial(isolated)
    # The unread row's reading actually succeeded; only replay failed.
    with isolated() as session:
        from capitalguard.infrastructure.db.models import HistoricalForwardReceipt
        for receipt in session.query(HistoricalForwardReceipt).filter_by(batch_id=key):
            item = dict((receipt.metadata_json or {}).get("channel_audit_item") or {})
            if item.get("reason") == "EXTRACTION_RATE_LIMITED":
                item["reason"] = "CORE_REPLAY_UNAVAILABLE"
                receipt.metadata_json = {**(receipt.metadata_json or {}),
                                         "channel_audit_item": item}
    job = _job(isolated, key)
    due = (job["due_at"] if job["due_at"].tzinfo else job["due_at"].replace(tzinfo=timezone.utc)) + timedelta(seconds=1)
    seen = []
    extractor = await _guarded_extractor(
        lambda text: (_decision("NON_SIGNAL", "AI_NO_SIGNAL"), None), seen)
    await audit.resume_due_audit_retries(sessions=isolated, extractor=extractor, now=due)
    assert seen == []  # no second paid reading
    assert _job(isolated, key)["status"] == "EXHAUSTED"
    assert _job(isolated, key)["last_reason"] == "CORE_REPLAY_UNAVAILABLE"

    # One Core send per due row per resume round, retries included.
    key2, _ = await _run_partial(isolated, actor_id=2)
    job2 = _job(isolated, key2)
    due2 = (job2["due_at"] if job2["due_at"].tzinfo else job2["due_at"].replace(tzinfo=timezone.utc)) + timedelta(seconds=1)
    sends = []

    async def greedy_extractor(text, _actor):
        await audit._guard_attempt()
        sends.append(text)
        await audit._guard_attempt()  # transport/feedback retry: refused
        sends.append(text)
        return _decision("NON_SIGNAL", "AI_NO_SIGNAL"), None

    await audit.resume_due_audit_retries(
        sessions=isolated, extractor=greedy_extractor, now=due2)
    assert len(sends) == 1
    with isolated() as session:
        status2 = audit.public_audit_status(session, actor_id=2, audit_id=key2)
    by_id = {item["message_id"]: item for item in status2["items"]}
    assert by_id["402"]["ai_read_sends"] == 3


def test_ai_cost_currency_conflict_reason_and_proven_zero():
    base = {"state": "NON_AUDITABLE", "reason": "EXTRACTION_UNAVAILABLE",
            "ai_read_sends": 1, "core_requests": 1,
            "provider_calls": 1, "provider_calls_source": "measured"}
    usd = {**base, "provider_usage": {"total_tokens": 10, "cost": 0.1, "currency": "USD",
                                      "usage_complete": True, "cost_complete": True,
                                      "measured_sends": 1}}
    eur = {**base, "provider_usage": {"total_tokens": 10, "cost": 0.1, "currency": "EUR",
                                      "usage_complete": True, "cost_complete": True,
                                      "measured_sends": 1}}
    cost = audit._ai_cost([usd, eur], {"phase": "FINISHED", "scope_complete": True})
    assert cost["provider_cost"] is None
    assert cost["provider_usage_unavailable_reason"] == "PROVIDER_COST_CURRENCY_MISMATCH"
    zero = {"state": "EXCLUDED", "reason": "X", "ai_read_sends": 0,
            "core_requests": 0, "provider_calls": 0,
            "provider_calls_source": "no_core_request"}
    cost = audit._ai_cost([zero], {"phase": "FINISHED", "scope_complete": True})
    assert cost["provider_calls"] == 0
    assert cost["provider_tokens"] == 0 and cost["provider_cost"] == 0.0
    assert cost["provider_usage_unavailable_reason"] is None


@pytest.mark.asyncio
async def test_ai_to_core_usage_contract_429_then_success(monkeypatch):
    """Actual wire contract: ai-service endpoint -> Core HTTP client.

    The real FastAPI /ai/parse app answers (429 with measured usage,
    then success, then a post-provider validation failure) and the real
    Core make_http_ai_call consumes it; Core's account must cover every
    send or keep the missing part null."""
    import httpx
    sys.path.insert(0, "ai_service")
    import main as ai_main
    from capitalguard.application.services.historical_ai_routing import (
        AiProviderError, AiRateLimitedError, make_http_ai_call)

    usage_429 = {"provider_calls": 2, "prompt_tokens": None, "completion_tokens": None,
                 "total_tokens": None, "cost": None, "currency": None,
                 "usage_complete": False, "cost_complete": False,
                 "unavailable_reason": "PROVIDER_USAGE_NOT_REPORTED"}
    usage_ok = {"provider_calls": 1, "prompt_tokens": 100, "completion_tokens": 20,
                "total_tokens": 120, "cost": 0.001, "currency": "USD",
                "usage_complete": True, "cost_complete": True,
                "unavailable_reason": None}
    outcomes = [
        {"status": "error", "error_code": "provider_rate_limited",
         "retry_after_seconds": 7, "provider_usage": usage_429},
        {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG",
                                       "entry_levels": [], "targets": []},
         "provider_usage": usage_ok},
        # Provider answered and was measured; serialization then fails.
        {"status": "success", "data": {"asset": "BTCUSDT", "targets": "broken"},
         "provider_usage": usage_ok},
    ]

    class FakeManager:
        def __init__(self, **_kwargs):
            self.provider_usage = None

        async def analyze(self):
            outcome = outcomes.pop(0)
            self.provider_usage = outcome.get("provider_usage")
            return outcome

    monkeypatch.setattr(ai_main, "ParsingManager", FakeManager)
    transport = httpx.ASGITransport(app=ai_main.app)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda *a, **kw: real_client(transport=transport, base_url="http://ai"))
    call = make_http_ai_call("http://ai/ai/parse", 1, ai_only=True)
    budget = {"sends": 0, "core_requests": 0, "retries": 0}
    with pytest.raises(AiRateLimitedError) as caught:
        await call("شراء BTCUSDT دخول 100 وقف 90 هدف 110")
    audit._record_send_usage(budget, caught.value.provider_usage)
    body = await call("شراء BTCUSDT دخول 100 وقف 90 هدف 110")
    audit._record_send_usage(budget, body.get("provider_usage"))
    budget["sends"] = 2
    calls, usage = audit._budget_provider_measurement(budget)
    assert calls == 3  # 2 attempts behind the 429 + 1 success
    assert usage["total_tokens"] is None and usage["cost"] is None
    assert usage["unavailable_reason"] == "PROVIDER_USAGE_NOT_REPORTED"
    # Post-provider validation failure still carries its measurement.
    body = await call("شراء BTCUSDT دخول 100 وقف 90 هدف 110")
    assert body["error_code"] == "validation_error"
    assert body["provider_usage"] == usage_ok


@pytest.mark.asyncio
async def test_pause_between_sends_is_seen_without_burning():
    audit._AUDIT_PAUSE_UNTIL = None
    audit._AUDIT_PROBE_NEEDED = False
    paused = {"value": False}
    budget = {"sends": 0, "core_requests": 0, "retries": 0}
    attempts_token = audit._AUDIT_ATTEMPTS.set(budget)
    pause_token = audit._AUDIT_OWNER_PAUSED.set(lambda: paused["value"])
    try:
        await audit._guard_attempt()
        assert budget["sends"] == 1
        paused["value"] = True  # owner commits pause between sends
        with pytest.raises(audit._AuditOwnerPause):
            await audit._guard_attempt()
        assert budget["sends"] == 1  # no attempt burned
    finally:
        audit._AUDIT_ATTEMPTS.reset(attempts_token)
        audit._AUDIT_OWNER_PAUSED.reset(pause_token)


@pytest.mark.asyncio
async def test_expired_claim_takeover_uses_same_admission_check(isolated):
    key, _seen = await _run_partial(isolated)
    job = _job(isolated, key)
    due = (job["due_at"] if job["due_at"].tzinfo else job["due_at"].replace(tzinfo=timezone.utc)) + timedelta(seconds=1)
    claim = audit.claim_due_audit_retry(isolated, batch_id=key, now=due)
    assert claim
    # Worker dies before PROCESSING; lease expires. A new reservation for
    # the same actor takes the slot; takeover must then be refused by
    # the same in-transaction admission check, not slip past it.
    with isolated() as session:
        job_row = session.query(ChannelAuditRetryJob).filter_by(batch_id=key).one()
        job_row.lease_until = datetime.now(timezone.utc) - timedelta(seconds=1)
        batch = session.get(HistoricalImportBatch, key)
        batch.created_at = datetime.now(timezone.utc) - timedelta(minutes=11)
    with isolated() as session:
        audit.reserve_public_audit(session, actor_id=1, source=SOURCE)
    assert audit.claim_due_audit_retry(
        isolated, batch_id=key,
        now=datetime.now(timezone.utc) + timedelta(seconds=1)) is None
    assert _job(isolated, key)["status"] == "CLAIMED"  # unchanged, retryable later


@pytest.mark.asyncio
async def test_attempt_stamp_wait_never_blocks_event_loop():
    import time as _time
    audit._AUDIT_PAUSE_UNTIL = None
    audit._AUDIT_PROBE_NEEDED = False
    budget = {"sends": 0, "core_requests": 0, "retries": 0, "receipt_id": 1}
    attempts_token = audit._AUDIT_ATTEMPTS.set(budget)
    persist_token = audit._AUDIT_ATTEMPT_PERSIST.set(
        lambda rid, sends: _time.sleep(0.4))  # fence held by a settlement
    try:
        ticks = 0

        async def ticker():
            nonlocal ticks
            for _ in range(8):
                await asyncio.sleep(0.05)
                ticks += 1

        guard_task = asyncio.create_task(audit._guard_attempt())
        ticker_task = asyncio.create_task(ticker())
        await asyncio.sleep(0.15)
        # Held-event assertion: ticks advanced while the stamp was
        # still waiting, not merely by the time everything finished.
        assert not guard_task.done()
        assert ticks >= 2
        await asyncio.gather(guard_task, ticker_task)
        assert budget["sends"] == 1
        assert ticks == 8
    finally:
        audit._AUDIT_ATTEMPTS.reset(attempts_token)
        audit._AUDIT_ATTEMPT_PERSIST.reset(persist_token)


@pytest.mark.asyncio
async def test_takeover_at_entry_old_worker_writes_nothing(isolated):
    key, _seen = await _run_partial(isolated)
    job = _job(isolated, key)
    due = (job["due_at"] if job["due_at"].tzinfo else job["due_at"].replace(tzinfo=timezone.utc)) + timedelta(seconds=1)
    old_claim = audit.claim_due_audit_retry(isolated, batch_id=key, now=due)
    assert old_claim
    with isolated() as session:
        job_row = session.query(ChannelAuditRetryJob).filter_by(batch_id=key).one()
        job_row.lease_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    new_claim = audit.claim_due_audit_retry(
        isolated, batch_id=key,
        now=datetime.now(timezone.utc) + timedelta(seconds=1))
    assert new_claim and new_claim["claim_token"] != old_claim["claim_token"]
    seen = []
    extractor = await _guarded_extractor(
        lambda text: (_decision("NON_SIGNAL", "AI_NO_SIGNAL"), None), seen)
    await audit.execute_public_audit(
        key, sessions=isolated, extractor=extractor,
        _resume_claim_token=old_claim["claim_token"])
    assert seen == []
    assert _status(isolated, key)["phase"] == "FINISHED"  # not flipped by old worker


@pytest.mark.asyncio
async def test_pause_committed_during_fence_wait_burns_nothing(isolated, monkeypatch):
    key, _seen = await _run_partial(isolated)
    job = _job(isolated, key)
    due = (job["due_at"] if job["due_at"].tzinfo else job["due_at"].replace(tzinfo=timezone.utc)) + timedelta(seconds=1)
    claim = audit.claim_due_audit_retry(isolated, batch_id=key, now=due)
    assert claim
    # First read (guard pre-check) unpaused; the owner commits the pause
    # while the attempt stamp waits on the fence, so the in-fence
    # recheck must see it and refuse without burning the attempt.
    reads = {"n": 0}

    def pause_reads(session):
        reads["n"] += 1
        return reads["n"] > 1

    monkeypatch.setattr(audit, "channel_audit_globally_paused", pause_reads)
    seen = []
    extractor = await _guarded_extractor(
        lambda text: (_decision("NON_SIGNAL", "AI_NO_SIGNAL"), None), seen)
    await audit.execute_public_audit(
        key, sessions=isolated, extractor=extractor,
        _resume_claim_token=claim["claim_token"])
    assert seen == []
    by_id = {item["message_id"]: item for item in _status(isolated, key)["items"]}
    assert by_id["402"]["ai_read_sends"] == 2
    assert _job(isolated, key)["status"] == "SCHEDULED"
