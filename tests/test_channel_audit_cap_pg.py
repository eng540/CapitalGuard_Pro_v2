"""Disposable PostgreSQL proof for the process-independent audit reservation lock."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services import channel_audit_service as audit
from capitalguard.application.services.channel_audit_scope import PublicChannelSource
from capitalguard.infrastructure.db.models import HistoricalImportBatch, User
from tests.test_publication_outbox_pg_concurrency import pg_engine, pg_url  # noqa: F401


@pytest.fixture(autouse=True)
def clear_audit_batches(pg_engine):
    # pg_engine accepts only disposable PostgreSQL (see its cluster-id guard).
    with pg_engine.begin() as connection:
        connection.execute(text("TRUNCATE historical_import_batches, users CASCADE"))


def test_pg_overlapping_starts_respect_two_slots_even_with_old_active_reservations(pg_engine, monkeypatch):
    sessions = sessionmaker(pg_engine)
    clock = [datetime.now(timezone.utc)]
    monkeypatch.setattr(audit, "_now", lambda: clock[0])
    source = PublicChannelSource.from_input("https://t.me/pg_test_source")
    with sessions.begin() as s:
        users = [User(telegram_user_id=823_900 + i) for i in range(3)]
        s.add_all(users)
        s.flush()
        first, second, third = (u.id for u in users)
        job = audit.reserve_public_audit(s, actor_id=first, source=source)
        first_id = job.id
        audit._set_meta(job, phase="PROCESSING")
    clock[0] += timedelta(minutes=21)
    together = Barrier(2)

    def contend(actor):
        with sessions.begin() as s:
            together.wait(5)
            try:
                new = audit.reserve_public_audit(s, actor_id=actor, source=source)
            except audit.ChannelAuditBusy:
                return False
            audit._set_meta(new, phase="READING")
            return True

    with ThreadPoolExecutor(max_workers=2) as threads:
        outcomes = list(threads.map(contend, (second, third)))
    assert sorted(outcomes) == [False, True]
    clock[0] += timedelta(minutes=21)
    with sessions.begin() as s:
        active = list(s.scalars(select(HistoricalImportBatch).where(HistoricalImportBatch.source_kind == audit.PUBLIC_PREVIEW_SOURCE)))
        assert len(active) == 2 and {audit._meta(row)["phase"] for row in active} == {"PROCESSING", "READING"}
        rejected_actor = third if outcomes[0] else second
        with pytest.raises(audit.ChannelAuditBusy):
            audit.reserve_public_audit(s, actor_id=rejected_actor, source=source)
        audit._set_meta(s.get(HistoricalImportBatch, first_id), phase="FINISHED")
    with sessions.begin() as s:
        assert audit.reserve_public_audit(s, actor_id=rejected_actor, source=source).id > first_id


def test_pg_queued_is_in_first_insert_and_committed_before_visibility(pg_engine):
    sessions = sessionmaker(pg_engine)
    source = PublicChannelSource.from_input("https://t.me/pg_atomic_source")
    with sessions.begin() as s:
        actor = User(telegram_user_id=823_910)
        s.add(actor)
        s.flush()
        actor_id = actor.id

    inserts = []

    def before_insert(_mapper, _connection, target):
        inserts.append(audit._meta(target).get("phase"))

    event.listen(HistoricalImportBatch, "before_insert", before_insert)
    try:
        with sessions.begin() as writer:
            job_id = audit.reserve_public_audit(writer, actor_id=actor_id, source=source).id
            with sessions.begin() as observer:
                assert observer.get(HistoricalImportBatch, job_id) is None
    finally:
        event.remove(HistoricalImportBatch, "before_insert", before_insert)
    assert inserts == ["QUEUED"]
    with sessions.begin() as observer:
        saved = audit.public_audit_status(observer, actor_id=actor_id, audit_id=job_id)
        assert saved["phase"] == "QUEUED"


@pytest.mark.parametrize("phase", [None, "UNRECOGNIZED_PHASE"], ids=["missing", "unknown"])
def test_pg_reservation_without_proven_terminal_phase_holds_a_slot(pg_engine, phase):
    sessions = sessionmaker(pg_engine)
    source = PublicChannelSource.from_input("https://t.me/pg_legacy_source")
    with sessions.begin() as s:
        actors = [User(telegram_user_id=823_920 + i) for i in range(3)]
        s.add_all(actors)
        s.flush()
        first, second, third = (actor.id for actor in actors)
        old = audit.reserve_public_audit(s, actor_id=first, source=source)
        old.metadata_json = {"channel_audit": {"phase": phase}} if phase is not None else {}
        old.created_at -= timedelta(days=1)
        old_id = old.id
        audit.reserve_public_audit(s, actor_id=second, source=source)
    with sessions.begin() as s:
        with pytest.raises(audit.ChannelAuditBusy):
            audit.reserve_public_audit(s, actor_id=third, source=source)
        audit._set_meta(s.get(HistoricalImportBatch, old_id), phase="INTERRUPTED")
    with sessions.begin() as s:
        assert audit.reserve_public_audit(s, actor_id=third, source=source).id > old_id


def test_pg_age_signal_does_not_change_phase_or_admit_third_job(pg_engine, monkeypatch):
    sessions = sessionmaker(pg_engine)
    source = PublicChannelSource.from_input("https://t.me/pg_age_source")
    with sessions.begin() as s:
        actors = [User(telegram_user_id=823_940 + i) for i in range(3)]
        s.add_all(actors)
        s.flush()
        first, second, third = (actor.id for actor in actors)
        running = audit.reserve_public_audit(s, actor_id=first, source=source)
        audit._set_meta(running, phase="PROCESSING")
        running_id, created = running.id, running.created_at
        audit.reserve_public_audit(s, actor_id=second, source=source)
    clock = [created + timedelta(minutes=19, seconds=59)]
    monkeypatch.setattr(audit, "_now", lambda: clock[0])
    with sessions.begin() as s:
        current = audit.public_audit_status(s, actor_id=first, audit_id=running_id)
        assert current["age_seconds"] == 1199 and not current["age_warning"]
        with pytest.raises(audit.ChannelAuditNotFound):
            audit.public_audit_status(s, actor_id=second, audit_id=running_id)
    clock[0] += timedelta(seconds=1)
    with sessions.begin() as s:
        current = audit.public_audit_status(s, actor_id=first, audit_id=running_id)
        assert current["age_seconds"] == 1200 and current["age_warning"]
        assert current["phase"] == "PROCESSING" and current["failure"] is None
        with pytest.raises(audit.ChannelAuditBusy):
            audit.reserve_public_audit(s, actor_id=third, source=source)
        audit._set_meta(s.get(HistoricalImportBatch, running_id), phase="FINISHED")
    with sessions.begin() as s:
        current = audit.public_audit_status(s, actor_id=first, audit_id=running_id)
        assert current["age_seconds"] == 1200 and not current["age_warning"]
        assert audit.reserve_public_audit(s, actor_id=third, source=source).id > running_id


def test_pg_operator_inventory_classifies_and_leaves_rows_untouched(pg_engine, monkeypatch, capsys):
    import json
    from capitalguard.application.services.historical_signal_service import HistoricalSignalService
    from capitalguard.interfaces import channel_audit_inventory as cli

    sessions = sessionmaker(pg_engine)
    source = PublicChannelSource.from_input("https://t.me/pg_inventory_source")
    cases = [("QUEUED", "ACTIVE"), ("READING", "ACTIVE"), ("PROCESSING", "ACTIVE"),
             (None, "MISSING"), ("", "UNKNOWN"), ("UNRECOGNIZED_PHASE", "UNKNOWN")]
    entries = []
    clock = datetime.now(timezone.utc).replace(microsecond=0)
    with sessions.begin() as s:
        actor = User(telegram_user_id=823_955)
        s.add(actor)
        s.flush()
        for age, (phase, category) in enumerate(cases, start=1201):
            batch = HistoricalSignalService().create_import_batch(s, source_kind=audit.PUBLIC_PREVIEW_SOURCE,
                manifest=[], requested_by_user_id=actor.id, metadata={"channel_audit": {"phase": phase, "link": source.canonical_url}})
            batch.created_at = clock - timedelta(seconds=age)
            entries.append({"batch_id": batch.id, "phase": phase, "category": category,
                            "created_at": batch.created_at.isoformat(), "age_seconds": age})
        for phase in ("FINISHED", "SOURCE_INCOMPLETE", "INTERRUPTED"):
            HistoricalSignalService().create_import_batch(s, source_kind=audit.PUBLIC_PREVIEW_SOURCE,
                manifest=[], metadata={"channel_audit": {"phase": phase}})
        HistoricalSignalService().create_import_batch(s, source_kind="AUTHORIZED_USER_HISTORY",
            manifest=[], metadata={"channel_audit": {"phase": "PROCESSING"}})
        batch_rows = list(s.scalars(select(HistoricalImportBatch).order_by(HistoricalImportBatch.id)))
        before = [(row.id, row.metadata_json) for row in batch_rows]
    monkeypatch.setattr(audit, "_now", lambda: clock)
    monkeypatch.setattr(cli, "independent_read_session", sessions)
    real = cli.list_unreleased_public_audits

    def verify_read_only(session):
        assert session.scalar(text("SHOW transaction_read_only")) == "on"
        return real(session)

    monkeypatch.setattr(cli, "list_unreleased_public_audits", verify_read_only)
    cli.main()
    output = capsys.readouterr().out
    assert json.loads(output) == {"count": len(entries), "reservations": list(reversed(entries))}
    assert source.canonical_url not in output
    with sessions.begin() as s:
        assert [(row.id, row.metadata_json) for row in s.scalars(
            select(HistoricalImportBatch).order_by(HistoricalImportBatch.id)
        )] == before
