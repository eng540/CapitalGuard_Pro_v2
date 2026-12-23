"""B5-preparation: PostgreSQL concurrency tests for the publication outbox.

These tests use a REAL PostgreSQL server (disposable), real threads and the
real PublicationOutboxService. Atomicity is observed through the number of
notifier (Telegram) sends and the final row state, never through mocks of the
claim logic. Ordering is forced with events/barriers, not sleeps.

Server selection (self-contained, no shared conftest changes):
  * CG_TEST_PG_URL=postgresql+psycopg2://127.0.0.1/cg_test_xxx plus
    CG_TEST_PG_CLUSTER_ID=<select system_identifier from pg_control_system()>
    (loopback/socket host + cg_test db name + exact cluster id are all required: the
    fixture TRUNCATEs tables), or
  * the optional `pgserver` package (pip install pgserver) which starts a
    throw-away local PostgreSQL in a temp dir.
Otherwise every test is skipped (never silently passes).

Status: atomic-claim and stale PROCESSING recovery invariants are enforced as normal tests
(the stale-PROCESSING test was a strict-xfail baseline until the sweep recovered such rows; the first
real-PostgreSQL CI run found it passing, so the marker was removed).

Ordinary channel lifecycle notices now cover the ambiguous send boundary too:
a fresh worker may never resend the attempted notice, even with explicit retry.
The general stale-lease recovery test still covers unrelated CREATE behavior.
"""
import asyncio
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.models import (
    OrderTypeEnum,
    PublicationDelivery,
    PublicationDeliveryStatus,
    PublishedMessage,
    Recommendation,
    RecommendationStatusEnum,
    User,
)
from capitalguard.infrastructure.db.models.base import Base

SVC = "capitalguard.application.services.publication_outbox_service"
CHANNEL = -100123


# ----------------------------------------------------------------- fixtures
_LOOPBACK = {"127.0.0.1", "::1", "localhost", "", None}


def _guard_external_url(url):
    """Destructive-test guard for CG_TEST_PG_URL: loopback/socket host, cg_test db name,
    and CG_TEST_PG_CLUSTER_ID equal to the live cluster's system_identifier."""
    from sqlalchemy.engine import make_url

    parsed = make_url(url)
    host = parsed.host or (parsed.query.get("host") or "")
    if not (host in _LOOPBACK or str(host).startswith("/")):
        pytest.skip("CG_TEST_PG_URL host must be loopback or a unix socket")
    if not (parsed.database or "").startswith("cg_test"):
        pytest.skip("CG_TEST_PG_URL database name must start with 'cg_test'")
    expected = os.environ.get("CG_TEST_PG_CLUSTER_ID")
    if not expected:
        pytest.skip("set CG_TEST_PG_CLUSTER_ID to the cluster system_identifier (select system_identifier from pg_control_system())")
    probe = create_engine(url)
    try:
        with probe.connect() as c:
            live = str(c.execute(text("select system_identifier from pg_control_system()")).scalar())
    finally:
        probe.dispose()
    if live != expected:
        pytest.skip("CG_TEST_PG_CLUSTER_ID does not match the live cluster; refusing to TRUNCATE")


@pytest.fixture(scope="module")
def pg_url(tmp_path_factory):
    url = os.environ.get("CG_TEST_PG_URL")
    if url:
        _guard_external_url(url)
        yield url
        return
    try:
        import pgserver
    except ImportError:
        pytest.skip("no PostgreSQL: set CG_TEST_PG_URL (+CG_TEST_PG_CLUSTER_ID) or pip install pgserver")
    server = pgserver.get_server(tmp_path_factory.mktemp("pg"), cleanup_mode="stop")
    yield server.get_uri().replace("postgresql://", "postgresql+psycopg2://", 1)
    server.cleanup()


@pytest.fixture(scope="module")
def pg_engine(pg_url):
    engine = create_engine(pg_url, pool_pre_ping=True)
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def pg(pg_engine, monkeypatch):
    with pg_engine.begin() as conn:
        conn.execute(text("TRUNCATE users CASCADE"))
    factory = sessionmaker(bind=pg_engine, expire_on_commit=False)

    @contextmanager
    def scope():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr(f"{SVC}.session_scope", scope)
    return SimpleNamespace(engine=pg_engine, scope=scope)


class StubRepo:
    """Repository stand-in: real rows are read, entity is minimal."""

    def __init__(self, on_get=None):
        self.on_get = on_get

    def get(self, session, rec_id):
        if self.on_get:
            self.on_get()
        return session.get(Recommendation, rec_id)

    @staticmethod
    def _to_entity(row):
        return SimpleNamespace(id=row.id)


class Notifier:
    """Counts real sends. The first send can be held until `release` is set."""

    bot_username = "TestBot"

    def __init__(self, hold_first=None):
        self.calls = []
        self._lock = threading.Lock()
        self.entered = threading.Event()
        self.hold_first = hold_first  # callable run inside first send, or None

    def post_to_channel(self, channel_id, entity, keyboard):
        with self._lock:
            self.calls.append(threading.current_thread().name)
            n = len(self.calls)
        if n == 1 and self.hold_first:
            self.entered.set()
            self.hold_first()
        return (channel_id, 9000 + n)


def _seed(pg, status="PENDING"):
    with pg.scope() as s:
        user = User(telegram_user_id=42, is_active=True)
        s.add(user)
        s.flush()
        rec = Recommendation(
            analyst_id=user.id, asset="ETHUSDT", side="SHORT",
            entry=Decimal("2000"), stop_loss=Decimal("2050"),
            targets=[{"price": "1950", "close_percent": 100.0}],
            status=RecommendationStatusEnum.PENDING,
            order_type=OrderTypeEnum.LIMIT, market="Futures", is_shadow=False,
        )
        s.add(rec)
        s.flush()
        svc = PublicationOutboxService(StubRepo(), Notifier())
        delivery = svc.enqueue_create_deliveries(s, rec.id, [CHANNEL])[0]
        s.flush()
        delivery.status = status
        return rec.id, delivery.id


def _row(pg, delivery_id):
    with pg.scope() as s:
        d = s.get(PublicationDelivery, delivery_id)
        return SimpleNamespace(status=d.status, attempts=d.attempts,
                               message_id=d.telegram_message_id)


def _published(pg, rec_id):
    with pg.scope() as s:
        return s.query(PublishedMessage).filter_by(recommendation_id=rec_id).count()


def _in_thread(name, coro_factory, out):
    def run():
        try:
            out[name] = asyncio.run(coro_factory())
        except BaseException as exc:  # surfaced by the test
            out[name] = exc
    t = threading.Thread(target=run, name=name, daemon=True)
    t.start()
    return t


# -------------------------------------------------------------------- tests
def test_pg_fixture_is_real_postgresql(pg):
    """Guard: the evidence below only counts if this is PostgreSQL."""
    with pg.engine.connect() as c:
        assert c.dialect.name == "postgresql"
        assert "PostgreSQL" in c.execute(text("select version()")).scalar()


def test_two_workers_deliver_same_row_only_one_send(pg):
    """Atomic claim: worker A claims the row and is mid-send (claim committed);
    worker B then runs on the same row. Exactly one Telegram send may happen."""
    rec_id, delivery_id = _seed(pg)
    release = threading.Event()
    notifier = Notifier(hold_first=lambda: release.wait(15))
    svc = PublicationOutboxService(StubRepo(), notifier)
    entity = StubRepo._to_entity(SimpleNamespace(id=rec_id))
    out = {}

    a = _in_thread("A", lambda: svc._deliver_one(delivery_id, entity), out)
    assert notifier.entered.wait(15), "worker A never reached the send"
    # A has committed its claim. B starts now on the very same row.
    b = _in_thread("B", lambda: svc._deliver_one(delivery_id, entity), out)
    b.join(timeout=3)  # a design that serialises B behind A's lock is also valid
    release.set()
    a.join(15)
    b.join(15)

    assert not isinstance(out.get("A"), BaseException), out.get("A")
    assert not isinstance(out.get("B"), BaseException), out.get("B")
    assert len(notifier.calls) == 1, f"duplicate Telegram sends: {notifier.calls}"
    assert _published(pg, rec_id) == 1
    assert _row(pg, delivery_id).status == PublicationDeliveryStatus.SENT.value


def test_two_process_due_once_workers_same_pending_row_only_one_send(pg):
    """Both workers select the same PENDING row before either claims it
    (barrier inside repo.get, i.e. between select and claim), then race."""
    rec_id, delivery_id = _seed(pg)
    barrier = threading.Barrier(2)

    def rendezvous():
        try:
            barrier.wait(timeout=3)
        except threading.BrokenBarrierError:
            pass  # atomic claim: the other worker found no work, never arrived

    state = {"done": 0}
    cond = threading.Condition()

    def hold():
        with cond:
            cond.wait_for(lambda: state["done"] >= 1, timeout=10)

    notifier = Notifier(hold_first=hold)
    svc = PublicationOutboxService(StubRepo(on_get=rendezvous), notifier)
    out = {}

    def make(name):
        async def work():
            try:
                return await svc.process_due_once()
            finally:
                with cond:
                    state["done"] += 1
                    cond.notify_all()
        return _in_thread(name, work, out)

    threads = [make("A"), make("B")]
    for t in threads:
        t.join(30)

    for name in ("A", "B"):
        assert not isinstance(out.get(name), BaseException), out.get(name)
    assert len(notifier.calls) == 1, f"duplicate Telegram sends: {notifier.calls}"
    assert _published(pg, rec_id) == 1
    assert _row(pg, delivery_id).status == PublicationDeliveryStatus.SENT.value


def test_stale_processing_row_is_not_stranded_forever(pg):
    """Lease recovery: a worker died after claiming (row PROCESSING, untouched
    for a day). The row must be re-examined by the next sweep and leave
    PROCESSING (re-sent, failed or flagged: which one is owner decision O1)."""
    rec_id, delivery_id = _seed(pg, status="PROCESSING")
    old = datetime.now(timezone.utc) - timedelta(days=1)
    with pg.engine.begin() as c:
        c.execute(
            text("UPDATE publication_deliveries SET attempts=1, next_attempt_at=:t, "
                 "updated_at=:t WHERE id=:i"), {"t": old, "i": delivery_id})
    notifier = Notifier()
    svc = PublicationOutboxService(StubRepo(), notifier)

    asyncio.run(svc.process_due_once())

    assert _row(pg, delivery_id).status != PublicationDeliveryStatus.PROCESSING.value


def test_fresh_processing_row_is_not_taken_over(pg):
    """Live lease: a row claimed just now by a running worker must not be
    picked up by another sweep (regression guard, passes on baseline)."""
    rec_id, delivery_id = _seed(pg, status="PROCESSING")
    with pg.engine.begin() as c:
        c.execute(text("UPDATE publication_deliveries SET attempts=1, "
                       "next_attempt_at=now()-interval '1 minute', updated_at=now() "
                       "WHERE id=:i"), {"i": delivery_id})
    notifier = Notifier()
    svc = PublicationOutboxService(StubRepo(), notifier)

    asyncio.run(svc.process_due_once())

    assert notifier.calls == []
    assert _row(pg, delivery_id).status == PublicationDeliveryStatus.PROCESSING.value


def test_stress_many_workers_many_rows_each_row_sent_exactly_once(pg):
    """8 threads sweep 12 due rows repeatedly: every row sent exactly once."""
    rows = []
    with pg.scope() as s:
        user = User(telegram_user_id=77, is_active=True)
        s.add(user)
        s.flush()
        rec = Recommendation(
            analyst_id=user.id, asset="BTCUSDT", side="LONG",
            entry=Decimal("100"), stop_loss=Decimal("90"),
            targets=[{"price": "110", "close_percent": 100.0}],
            status=RecommendationStatusEnum.PENDING,
            order_type=OrderTypeEnum.LIMIT, market="Futures", is_shadow=False,
        )
        s.add(rec)
        s.flush()
        svc = PublicationOutboxService(StubRepo(), Notifier())
        for d in svc.enqueue_create_deliveries(s, rec.id, [-2000 - i for i in range(12)]):
            rows.append(d.id)
        rec_id = rec.id
    sent = []
    lock = threading.Lock()

    class Counting(Notifier):
        def post_to_channel(self, channel_id, entity, keyboard):
            with lock:
                sent.append(channel_id)
            return (channel_id, 1)

    svc = PublicationOutboxService(StubRepo(), Counting())
    start = threading.Barrier(8)
    out = {}

    def sweep():
        start.wait(timeout=10)
        for _ in range(3):
            asyncio.run(svc.process_due_once())

    threads = [_in_thread(f"W{i}", lambda: _sweep_async(sweep), out) for i in range(8)]
    for t in threads:
        t.join(60)
    for name, val in out.items():
        assert not isinstance(val, BaseException), (name, val)
    assert sorted(sent) == sorted(set(sent)), "a channel got more than one send"
    assert len(sent) == 12
    for i in rows:
        assert _row(pg, i).status == PublicationDeliveryStatus.SENT.value
        assert _row(pg, i).attempts == 1


async def _sweep_async(fn):
    await asyncio.get_running_loop().run_in_executor(None, fn)


def test_send_failure_after_claim_releases_row_for_retry_and_next_worker_sends_once(pg):
    """Error path: failed send leaves RETRY (not stuck PROCESSING); a later worker sends once."""
    rec_id, delivery_id = _seed(pg)

    class Flaky(Notifier):
        def post_to_channel(self, channel_id, entity, keyboard):
            self.calls.append("x")
            if len(self.calls) == 1:
                raise RuntimeError("boom")
            return (channel_id, 5)

    notifier = Flaky()
    svc = PublicationOutboxService(StubRepo(), notifier, max_attempts=3)
    entity = StubRepo._to_entity(SimpleNamespace(id=rec_id))
    first = asyncio.run(svc._deliver_one(delivery_id, entity))
    assert first["bucket"] == "retry"
    assert _row(pg, delivery_id).status == PublicationDeliveryStatus.RETRY.value
    # Literal backoff: an immediate second call is not due yet (zero
    # contacts); once the schedule elapses the next worker sends once.
    immediate = asyncio.run(svc._deliver_one(delivery_id, entity))
    assert immediate["bucket"] == "skipped" and len(notifier.calls) == 1
    with pg.engine.begin() as conn:
        conn.execute(text("UPDATE publication_deliveries "
                          "SET next_attempt_at=now()-interval '1 minute' WHERE id=:i"),
                     {"i": delivery_id})
    second = asyncio.run(svc._deliver_one(delivery_id, entity))
    third = asyncio.run(svc._deliver_one(delivery_id, entity))
    assert second["bucket"] == "success" and third["bucket"] == "skipped"
    assert len(notifier.calls) == 2
    assert _published(pg, rec_id) == 1


# ---- status-specific behavior of the claim (B5 review notes 1-3) ----------
def _set(pg, delivery_id, status, attempts=1, next_attempt="now()-interval '1 minute'"):
    with pg.engine.begin() as c:
        c.execute(text(f"UPDATE publication_deliveries SET status=:s, attempts=:a, "
                       f"next_attempt_at={next_attempt} WHERE id=:i"),
                  {"s": status, "a": attempts, "i": delivery_id})


def _deliver(pg, rec_id, delivery_id, **kw):
    notifier = Notifier()
    svc = PublicationOutboxService(StubRepo(), notifier)
    entity = StubRepo._to_entity(SimpleNamespace(id=rec_id))
    return asyncio.run(svc._deliver_one(delivery_id, entity, **kw)), notifier


@pytest.mark.parametrize("status,reason", [
    ("PROCESSING", "Already claimed (PROCESSING)"),
    ("FAILED", "Terminal FAILED, not retried"),
    ("SENT", "Already sent"),
])
def test_direct_delivery_skips_non_claimable_status_with_specific_reason(pg, status, reason):
    rec_id, delivery_id = _seed(pg)
    _set(pg, delivery_id, status)
    result, notifier = _deliver(pg, rec_id, delivery_id)
    assert result["bucket"] == "skipped"
    assert result["item"]["reason"] == reason
    assert notifier.calls == []
    assert _row(pg, delivery_id).status == status


def test_explicit_publish_path_may_reattempt_failed_row_like_baseline(pg):
    """Compatibility: publish_for_recommendation could re-attempt a FAILED CREATE row
    before B5. Only that explicit path opts in (allow_failed_retry)."""
    rec_id, delivery_id = _seed(pg)
    _set(pg, delivery_id, "FAILED", attempts=5)
    result, notifier = _deliver(pg, rec_id, delivery_id, allow_failed_retry=True)
    assert result["bucket"] == "success"
    assert len(notifier.calls) == 1
    assert _row(pg, delivery_id).status == PublicationDeliveryStatus.SENT.value


def test_background_sweep_never_selects_failed_row(pg):
    rec_id, delivery_id = _seed(pg)
    _set(pg, delivery_id, "FAILED", attempts=5)
    notifier = Notifier()
    asyncio.run(PublicationOutboxService(StubRepo(), notifier).process_due_once())
    assert notifier.calls == []
    assert _row(pg, delivery_id).status == "FAILED"


def test_direct_call_honors_future_next_attempt_at_like_the_sweep(pg):
    """Outputs-C literal schedule: due-ness is enforced in the claim itself,
    so a direct call makes zero Telegram contacts before next_attempt_at,
    exactly like the background sweep."""
    rec_id, delivery_id = _seed(pg)
    _set(pg, delivery_id, "RETRY", next_attempt="now()+interval '1 hour'")
    result, notifier = _deliver(pg, rec_id, delivery_id)
    assert result["bucket"] == "skipped" and result["item"]["reason"] == "Not due yet"
    assert notifier.calls == []
    assert _row(pg, delivery_id).status == "RETRY"
    # ... while the background sweep honors the backoff:
    rec2, d2 = _seed_second(pg)
    _set(pg, d2, "RETRY", next_attempt="now()+interval '1 hour'")
    n2 = Notifier()
    asyncio.run(PublicationOutboxService(StubRepo(), n2).process_due_once())
    assert n2.calls == []


def _seed_second(pg):
    with pg.scope() as s:
        user = User(telegram_user_id=4242, is_active=True)
        s.add(user)
        s.flush()
        rec = Recommendation(
            analyst_id=user.id, asset="SOLUSDT", side="LONG",
            entry=Decimal("10"), stop_loss=Decimal("9"),
            targets=[{"price": "11", "close_percent": 100.0}],
            status=RecommendationStatusEnum.PENDING,
            order_type=OrderTypeEnum.LIMIT, market="Futures", is_shadow=False,
        )
        s.add(rec)
        s.flush()
        d = PublicationOutboxService(StubRepo(), Notifier()).enqueue_create_deliveries(s, rec.id, [-3001])[0]
        s.flush()
        return rec.id, d.id


class _Cancelled(BaseException):
    """Stands in for asyncio cancellation / process abort mid-send (not an Exception)."""


def test_cancel_mid_send_strands_processing_and_snapshot_makes_it_visible(pg):
    """Known open (O1): a BaseException mid-send leaves PROCESSING; no later worker takes it.
    This test pins the visibility, not a recovery policy."""
    rec_id, delivery_id = _seed(pg)

    class Dies(Notifier):
        def post_to_channel(self, channel_id, entity, keyboard):
            raise _Cancelled()

    svc = PublicationOutboxService(StubRepo(), Dies())
    entity = StubRepo._to_entity(SimpleNamespace(id=rec_id))
    with pytest.raises(_Cancelled):
        asyncio.run(svc._deliver_one(delivery_id, entity))
    row = _row(pg, delivery_id)
    assert (row.status, row.attempts) == ("PROCESSING", 1)

    result, notifier = _deliver(pg, rec_id, delivery_id)
    assert result["item"]["reason"] == "Already claimed (PROCESSING)" and notifier.calls == []

    with pg.scope() as s:
        snap = PublicationOutboxService.queue_snapshot(s, processing_older_than_seconds=3600)
    assert snap["counts_by_status"] == {"PROCESSING": 1}
    assert snap["processing_oldest_updated_at"] is not None
    assert snap["processing_older_than_count"] == 0  # just touched: updated_at is reliable
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    with pg.engine.begin() as c:
        c.execute(text("UPDATE publication_deliveries SET updated_at=:t WHERE id=:i"), {"t": old, "i": delivery_id})
    with pg.scope() as s:
        snap = PublicationOutboxService.queue_snapshot(s, processing_older_than_seconds=3600)
    assert snap["processing_older_than_count"] == 1


@pytest.mark.parametrize('market', ['Spot', 'Futures'])
def test_pg_live_notice_claim_survives_worker_restart_without_resending(pg, market):
    rec_id, create_id = _seed(pg, status='SENT')
    notifier = Notifier()
    entered, release = threading.Event(), threading.Event()

    class WorkerInterrupted(BaseException):
        pass

    def lose_ack(channel_id, message_id, text, *, require_reply=False):
        notifier.calls.append((channel_id, message_id, require_reply))
        entered.set()
        if len(notifier.calls) == 1:
            assert release.wait(10)
            raise WorkerInterrupted()
        return True

    notifier.post_notification_reply = lose_ack
    worker = PublicationOutboxService(StubRepo(), notifier)
    with pg.scope() as s:
        s.get(Recommendation, rec_id).market = market
        s.add(PublishedMessage(recommendation_id=rec_id, telegram_channel_id=CHANNEL, telegram_message_id=20))
        s.get(PublicationDelivery, create_id).telegram_message_id = 20
        did = worker.enqueue_operation(s, rec_id, [CHANNEL], 'CLOSE', 'one-tick', {'text': 'stop'})[0].id

    entity = SimpleNamespace(id=rec_id)
    results = {}
    first = _in_thread('sending', lambda: worker._deliver_one(did, entity), results)
    try:
        assert entered.wait(10)
        assert _row(pg, did).status == 'PROCESSING' and _row(pg, did).attempts == 1
        parallel = asyncio.run(PublicationOutboxService(StubRepo(), notifier)._deliver_one(did, entity))
        assert parallel['bucket'] == 'skipped'
    finally:
        release.set()
        first.join(10)
    assert isinstance(results.get('sending'), WorkerInterrupted)
    with pg.scope() as s:
        s.get(PublicationDelivery, did).updated_at = datetime.now(timezone.utc) - timedelta(minutes=20)

    restarted = PublicationOutboxService(StubRepo(), notifier)
    asyncio.run(restarted.process_due_once())
    asyncio.run(restarted._deliver_one(did, entity, allow_failed_retry=True))
    with pg.scope() as s:
        notice = s.get(PublicationDelivery, did)
        assert (notice.status, notice.last_error, notice.attempts, notice.sent_at) == (
            'FAILED', 'LIVE_LIFECYCLE_REPLY_UNCONFIRMED', 1, None)
    assert notifier.calls == [(CHANNEL, 20, True)]


@pytest.mark.asyncio
async def test_pg_idle_commit_wakes_ordered_lifecycle_worker_and_restart_does_not_resend(pg, monkeypatch):
    rec_id, create_id = _seed(pg, status='SENT')
    calls = []
    delivered = asyncio.Event()
    first_scan_complete = asyncio.Event()
    notifier = Notifier()

    async def reply(channel, anchor, label, *, require_reply):
        assert (channel, anchor, require_reply) == (CHANNEL, 20, True)
        calls.append(label)
        delivered.set()
        return 40 + len(calls)

    notifier.post_notification_reply = reply
    service = PublicationOutboxService(StubRepo(), notifier)
    with pg.scope() as s:
        s.add(PublishedMessage(recommendation_id=rec_id, telegram_channel_id=CHANNEL, telegram_message_id=20))
        s.get(PublicationDelivery, create_id).telegram_message_id = 20
    process = service.process_due_once

    async def observed_scan(**kwargs):
        results = await process(**kwargs)
        first_scan_complete.set()
        return results

    monkeypatch.setattr(service, 'process_due_once', observed_scan)
    await service.start(interval_seconds=60)
    try:
        await asyncio.wait_for(first_scan_complete.wait(), 2)

        def enqueue():
            with pg.scope() as s:
                def insert(label, operation):
                    return service.enqueue_operation(s, rec_id, [CHANNEL], operation, label, {'text': label})[0].id
                return [insert('TP', 'REPLY'), insert('PARTIAL', 'REPLY'), insert('CLOSE', 'CLOSE')]

        ids = await asyncio.to_thread(enqueue)
        await asyncio.wait_for(delivered.wait(), 2)
    finally:
        await asyncio.wait_for(service.stop(), 2)

    # Outputs-C: unpublished live events supersede to the newest one, so
    # the committed TP/PARTIAL/CLOSE sequence publishes CLOSE alone.
    assert [c.split(' · ')[0] for c in calls] == ['CLOSE']
    with pg.scope() as s:
        from capitalguard.infrastructure.db.models import RecommendationChannelRef
        stored = (s.query(RecommendationChannelRef.channel_sequence)
                  .filter_by(recommendation_id=rec_id).scalar())
    assert stored is not None
    assert all(c.endswith(f' · #{stored}') for c in calls)  # suffix = stored channel number
    restarted = PublicationOutboxService(StubRepo(), notifier)
    assert await restarted.process_due_once(isolate_reads=True) == 0
    assert [c.split(' · ')[0] for c in calls] == ['CLOSE']
    with pg.scope() as s:
        for delivery_id in ids[:2]:
            row = s.get(PublicationDelivery, delivery_id)
            assert (row.status, row.last_error, row.attempts) == (
                'FAILED', 'SUPERSEDED_BY_NEWER_EVENT', 0)
        row = s.get(PublicationDelivery, ids[2])
        assert (row.status, row.attempts, row.payload_json['telegram_reply_message_id']) == ('SENT', 1, 41)
        assert row.sent_at is not None
