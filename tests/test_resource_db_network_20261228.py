"""Resource batch 2026-12-28: metered-DB transfer discipline.

The outbox maintenance sweep runs every 15 seconds; fetching full
payload_json rows moved ~1.45GB/day over the Neon link and would
exhaust the 5GB monthly quota in ~3.4 days. These proofs pin the
light-column form: only judged payload keys are selected, settled
rows are filtered in SQL before the limit (no window starvation),
and the delivery decisions are unchanged.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy import event

from capitalguard.application.services import publication_outbox_service as pub
from capitalguard.application.services.publication_outbox_service import (
    PublicationOutboxService)
from capitalguard.infrastructure.db.backup_service import BACKUP_RETRY_SECONDS
from capitalguard.infrastructure.db.models import PublicationDelivery
from capitalguard.infrastructure.telegram_persistence import _SharedPersistence

CHANNEL = -100777
BIG_TEXT = "نص بطاقة عربي طويل " * 200


@contextmanager
def _scope(session):
    yield session


def _row(i, operation, status, payload, age_s=0):
    return PublicationDelivery(
        recommendation_id=None,
        telegram_channel_id=CHANNEL,
        operation=operation,
        status=status,
        idempotency_key=f"resource-test:{i}",
        telegram_message_id=1000 + i,
        payload_json=payload,
        created_at=datetime.now(timezone.utc) - timedelta(seconds=age_s),
    )


def test_maintenance_selects_only_judged_keys_and_finds_buried_rows(
        db_session, db_engine, monkeypatch):
    monkeypatch.setattr(pub, "session_scope", lambda: _scope(db_session))
    rows = []
    # One actionable sent live notice, buried under 60 newer settled
    # ones: the old latest-50 window never reached it.
    rows.append(_row(1, "REPLY", "SENT",
                     {"text": BIG_TEXT, "previous_live_message_id": 42}))
    for i in range(2, 62):
        rows.append(_row(i, "REPLY", "SENT",
                         {"text": BIG_TEXT, "previous_live_outcome": "deleted",
                          "previous_live_message_id": 42}))
    # One actionable replacement buried under 60 settled ones.
    rows.append(_row(100, "REPLACE", "SENT", {"text": BIG_TEXT}))
    for i in range(101, 161):
        rows.append(_row(i, "REPLACE", "SENT",
                         {"text": BIG_TEXT, "original_neutralization": "deleted"}))
    # 110 settled failed edits (replacement already enqueued) burying
    # one edit past its completion bound.
    for i in range(200, 310):
        rows.append(_row(i, "UPDATE", "FAILED",
                         {"text": BIG_TEXT,
                          "first_failed_at": "2026-01-01T00:00:00+00:00",
                          "replacement_enqueued": True}))
    due_edit = _row(400, "UPDATE", "RETRY",
                    {"text": BIG_TEXT,
                     "first_failed_at": (datetime.now(timezone.utc)
                                         - timedelta(seconds=900)).isoformat()})
    rows.append(due_edit)
    # A stuck publish and an ops-drill row that must never be touched.
    rows.append(_row(500, "CLOSE", "PENDING", {"text": BIG_TEXT}, age_s=600))
    rows.append(_row(501, "UPDATE", "FAILED",
                     {"text": BIG_TEXT, "ops_drill_row": True,
                      "first_failed_at": "2026-01-01T00:00:00+00:00"}))
    db_session.add_all(rows)
    db_session.commit()
    stuck_id = rows[-2].id
    actionable_sent_id = rows[0].id
    actionable_replace_id = rows[61].id

    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(db_engine, "before_cursor_execute", capture)
    try:
        outbox = PublicationOutboxService(MagicMock(), MagicMock())
        delete_ids, replace_ids = outbox._maintenance()
    finally:
        event.remove(db_engine, "before_cursor_execute", capture)

    # Decisions unchanged, buried rows found.
    assert actionable_sent_id in delete_ids
    assert stuck_id in delete_ids
    assert actionable_replace_id in replace_ids
    db_session.expire_all()
    due = db_session.query(PublicationDelivery).filter_by(id=due_edit.id).one()
    assert due.status == "FAILED"
    assert due.payload_json["replacement_enqueued"] is True
    assert db_session.query(PublicationDelivery).filter_by(
        operation="REPLACE", status="PENDING").count() == 1
    drill = db_session.query(PublicationDelivery).filter_by(
        idempotency_key="resource-test:501").one()
    assert "replacement_enqueued" not in drill.payload_json

    # No maintenance scan fetched payload_json whole: every scan
    # mention is a key extract (JSON_EXTRACT on SQLite, -> on
    # PostgreSQL). The only full-row fetches are by primary key for
    # the one due edit that actually needs mutation.
    selects = [s for s in statements
               if s.lstrip().upper().startswith("SELECT")
               and "publication_deliveries" in s]
    assert selects
    full_fetches = [s for s in selects if "payload_json AS" in s]
    assert len(full_fetches) <= 2
    for statement in full_fetches:
        assert ("publication_deliveries.id = ?" in statement
                or "publication_deliveries.idempotency_key = ?" in statement), statement
    for statement in selects:
        if "payload_json" in statement and statement not in full_fetches:
            assert "JSON_EXTRACT" in statement or "->" in statement, statement


class _CountingPersistence(_SharedPersistence):
    def __init__(self):
        super().__init__()
        self.store = {}
        self.writes = 0
        self.removes = 0

    def _read(self, namespace, key):
        return self.store.get((namespace, key))

    def _write(self, namespace, key, payload):
        self.writes += 1
        self.store[(namespace, key)] = payload

    def _remove(self, namespace, key):
        self.removes += 1
        self.store.pop((namespace, key), None)

    def _read_all(self, namespace):
        return {k: v for (ns, k), v in self.store.items() if ns == namespace}

    def _clear(self, namespace):
        self.store = {k: v for k, v in self.store.items() if k[0] != namespace}


@pytest.mark.asyncio
async def test_ptb_unchanged_state_is_not_rewritten():
    persistence = _CountingPersistence()
    await persistence.update_user_data(7, {"draft": {"step": 1}})
    await persistence.update_user_data(7, {"draft": {"step": 1}})
    await persistence.update_chat_data(9, {"seen": True})
    await persistence.update_chat_data(9, {"seen": True})
    await persistence.update_callback_data({"a": 1})
    await persistence.update_callback_data({"a": 1})
    assert persistence.writes == 3
    # A real change still writes, and clearing callback removes once.
    await persistence.update_user_data(7, {"draft": {"step": 2}})
    await persistence.update_callback_data(None)
    await persistence.update_callback_data(None)
    assert persistence.writes == 4
    assert persistence.removes == 1
    assert await persistence.get_user_data() == {7: {"draft": {"step": 2}}}


def test_backup_failure_retry_is_bounded():
    # A failed attempt re-dumps the whole DB over the metered link.
    assert BACKUP_RETRY_SECONDS >= 2 * 3600


def test_empty_first_failed_at_does_not_starve_due_edit(
        db_session, monkeypatch):
    """Hardening: no writer stores an empty first_failed_at, but if
    one ever did, the SQL prefilter must exclude it before the
    limit-100 window (matching the Python emptiness check) instead
    of letting >100 such rows hide a due edit behind them."""
    monkeypatch.setattr(pub, "session_scope", lambda: _scope(db_session))
    rows = [
        _row(i, "UPDATE", "FAILED",
             {"text": BIG_TEXT, "first_failed_at": ""})
        for i in range(1, 106)
    ]
    due_edit = _row(200, "UPDATE", "RETRY",
                    {"text": BIG_TEXT,
                     "first_failed_at": (datetime.now(timezone.utc)
                                         - timedelta(seconds=900)).isoformat()})
    rows.append(due_edit)
    db_session.add_all(rows)
    db_session.commit()

    outbox = PublicationOutboxService(MagicMock(), MagicMock())
    outbox._maintenance()

    db_session.expire_all()
    due = db_session.query(PublicationDelivery).filter_by(id=due_edit.id).one()
    assert due.status == "FAILED"
    assert due.payload_json["replacement_enqueued"] is True
    assert db_session.query(PublicationDelivery).filter_by(
        operation="REPLACE", status="PENDING").count() == 1
    # The empty rows themselves are untouched: no replacement, no flag.
    empties = db_session.query(PublicationDelivery).filter_by(
        operation="UPDATE", status="FAILED").all()
    assert all("replacement_enqueued" not in (row.payload_json or {})
               for row in empties if row.id != due_edit.id)
