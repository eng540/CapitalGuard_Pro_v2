"""Outputs D, sixth reviewer round (head b659c772): one blocker.

Destination-wide cooldown/busy gates were checked inside each claim
UPDATE, but under PostgreSQL READ COMMITTED two simultaneous claims on
*different* rows each miss the other's uncommitted claim in those
subqueries, so both could win and both send to the admin chat — and the
second send could land inside a RetryAfter the first was about to draw.
Claim transactions for one destination now serialize on a single
database point (transaction-scoped advisory lock keyed by the admin
chat, the identity_service pattern), held only for the short claim
transaction and released at its commit, before the Telegram await; the
loser's claim UPDATE then reads a fresh snapshot and refuses on the
winner's committed claim or recorded cooldown.

Outcome accounting was also status-fenced: a request decided between
claim and Telegram's reply matched no accounting update, so its
RetryAfter cooldown was never recorded and another request could send
inside the ban.  Accounting is now token-fenced only, and the provider
cooldown is preserved destination-wide whatever the causing row's
status or claim now is, never shortened or erased by a later outcome.

No PostgreSQL server exists in this environment, so the simultaneous
claim test is an equivalent simulation: it emulates exactly the two
PostgreSQL semantics the fix relies on — pg_advisory_xact_lock blocks
until the holder's transaction ends, and a statement after it reads
post-commit state — while forcing the interleaving READ COMMITTED
allows (both claim transactions open before either commits) and
asserting the loser's claim UPDATE is issued only after the winner
commits.  On the pre-fix head there is no lock acquisition at all and
the ordering assertions fail.
"""
import asyncio
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import event

from tests.test_outputs_d_blockers3_20261224 import (  # noqa: F401  (fixture)
    _aware, _bot, _row, upgrade_db)
from tests.test_outputs_d_blockers5_20261224 import (
    _assert_b_blocked_every_path, _expire_cooldown, _seed_two)


def _mutate(factory, request_id, **values):
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    with factory() as s:
        row = s.get(AnalystUpgradeRequest, request_id)
        for key, value in values.items():
            setattr(row, key, value)
        s.commit()


@pytest.mark.parametrize("decided", ["approved", "rejected"])
def test_retry_after_preserved_when_a_decided_between_claim_and_reply(
        upgrade_db, decided):
    """A is decided while its notice send is in flight; the RetryAfter it
    then draws still binds B on every path until expiry."""
    from telegram.error import RetryAfter
    from capitalguard.interfaces.telegram import commands as c
    a_id, b_id = _seed_two(upgrade_db)

    async def send(**kwargs):
        _mutate(upgrade_db, a_id, status=decided)  # owner decides mid-send
        raise RetryAfter(7200)

    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=send)
    assert asyncio.run(c._deliver_upgrade_notice(bot, a_id)) is False
    row_a = _row(upgrade_db, a_id)
    assert row_a.status == decided  # decision untouched
    assert row_a.owner_notice_claim_token is None  # claim released
    assert _aware(row_a.owner_notice_retry_after_until) > (
        datetime.now(timezone.utc) + timedelta(seconds=7000))
    # Sweep-selected, manual and due-only claims for B all refuse.
    _assert_b_blocked_every_path(upgrade_db, bot, b_id)
    _expire_cooldown(upgrade_db, a_id)
    bot.send_message = AsyncMock(return_value=None)
    assert asyncio.run(c._deliver_upgrade_notice(bot, b_id)) is True
    assert _row(upgrade_db, b_id).owner_notified_at is not None


def test_success_when_a_decided_mid_send_releases_destination(upgrade_db):
    from capitalguard.interfaces.telegram import commands as c
    a_id, b_id = _seed_two(upgrade_db)

    async def send(**kwargs):
        _mutate(upgrade_db, a_id, status="approved")

    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=send)
    assert asyncio.run(c._deliver_upgrade_notice(bot, a_id)) is True
    row_a = _row(upgrade_db, a_id)
    assert row_a.owner_notice_claim_token is None  # not held to lease expiry
    assert row_a.owner_notified_at is not None
    # B is not stuck behind a decided request's claim.
    assert asyncio.run(c._deliver_upgrade_notice(bot, b_id)) is True
    assert bot.send_message.await_count == 2


def test_retry_after_recorded_even_if_claim_superseded_token_fenced(
        upgrade_db):
    """Lease expiry + reclaim mid-send: the stale sender's RetryAfter is
    still preserved for the destination, but its accounting must not
    clobber the newer claim token."""
    from telegram.error import RetryAfter
    from capitalguard.interfaces.telegram import commands as c
    a_id, b_id = _seed_two(upgrade_db)

    async def send(**kwargs):
        _mutate(upgrade_db, a_id, status="approved",
                owner_notice_claim_token="newer-claim",
                owner_notice_claim_expires_at=(
                    datetime.now(timezone.utc) + timedelta(seconds=120)))
        raise RetryAfter(7200)

    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=send)
    assert asyncio.run(c._deliver_upgrade_notice(bot, a_id)) is False
    row_a = _row(upgrade_db, a_id)
    assert row_a.owner_notice_claim_token == "newer-claim"  # not clobbered
    assert _aware(row_a.owner_notice_retry_after_until) > (
        datetime.now(timezone.utc) + timedelta(seconds=7000))
    # Newer claim finishes; the recorded cooldown alone still binds B.
    _mutate(upgrade_db, a_id, owner_notice_claim_token=None,
            owner_notice_claim_expires_at=None)
    _assert_b_blocked_every_path(upgrade_db, bot, b_id)


@pytest.mark.parametrize("outcome", ["success", "ordinary_failure"])
def test_outcome_never_erases_unexpired_cooldown(upgrade_db, outcome):
    """A cooldown recorded by a stale sender while this send was in
    flight survives this sender's success/ordinary-failure accounting."""
    from telegram.error import BadRequest
    from capitalguard.interfaces.telegram import commands as c
    a_id, b_id = _seed_two(upgrade_db)
    standing = datetime.now(timezone.utc) + timedelta(hours=2)

    async def send(**kwargs):
        _mutate(upgrade_db, a_id, owner_notice_retry_after_until=standing)
        if outcome == "ordinary_failure":
            raise BadRequest("chat not found")

    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=send)
    assert asyncio.run(c._deliver_upgrade_notice(bot, a_id)) is (
        outcome == "success")
    assert _aware(_row(upgrade_db, a_id).owner_notice_retry_after_until) > (
        datetime.now(timezone.utc) + timedelta(hours=1))
    _assert_b_blocked_every_path(upgrade_db, bot, b_id)


def test_shorter_retry_after_never_shortens_standing_cooldown(upgrade_db):
    from telegram.error import RetryAfter
    from capitalguard.interfaces.telegram import commands as c
    a_id, _b_id = _seed_two(upgrade_db)

    async def send(**kwargs):
        _mutate(upgrade_db, a_id,
                owner_notice_retry_after_until=(
                    datetime.now(timezone.utc) + timedelta(hours=4)))
        raise RetryAfter(60)

    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=send)
    assert asyncio.run(c._deliver_upgrade_notice(bot, a_id)) is False
    assert _aware(_row(upgrade_db, a_id).owner_notice_retry_after_until) > (
        datetime.now(timezone.utc) + timedelta(hours=3))


def test_simultaneous_claims_serialize_at_destination_point(
        upgrade_db, monkeypatch):
    """Two claim transactions open before either commits (the READ
    COMMITTED interleaving): exactly one wins.  The advisory lock is
    emulated with its PostgreSQL semantics; the winner's commit is held
    open after its claim UPDATE while the loser attempts its claim."""
    from capitalguard.interfaces.telegram import commands as c
    a_id, b_id = _seed_two(upgrade_db)
    events, events_lock = [], threading.Lock()

    def record(name):
        with events_lock:
            events.append(f"{threading.current_thread().name}:{name}")

    advisory = threading.Lock()
    a_uncommitted = threading.Event()
    release_a_commit = threading.Event()
    a_send_started = threading.Event()
    release_a_send = threading.Event()
    sends = []

    class PgEmulatingSession:
        """Delegates to the real session; intercepts only the advisory
        lock statement, applying pg_advisory_xact_lock semantics (held
        to transaction end) and reports a PostgreSQL bind so the
        production lock path is the one exercised."""

        def __init__(self, real):
            self._real = real
            self._holds_lock = False
            self._paused_once = False

        def __getattr__(self, name):
            return getattr(self._real, name)

        def get_bind(self):
            return SimpleNamespace(
                dialect=SimpleNamespace(name="postgresql"))

        def execute(self, statement, params=None):
            if "pg_advisory_xact_lock" in str(statement):
                record("lock-attempt")
                advisory.acquire()
                self._holds_lock = True
                record("lock-acquired")
                return MagicMock()
            return self._real.execute(statement, params)

        def _release_lock(self):
            if self._holds_lock:
                self._holds_lock = False
                advisory.release()

        def commit(self):
            if (threading.current_thread().name == "claim-A"
                    and not self._paused_once):
                self._paused_once = True
                record("claim-updated-uncommitted")
                a_uncommitted.set()
                assert release_a_commit.wait(10)
            self._real.commit()
            record("committed")
            self._release_lock()

        def rollback(self):
            self._real.rollback()
            self._release_lock()

        def close(self):
            self._release_lock()
            self._real.close()

    @contextmanager
    def scope():
        session = PgEmulatingSession(upgrade_db())
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr(
        "capitalguard.infrastructure.db.uow.session_scope", scope)

    with upgrade_db() as probe:
        engine = probe.get_bind()

    @event.listens_for(engine, "before_cursor_execute")
    def _claim_updates(_conn, _cursor, statement, _params, _ctx, _many):
        if statement.startswith("UPDATE analyst_upgrade_requests") \
                and "owner_notice_attempts" in statement:
            record("claim-update")

    async def send_a(**kwargs):
        sends.append(kwargs["chat_id"])
        a_send_started.set()
        while not release_a_send.is_set():
            await asyncio.sleep(0.01)

    bot_a = MagicMock()
    bot_a.send_message = AsyncMock(side_effect=send_a)
    bot_b = MagicMock()
    bot_b.send_message = AsyncMock(return_value=None)
    results = {}

    def run(name, bot, request_id):
        results[name] = asyncio.run(c._deliver_upgrade_notice(bot, request_id))

    thread_a = threading.Thread(
        target=run, args=("A", bot_a, a_id), name="claim-A")
    thread_b = threading.Thread(
        target=run, args=("B", bot_b, b_id), name="claim-B")
    thread_a.start()
    assert a_uncommitted.wait(10)  # A claim UPDATE done, txn still open
    thread_b.start()
    deadline = time.time() + 10
    while "claim-B:lock-attempt" not in events and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.3)
    # B is blocked at the serialization point: no lock, no claim UPDATE,
    # no send, while A's transaction is uncommitted.
    assert thread_b.is_alive()
    assert "claim-B:lock-acquired" not in events
    assert "claim-B:claim-update" not in events
    assert sends == [] and bot_b.send_message.await_count == 0
    assert _row(upgrade_db, b_id).owner_notice_attempts == 0

    release_a_commit.set()
    assert a_send_started.wait(10)
    thread_b.join(10)
    assert not thread_b.is_alive()
    # B acquired the lock and issued its claim UPDATE only after A
    # committed, while A's Telegram send was still in flight (no DB lock
    # held across the await) — and refused on A's committed claim.
    assert results["B"] is False
    assert bot_b.send_message.await_count == 0
    order = {name: events.index(name) for name in (
        "claim-A:lock-acquired", "claim-A:claim-updated-uncommitted",
        "claim-B:lock-attempt", "claim-A:committed",
        "claim-B:lock-acquired", "claim-B:claim-update")}
    assert order["claim-A:lock-acquired"] \
        < order["claim-A:claim-updated-uncommitted"] \
        < order["claim-B:lock-attempt"] \
        < order["claim-A:committed"] \
        < order["claim-B:lock-acquired"] \
        < order["claim-B:claim-update"]
    assert _row(upgrade_db, b_id).owner_notice_attempts == 0

    release_a_send.set()
    thread_a.join(10)
    assert results["A"] is True
    assert sends == [999]  # exactly one sender reached Telegram
    assert _row(upgrade_db, a_id).owner_notified_at is not None
