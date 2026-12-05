"""Single-writer proof for the deferred-read claim (_claim) against a REAL PostgreSQL server.

Two threads race to claim the same AWAITING_AI_READ receipt; both enter the claim transaction together
(threading.Barrier, not sleeps). FOR UPDATE ... SKIP LOCKED plus the state re-check inside the same transaction
must let exactly one writer claim the receipt. Without the lock clause both selects read the same row and both
return a job — this test fails loudly in that case.

Server selection mirrors tests/test_publication_outbox_pg_concurrency.py:
  * CG_TEST_PG_URL=postgresql+psycopg://127.0.0.1/cg_test_xxx plus
    CG_TEST_PG_CLUSTER_ID=<select system_identifier from pg_control_system()>
    (loopback host + cg_test db name + exact cluster id are all required: the fixture TRUNCATEs tables), or
  * the optional `pgserver` package.
Otherwise the test skips (never silently passes). CI wires both variables in the fresh-postgres-migration job.
"""
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models import HistoricalForwardReceipt, HistoricalImportBatch, User
from capitalguard.interfaces.telegram import historical_receipt_retry as rr

_LOOPBACK = {"127.0.0.1", "::1", "localhost", "", None}


def _guard_external_url(url):
    from sqlalchemy.engine import make_url

    parsed = make_url(url)
    host = parsed.host or (parsed.query.get("host") or "")
    if not (host in _LOOPBACK or str(host).startswith("/")):
        pytest.skip("CG_TEST_PG_URL host must be loopback or a unix socket")
    if not (parsed.database or "").startswith("cg_test"):
        pytest.skip("CG_TEST_PG_URL database name must start with 'cg_test'")
    expected = os.environ.get("CG_TEST_PG_CLUSTER_ID")
    if not expected:
        pytest.skip("set CG_TEST_PG_CLUSTER_ID to the cluster system_identifier")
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
    yield server.get_uri().replace("postgresql://", "postgresql+psycopg://", 1)
    server.cleanup()


@pytest.fixture(scope="module")
def pg_engine(pg_url):
    engine = create_engine(pg_url, pool_pre_ping=True)
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


def test_two_writers_exactly_one_claims(pg_engine, monkeypatch):
    with pg_engine.begin() as conn:
        conn.execute(text("TRUNCATE historical_import_batches CASCADE"))
    factory = sessionmaker(bind=pg_engine, expire_on_commit=False)

    barrier = threading.Barrier(2, timeout=30)

    @contextmanager
    def scope():
        session = factory()
        try:
            barrier.wait()  # both writers reach the locking SELECT together
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr(rr, "session_scope", scope)

    with factory() as s:
        s.add(User(id=99, telegram_user_id=99000099, user_type="TRADER", is_active=True))
        batch = HistoricalImportBatch(
            batch_ref="HIMP-PG-CLAIM-1", source_kind="TELEGRAM_FORWARD", status="EVIDENCE_INGESTED",
            manifest_hash="m" * 64, total_records=1, accepted_records=1, rejected_records=0,
            metadata_json={"owner_review": {"approved": True, "reviewer_user_id": 99, "receipt_ids": [901],
                                            "manifest_hash": "m" * 64}})
        s.add(batch)
        s.flush()
        receipt = HistoricalForwardReceipt(
            id=901, batch_id=batch.id, forwarding_user_id=99, receiver_chat_id=500, receiver_message_id=901,
            source_chat_id=-100123, source_message_id=901, source_message_revision=0, source_origin_type="CHANNEL",
            source_message_timestamp=datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc),
            raw_text="#BTCUSDT LONG Entry 69000", content_hash="c" * 64, validation_status="AWAITING_AI_READ",
            metadata_json={"ai_deferred": {}, "ai_routing": {"mode": "SHADOW", "failure_class": "AI_PROVIDER_UNAVAILABLE"}},
            created_at=datetime.now(timezone.utc) - timedelta(seconds=3600))
        s.add(receipt)
        s.commit()

    results = []
    errors = []

    def race():
        try:
            results.append(rr._claim(901))
        except Exception as exc:  # noqa: BLE001 - record and assert below
            errors.append(exc)

    t1 = threading.Thread(target=race)
    t2 = threading.Thread(target=race)
    t1.start()
    t2.start()
    t1.join(60)
    t2.join(60)

    assert not errors
    jobs = [j for j in results if j is not None]
    assert len(jobs) == 1, f"exactly one writer may claim; got {len(jobs)} jobs: {jobs}"
    assert jobs[0]["n"] == 1
    with factory() as s:
        final = s.get(HistoricalForwardReceipt, 901)
        assert (final.metadata_json.get("ai_retry") or {}).get("n") == 1
