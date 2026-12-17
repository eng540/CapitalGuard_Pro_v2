"""Real Core intake accepts both W5 browser wire shapes without trusting the metadata."""
from contextlib import nullcontext

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy import select

from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import HistoricalForwardReceipt
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.api.routers import webapp


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed", [False, True])
async def test_real_historical_intake_route_preserves_multi_file_origins(mixed, monkeypatch, db_session):
    actor = UserRepository(db_session).find_or_create(telegram_id=940351, user_type=UserType.ANALYST, is_active=True)
    monkeypatch.setattr(webapp.settings, "API_KEY", "synthetic-transport-key")
    monkeypatch.setattr(webapp, "session_scope", lambda: nullcontext(db_session))
    monkeypatch.setattr(webapp, "independent_read_session", lambda: nullcontext(db_session))
    app = FastAPI()
    app.include_router(webapp.router)
    link = "https://t.me/fixture/7"
    item_a = {"item_key": "file1:1", "raw_text": "BTCUSDT LONG Entry 100 SL 95 TP1 110", "source_origin_type": "TELEGRAM_EXPORT",
              "source_chat_id": -101, "source_message_id": 1, "source_uri": link}
    item_b = ({"item_key": "file2:item-1", "raw_text": "Uploaded fixture note", "source_origin_type": "WEB_UPLOAD", "source_uri": link}
              if mixed else {"item_key": "file2:2", "raw_text": "ETHUSDT LONG Entry 100 SL 95 TP1 110", "source_origin_type": "TELEGRAM_EXPORT",
                             "source_chat_id": -102, "source_message_id": 2, "source_uri": link})
    source = "MANUAL_ADMIN_IMPORT" if mixed else "TELEGRAM_EXPORT"
    mode = "UPLOAD" if mixed else "TELEGRAM_EXPORT"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid",
                                 headers={"Authorization": "Bearer synthetic-transport-key"}) as client:
        response = await client.post("/api/webapp/historical/intake", json={"actor_telegram_id": actor.telegram_user_id,
                                     "idempotency_key": "synthetic-w5-upload-0001", "source_kind": source, "input_mode": mode,
                                     "items": [item_a, item_b]})
        rival = UserRepository(db_session).find_or_create(telegram_id=940352, user_type=UserType.ANALYST, is_active=True)
        endpoint = "/api/webapp/historical/intake/outcome"
        found = await client.post(endpoint, json={"actor_telegram_id": actor.telegram_user_id, "operation_key": "synthetic-w5-upload-0001"})
        foreign = await client.post(endpoint, json={"actor_telegram_id": rival.telegram_user_id, "operation_key": "synthetic-w5-upload-0001"})
    assert response.status_code == 200, response.text
    batch = response.json()["batch"]
    assert found.json() == {"ok": True, "state": "SAVED", "batch_id": batch["id"], "batch_ref": batch["ref"]}
    assert found.headers["Cache-Control"] == "no-store"
    assert foreign.json() == {"ok": True, "state": "NOT_VISIBLE"}
    assert batch["source_kind"] == source and batch["metadata"]["input_mode"] == mode and batch["total_records"] == 2
    rows = db_session.execute(select(HistoricalForwardReceipt).where(HistoricalForwardReceipt.batch_id == batch["id"])
                              .order_by(HistoricalForwardReceipt.id)).scalars().all()
    assert [(r.source_origin_type, r.source_chat_id, r.source_message_id, r.metadata_json["source_uri"],
             r.metadata_json["source_verification"]) for r in rows] == [
        ("TELEGRAM_EXPORT", -101, 1, link, "UNVERIFIED"),
        (("WEB_UPLOAD", None, None, link, "UNVERIFIED") if mixed else ("TELEGRAM_EXPORT", -102, 2, link, "UNVERIFIED")),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("source", "mode", "origin"), [
    ("TELEGRAM_EXPORT", "TELEGRAM_EXPORT", "TELEGRAM_EXPORT"),
    ("MANUAL_ADMIN_IMPORT", "UPLOAD", "WEB_UPLOAD"),
    ("MANUAL_ADMIN_IMPORT", "PASTE", "WEB_LINK"),
])
async def test_real_historical_intake_persists_single_form_provenance(source, mode, origin, monkeypatch, db_session):
    actor = UserRepository(db_session).find_or_create(telegram_id=940353, user_type=UserType.ANALYST, is_active=True)
    monkeypatch.setattr(webapp.settings, "API_KEY", "synthetic-transport-key")
    monkeypatch.setattr(webapp, "session_scope", lambda: nullcontext(db_session))
    app = FastAPI()
    app.include_router(webapp.router)
    link = "https://t.me/fixture/11"
    item = {"item_key": "item-1", "raw_text": "Example fixture", "source_origin_type": origin, "source_uri": link}
    if origin == "TELEGRAM_EXPORT":
        item.update(source_chat_id=-101, source_message_id=11)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid",
                                 headers={"Authorization": "Bearer synthetic-transport-key"}) as client:
        response = await client.post("/api/webapp/historical/intake", json={"actor_telegram_id": actor.telegram_user_id,
                                     "idempotency_key": "synthetic-w5-single-0001", "source_kind": source, "input_mode": mode,
                                     "items": [item]})
    assert response.status_code == 200, response.text
    batch = response.json()["batch"]
    assert (batch["source_kind"], batch["metadata"]["input_mode"]) == (source, mode)
    receipt = db_session.execute(select(HistoricalForwardReceipt).where(HistoricalForwardReceipt.batch_id == batch["id"])).scalar_one()
    assert (receipt.source_origin_type, receipt.metadata_json["source_uri"], receipt.metadata_json["source_verification"]) == (origin, link, "UNVERIFIED")
