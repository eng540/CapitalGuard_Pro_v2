"""Exercise the operator command against isolated PostgreSQL; no production runtime touched."""
from contextlib import contextmanager
from datetime import timedelta
import json
import subprocess
import sys

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services import channel_audit_service as audit
from capitalguard.application.services import owner_controls
from capitalguard.application.services.channel_audit_scope import PUBLIC_PREVIEW_BATCH_STATUS, PublicChannelSource
from capitalguard.infrastructure.db.models import HistoricalForwardReceipt, HistoricalImportBatch, User
from capitalguard.interfaces import channel_audit_reconcile as cli
from tests.test_publication_outbox_pg_concurrency import pg_engine, pg_url  # noqa: F401


@pytest.fixture
def local_cli(pg_engine, monkeypatch):
    with pg_engine.begin() as conn:
        conn.execute(text("TRUNCATE historical_import_batches, users, owner_surface_controls CASCADE"))
    sessions = sessionmaker(pg_engine)

    @contextmanager
    def read():
        with sessions() as session:
            yield session

    monkeypatch.setenv("CHANNEL_AUDIT_ENABLED", "0")
    monkeypatch.setattr(cli, "independent_read_session", read)
    monkeypatch.setattr(cli, "independent_write_session", sessions.begin)
    return sessions


def _provision(s, phase="PROCESSING"):
    source = PublicChannelSource.from_input("https://t.me/reconcile_fixture")
    users = [User(telegram_user_id=814_000 + i) for i in range(3)]
    s.add_all(users)
    s.flush()
    actor_ids = [user.id for user in users]
    old = audit.reserve_public_audit(s, actor_id=actor_ids[0], source=source)
    audit._set_meta(old, phase=phase)
    old.created_at -= timedelta(days=3)
    second = audit.reserve_public_audit(s, actor_id=actor_ids[1], source=source)
    return source, actor_ids, old.id, second.id


def _apply_args(batch_id, token):
    return [str(batch_id), "--apply-token", token, "--workers-verified-stopped", "--stop-evidence", "DRILL-42"]


def test_drill_requires_operator_proof_and_retains_data_and_other_slot(local_cli, capsys, monkeypatch):
    s_factory = local_cli
    with s_factory.begin() as s:
        source, actor_ids, batch_id, other_id = _provision(s)
        receipt = HistoricalForwardReceipt(batch_id=batch_id, forwarding_user_id=actor_ids[0],
            receiver_chat_id=701, receiver_message_id=99001, source_origin_type="PUBLIC_PREVIEW", raw_text="fixture body",
            content_hash="a" * 64, metadata_json={"channel_audit_item": {"state": "NON_AUDITABLE", "reason": "TEST"}})
        s.add(receipt)
        s.flush()
        receipt_id = receipt.id
    # Actual child-process exit in the drill. The idle child holds no DB connection,
    # so SQL silence and age cannot be used as its stop evidence.
    worker = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        assert worker.poll() is None
        inspect = cli.inspect_public_audit_reconciliation

        def check_read_only(session, **kwargs):
            assert session.scalar(text("SHOW transaction_read_only")) == "on"
            return inspect(session, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(cli, "inspect_public_audit_reconciliation", check_read_only)
            cli.main([str(batch_id)])
        plan = json.loads(capsys.readouterr().out)
        assert plan["mode"] == "PLAN_ONLY" and not plan["worker_stop_verified"] and plan["retains_slot"]
        with pytest.raises(SystemExit):
            cli.main([str(batch_id), "--apply-token", plan["apply_token"], "--stop-evidence", "DRILL-42"])
        with s_factory.begin() as s:
            with pytest.raises(audit.ChannelAuditBusy):
                audit.reserve_public_audit(s, actor_id=actor_ids[2], source=source)
    finally:
        worker.communicate(timeout=5)
    assert worker.returncode == 0
    # Neither the legacy env flag (fixture sets it "0") nor a trader-only
    # restriction is a global stop: analyst/owner could still start audits.
    with pytest.raises(SystemExit, match="AUDIT_MUST_BE_GLOBALLY_PAUSED_BY_OWNER"):
        cli.main(_apply_args(batch_id, plan["apply_token"]))
    with s_factory.begin() as s:
        owner_controls.set_control(s, "channel_audit", owner_controls.RESTRICTED,
                                   "تقييد المتداول فقط", 814_000)
    with monkeypatch.context() as patch:
        patch.setenv("CHANNEL_AUDIT_ENABLED", "0")
        with pytest.raises(SystemExit, match="AUDIT_MUST_BE_GLOBALLY_PAUSED_BY_OWNER"):
            cli.main(_apply_args(batch_id, plan["apply_token"]))
    # Only the owner's persisted global pause authorizes reconciliation,
    # whatever the legacy flag says.
    with s_factory.begin() as s:
        owner_controls.set_control(s, "channel_audit", owner_controls.PAUSED,
                                   "إيقاف عام للمصالحة", 814_000)
    with monkeypatch.context() as patch:
        patch.setenv("CHANNEL_AUDIT_ENABLED", "1")
        cli.main(_apply_args(batch_id, plan["apply_token"]))
    applied = json.loads(capsys.readouterr().out)
    assert applied == {"mode": "APPLIED", "batch_id": batch_id, "previous_phase": "PROCESSING",
                       "phase": "INTERRUPTED", "retains_slot": False}
    with pytest.raises(SystemExit, match="RESERVATION_ALREADY_TERMINAL"):
        cli.main(_apply_args(batch_id, plan["apply_token"]))
    with s_factory.begin() as s:
        batch = s.get(HistoricalImportBatch, batch_id)
        metadata = audit._meta(batch)
        assert metadata["operator_reconciliation"]["stop_evidence"] == "DRILL-42"
        assert metadata["operator_reconciliation"]["previous_phase"] == "PROCESSING"
        assert metadata["link"] == source.canonical_url and batch.status == PUBLIC_PREVIEW_BATCH_STATUS
        receipt = s.get(HistoricalForwardReceipt, receipt_id)
        assert receipt.raw_text == "fixture body" and receipt.metadata_json["channel_audit_item"]["reason"] == "TEST"
        assert [row["batch_id"] for row in audit.list_unreleased_public_audits(s)] == [other_id]
        assert audit.reserve_public_audit(s, actor_id=actor_ids[2], source=source).id > other_id


@pytest.mark.parametrize("phase", [None, "LEGACY_UNKNOWN"], ids=["missing", "unknown"])
def test_exact_version_lock_and_terminal_guards_on_legacy_rows(local_cli, capsys, phase):
    with local_cli.begin() as s:
        _, _, batch_id, _ = _provision(s, phase=phase)
        owner_controls.set_control(s, "channel_audit", owner_controls.PAUSED,
                                   "إيقاف عام للمصالحة", 814_000)
    cli.main([str(batch_id)])
    plan = json.loads(capsys.readouterr().out)
    with local_cli.begin() as s:
        audit._lock_public_audit_capacity(s)
        with pytest.raises(SystemExit, match="CHANNEL_AUDIT_BUSY"):
            cli.main(_apply_args(batch_id, plan["apply_token"]))
    with local_cli.begin() as s:
        s.scalar(select(HistoricalImportBatch).where(HistoricalImportBatch.id == batch_id).with_for_update())
        with pytest.raises(SystemExit, match="LOCK_BUSY"):
            cli.main(_apply_args(batch_id, plan["apply_token"]))
    with local_cli.begin() as s:
        batch = s.get(HistoricalImportBatch, batch_id)
        audit._set_meta(batch, observed=4)
    with pytest.raises(SystemExit, match="RESERVATION_CHANGED_REVIEW_AGAIN"):
        cli.main(_apply_args(batch_id, plan["apply_token"]))
    cli.main([str(batch_id)])
    fresh = json.loads(capsys.readouterr().out)
    cli.main(_apply_args(batch_id, fresh["apply_token"]))
    with local_cli.begin() as s:
        current = audit._meta(s.get(HistoricalImportBatch, batch_id))
        assert current["phase"] == "INTERRUPTED" and current["observed"] == 4
        assert current["operator_reconciliation"]["previous_phase"] == phase
