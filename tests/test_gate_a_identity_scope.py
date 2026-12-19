"""Gate A Core scope proof: synthetic rows, real HTTP routes and lifecycle writer."""
from contextlib import nullcontext
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import UserTradeEvent, UserTradeStatus
from capitalguard.infrastructure.db.models.web_command_audit import WebCommandAudit
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.interfaces.api.routers import webapp
from tests.test_publication_outbox_pg_concurrency import pg_engine, pg_url  # noqa: F401
from tests.test_web_user_trade_command import _trade


def _prove_scoped_read_and_cancel(db, monkeypatch):
    owner_id, analyst_id = 750001, 750002
    owner_trade = _trade(db, owner_id, "TR-GATE-A-OWNER", UserTradeStatus.PENDING_ACTIVATION)
    analyst_trade = _trade(db, analyst_id, "TR-GATE-A-ANALYST", UserTradeStatus.PENDING_ACTIVATION)
    analyst = UserRepository(db).find_by_telegram_id(analyst_id)
    analyst.user_type = UserType.ANALYST
    db.commit()
    owner_scope = f"/api/webapp/read-models/trader/{owner_id}/recommendations"
    analyst_scope = f"/api/webapp/read-models/trader/{analyst_id}/recommendations"
    owner_ref, analyst_ref = owner_trade.public_ref, analyst_trade.public_ref
    owner_pk, analyst_pk, analyst_db_id = owner_trade.id, analyst_trade.id, analyst.id

    lifecycle = LifecycleService(RecommendationRepository(), notifier=None)
    # Keep the actual lifecycle write and transaction; isolate its external notification.
    notice = AsyncMock()
    monkeypatch.setattr(lifecycle, "_notify_trade_event", notice)
    monkeypatch.setattr(webapp.settings, "API_KEY", "synthetic-gate-a-core-key")
    monkeypatch.setattr(webapp.settings, "TELEGRAM_ADMIN_CHAT_ID", str(owner_id))
    monkeypatch.setattr(webapp, "session_scope", lambda: nullcontext(db))
    app = FastAPI()
    app.state.services = {"lifecycle_service": lifecycle}
    app.include_router(webapp.router)
    headers = {"Authorization": "Bearer synthetic-gate-a-core-key"}

    def audit_rows():
        return db.query(WebCommandAudit).filter(WebCommandAudit.target_id.in_([owner_pk, analyst_pk])).all()

    def events():
        return db.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id.in_([owner_pk, analyst_pk])).all()

    with TestClient(app) as client:
        own_read = client.get(f"{analyst_scope}/{analyst_ref}", headers=headers)
        owner_read = client.get(f"{owner_scope}/{owner_ref}", headers=headers)
        assert own_read.status_code == owner_read.status_code == 200
        assert own_read.json()["item"]["public_ref"] == analyst_ref
        assert owner_read.json()["item"]["public_ref"] == owner_ref
        cannot_read = client.get(f"{analyst_scope}/{owner_ref}", headers=headers)
        assert cannot_read.status_code == 404
        assert owner_ref not in cannot_read.text
        assert cannot_read.json() == {"detail": "Recommendation was not found"}

        command = {"actor_telegram_id": analyst_id, "idempotency_key": "gate-a-denied-command"}
        cannot_write = client.post(f"{analyst_scope}/{owner_ref}/commands/cancel", json=command, headers=headers)
        assert cannot_write.status_code == 409
        assert owner_ref not in cannot_write.text
        assert cannot_write.json() == {"detail": "UserTrade was not found"}
        assert events() == audit_rows() == []
        assert owner_trade.status == analyst_trade.status == UserTradeStatus.PENDING_ACTIVATION
        notice.assert_not_awaited()

        own = client.post(f"{analyst_scope}/{analyst_ref}/commands/cancel", json={
            **command, "idempotency_key": "gate-a-allowed-command",
        }, headers=headers)
        assert own.status_code == 200
        assert own.json() == {"ok": True, "entity_type": "USER_TRADE", "public_ref": analyst_ref,
                              "status": "CANCELLED", "close_price": None, "pnl_percentage": None, "replayed": False}

    db.expire_all()
    assert owner_trade.status == UserTradeStatus.PENDING_ACTIVATION
    assert analyst_trade.status == UserTradeStatus.CANCELLED
    assert [(event.user_trade_id, event.event_type) for event in events()] == [(analyst_pk, "PENDING_CANCELLED")]
    assert [(row.actor_user_id, row.target_id) for row in audit_rows()] == [(analyst_db_id, analyst_pk)]
    notice.assert_awaited_once()


def test_gate_a_core_scope_http(db_session, monkeypatch):
    # Personal read behavior under the repository's existing test-only conftest.
    _prove_scoped_read_and_cancel(db_session, monkeypatch)


def test_gate_a_core_scope_http_postgres(pg_engine, monkeypatch):
    # Uses the repo's guarded PostgreSQL fixture, or its throw-away pgserver.
    # Roll back all seeded rows, even when the production command calls commit.
    with pg_engine.connect() as connection:
        txn = connection.begin()
        try:
            with Session(bind=connection, join_transaction_mode="create_savepoint") as db:
                _prove_scoped_read_and_cancel(db, monkeypatch)
        finally:
            txn.rollback()
