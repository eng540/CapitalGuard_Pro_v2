"""P2 follow-ups: pin the delivery processing lease at 600s (a), pin the activation retry
delays (2, 10, 30) and the resulting exactly-4-attempts behavior (b), and prove the backoff
between SENT-record write attempts (c).

Each pin is mutation-checked: changing the pinned constant or the derived attempt/backoff
behavior must fail these tests (verified by mutating the source during development)."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from capitalguard.application.services.creation_service import CreationService
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.models import (
    OrderTypeEnum, PublicationDelivery, PublicationDeliveryStatus as St,
    Recommendation, RecommendationStatusEnum,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository

MOD = "capitalguard.application.services.publication_outbox_service.session_scope"
SLEEP = "capitalguard.application.services.publication_outbox_service.asyncio.sleep"
CS_SLEEP = "capitalguard.application.services.creation_service.asyncio.sleep"


def _rec(session, shadow=False):
    r = Recommendation(
        analyst_id=1, asset="ETHUSDT", side="SHORT", entry=Decimal("2000"), stop_loss=Decimal("2050"),
        targets=[{"price": "1950", "close_percent": 100.0}], status=RecommendationStatusEnum.PENDING,
        order_type=OrderTypeEnum.LIMIT, market="Futures", is_shadow=shadow,
    )
    session.add(r)
    session.flush()
    return r


def _bind(monkeypatch, session):
    @contextmanager
    def scope():
        yield session
    monkeypatch.setattr(MOD, scope)


def _setup(db_session, monkeypatch, notifier):
    rec = _rec(db_session)
    repo = RecommendationRepository()
    svc = PublicationOutboxService(repo, notifier, max_attempts=3)
    d = svc.enqueue_create_deliveries(db_session, rec.id, [-1001])[0]
    db_session.flush()
    _bind(monkeypatch, db_session)
    return rec, repo, svc, d


def _status(db_session, d):
    db_session.expire_all()
    return db_session.query(PublicationDelivery).filter_by(id=d.id).one()


def _record_sleep(monkeypatch, target):
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(target, fake_sleep)
    return sleeps


# ---- (a) delivery processing lease pinned at 600 seconds
def test_processing_lease_constant_is_600_seconds():
    assert PublicationOutboxService.PROCESSING_LEASE_SECONDS == 600.0
    svc = PublicationOutboxService(repo=MagicMock(), notifier=MagicMock())
    assert svc.processing_lease_seconds == 600.0, "constructor default must be the pinned lease"


def test_processing_lease_boundary_recovers_only_rows_untouched_over_600_seconds(db_session, monkeypatch):
    notifier = MagicMock()
    notifier.bot_username = "B"
    svc = PublicationOutboxService(RecommendationRepository(), notifier)
    stale_rec = _rec(db_session)
    stale = svc.enqueue_create_deliveries(db_session, stale_rec.id, [-1001])[0]
    fresh_rec = _rec(db_session)
    fresh = svc.enqueue_create_deliveries(db_session, fresh_rec.id, [-1002])[0]
    db_session.flush()
    now = datetime.now(timezone.utc)
    db_session.query(PublicationDelivery).filter_by(id=stale.id).update(
        {"status": St.PROCESSING.value, "attempts": 1, "updated_at": now - timedelta(seconds=601)})
    db_session.query(PublicationDelivery).filter_by(id=fresh.id).update(
        {"status": St.PROCESSING.value, "attempts": 1, "updated_at": now - timedelta(seconds=599)})
    db_session.flush()
    _bind(monkeypatch, db_session)

    assert svc.recover_stale_processing() == 1, "only the row untouched longer than the 600s lease is recovered"
    # A claimed CREATE with no acceptance record may already stand in the
    # channel: recovery seals it unconfirmed instead of re-publishing.
    assert _status(db_session, stale).status == St.FAILED.value
    assert _status(db_session, stale).last_error == "CREATE_SEND_UNCONFIRMED"
    assert _status(db_session, fresh).status == St.PROCESSING.value, "a row inside the lease still belongs to its worker"


# ---- (b) activation retry delays pinned at (2, 10, 30): exactly 4 attempts
def test_activation_retry_delays_constant_is_pinned():
    assert CreationService.ACTIVATION_RETRY_DELAYS == (2.0, 10.0, 30.0)


@pytest.mark.asyncio
async def test_activation_makes_exactly_four_attempts_with_the_pinned_delays(monkeypatch):
    svc = CreationService(
        repo=SimpleNamespace(get=lambda *_: SimpleNamespace(native_acceptance_revision=None)),
        notifier=SimpleNamespace(), market_data_service=SimpleNamespace(),
        price_service=SimpleNamespace(), dedup_service=SimpleNamespace(),
    )
    svc._activate_once = AsyncMock(return_value=False)
    from capitalguard.application.services import creation_service
    from contextlib import nullcontext
    monkeypatch.setattr(creation_service, "independent_read_session", nullcontext)
    notes = []

    async def notify(user_id, text, **k):
        notes.append(text)

    svc._notify_user_trade_update = notify
    sleeps = _record_sleep(monkeypatch, CS_SLEEP)

    assert await svc.background_publish_and_index(rec_id=7, user_db_id=1) is False
    assert svc._activate_once.await_count == 4, "initial attempt plus one retry per pinned delay"
    assert sleeps == [2.0, 10.0, 30.0], "each retry waits its pinned delay, in order"
    # D private face: no raw internal reference in the analyst notice.
    assert len(notes) == 1 and "#7" not in notes[0] and "تعذّر تفعيل" in notes[0], "analyst is told once after the attempts are exhausted"


# ---- (c) backoff between SENT-record write attempts
def test_sent_write_retry_delays_constant_is_pinned():
    assert PublicationOutboxService.SENT_WRITE_RETRY_DELAYS == (0.5, 1.0)


@pytest.mark.asyncio
async def test_sent_write_persistent_failure_backs_off_between_attempts(db_session, monkeypatch):
    notifier = MagicMock()
    notifier.bot_username = "B"
    state = {"armed": False}

    async def post(*a, **k):
        state["armed"] = True
        return (-1001, 5)

    notifier.post_to_channel = post
    rec, repo, svc, d = _setup(db_session, monkeypatch, notifier)

    @contextmanager
    def always_fail():
        if state["armed"]:
            raise RuntimeError("db down")
        yield db_session

    monkeypatch.setattr(MOD, always_fail)
    sleeps = _record_sleep(monkeypatch, SLEEP)

    r = await svc._deliver_one(d.id, repo._to_entity(rec))
    assert r["bucket"] == "failed" and r["item"]["error"] == "SENT_RECORD_FAILED"
    assert sleeps == [0.5, 1.0], "one backoff before each re-attempt of the SENT write, in pinned order"
    assert _status(db_session, d).status == St.PROCESSING.value, "Telegram accepted the message; the row must not retry the send"


@pytest.mark.asyncio
async def test_sent_write_succeeds_after_one_backoff(db_session, monkeypatch):
    notifier = MagicMock()
    notifier.bot_username = "B"
    state = {"armed": False, "failed": False}

    async def post(*a, **k):
        state["armed"] = True
        return (-1001, 777)

    notifier.post_to_channel = post
    rec, repo, svc, d = _setup(db_session, monkeypatch, notifier)

    calls = {"post_arm": 0}

    @contextmanager
    def flaky():
        if state["armed"]:
            calls["post_arm"] += 1
            # Outputs-C writes the accepted marker first (its failure is
            # logged and recovery seals unconfirmed); fail the SENT write
            # itself, the second post-acceptance session.
            if calls["post_arm"] == 2 and not state["failed"]:
                state["failed"] = True
                raise RuntimeError("db blip")
        yield db_session

    monkeypatch.setattr(MOD, flaky)
    sleeps = _record_sleep(monkeypatch, SLEEP)

    r = await svc._deliver_one(d.id, repo._to_entity(rec))
    assert r["bucket"] == "success"
    assert sleeps == [0.5], "exactly one backoff separates the failed first write from the successful retry"
    row = _status(db_session, d)
    assert row.status == St.SENT.value and row.telegram_message_id == 777
