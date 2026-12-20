"""The real Core HTTP boundaries share one read-only preview and one command identity."""
from contextlib import nullcontext

import httpx
import pytest
from fastapi import FastAPI

from capitalguard.infrastructure.db.models import PublicationDelivery, Recommendation
from capitalguard.interfaces.api.routers import webapp
from tests.test_webapp_analyst_preview_confirm import _analyst_and_channel, _creation_service


@pytest.mark.asyncio
async def test_fresh_confirm_needs_the_exact_preview_and_retries_only_save_once(db_session, monkeypatch):
    actor, channel = _analyst_and_channel(db_session, 874199)
    monkeypatch.setattr(webapp.settings, "API_KEY", "isolated-test-key")
    monkeypatch.setattr(webapp, "session_scope", lambda: nullcontext(db_session))
    monkeypatch.setattr(webapp, "independent_read_session", lambda: nullcontext(db_session))
    app = FastAPI()
    app.include_router(webapp.router)
    app.state.services = {"creation_service": _creation_service(with_outbox=True)}
    order = dict(actor_telegram_id=actor.telegram_user_id, asset="BTCUSDT", market="Futures", side="LONG",
                 order_type="LIMIT", entry=100, stop_loss=95, targets_raw="110@100",
                 channel_ids=[channel.telegram_channel_id], leverage="5", idempotency_key="client-key-000000001")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid",
                                 headers={"Authorization": "Bearer isolated-test-key"}) as client:
        preview = (await client.post("/api/webapp/recommendations/preview", json=order)).json()
        assert preview["ok"] is True
        assert not db_session.query(Recommendation).count()
        for path in ("/api/webapp/create", "/api/webapp/recommendations/confirm"):
            response = (await client.post(path, json=order)).json()
            assert response["error"]["code"] == "PREVIEW_REQUIRED"
        order["preview_token"] = preview["preview_token"]
        changed = (await client.post("/api/webapp/recommendations/confirm", json={**order, "leverage": "10"})).json()
        assert changed["ok"] is False
        assert not db_session.query(Recommendation).count()
        saved = (await client.post("/api/webapp/recommendations/confirm", json=order)).json()
        assert saved["ok"] is True
        replay = (await client.post("/api/webapp/create", json={**order, "idempotency_key": "another-key-000000002"})).json()
        assert saved == replay
        fresh = (await client.post("/api/webapp/recommendations/preview", json={**order, "market": "FUTURES"})).json()
        assert fresh["preview_token"] != preview["preview_token"]
        assert fresh["attempt_ref"] != preview["attempt_ref"]
        fresh_replay = (await client.post("/api/webapp/recommendations/confirm", json={**order, "market": "FUTURES", "preview_token": fresh["preview_token"]})).json()
        assert fresh_replay['ok'] and fresh_replay['public_ref'] != saved['public_ref']
        recovered = (await client.post("/api/webapp/recommendations/attempt", json={"actor_telegram_id": actor.telegram_user_id, "attempt_ref": fresh["attempt_ref"]})).json()
        assert recovered == {"ok": True, "state": "SAVED", "confirmation": fresh_replay}
        other_actor, _ = _analyst_and_channel(db_session, actor.telegram_user_id + 1)
        other = (await client.post("/api/webapp/recommendations/attempt", json={"actor_telegram_id": other_actor.telegram_user_id, "attempt_ref": fresh["attempt_ref"]})).json()
        assert other == {"ok": True, "state": "NOT_RECORDED"}
        assert db_session.query(Recommendation).count() == db_session.query(PublicationDelivery).count() == 2


@pytest.mark.asyncio
async def test_normal_channel_admission_and_server_owned_paper_mode(db_session, monkeypatch):
    from capitalguard.infrastructure.db.models import WebCommandAudit

    actor, _ = _analyst_and_channel(db_session, 874193)
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'isolated-test-key')
    monkeypatch.setattr(webapp, 'session_scope', lambda: nullcontext(db_session))
    app = FastAPI()
    app.include_router(webapp.router)
    app.state.services = {'creation_service': _creation_service(with_outbox=True)}
    order = dict(actor_telegram_id=actor.telegram_user_id, asset='BTCUSDT', market='Spot', side='LONG',
                 order_type='LIMIT', entry=100, stop_loss=95, targets_raw='110@100', channel_ids=[])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://synthetic.invalid',
                                 headers={'Authorization': 'Bearer isolated-test-key'}) as client:
        path = '/api/webapp/recommendations'
        preview = (await client.post(path + '/preview', json=order)).json()
        assert preview['ok'] and preview['preview']['publication']['eligible_channel_count'] == 0
        approved_order = {**order, 'preview_token': preview['preview_token']}
        rejected = (await client.post(path + '/confirm', json=approved_order)).json()
        assert not rejected['ok'] and 'لم يتم اختيار أي قنوات' in rejected['error']['message']
        for action, terms in (('preview', order), ('confirm', approved_order)):
            rejected = (await client.post(path + '/' + action, json={**terms, 'paper_only': True})).json()
            assert not rejected['ok'] and 'يحدده النظام' in rejected['error']['message']
    assert all(db_session.query(table).count() == 0 for table in (Recommendation, PublicationDelivery, WebCommandAudit))


@pytest.mark.asyncio
@pytest.mark.parametrize("role, expected", [
    ("admin_analyst", (True, True, True, True)),
    ("admin", (True, False, True, True)),  # owner not automatically an analyst in Core
    ("analyst", (True, True, True, False)),
    ("trader", (True, False, True, False)),  # historical intake open to all; creation/ops stay role-bound
    ("inactive", (False, False, False, False)),
    ("missing", (False, False, False, False)),
])
async def test_destination_core_permissions(role, expected, db_session, monkeypatch):
    from capitalguard.domain.entities import UserType
    from capitalguard.infrastructure.db.models import User

    actor_id = 874299
    if role in {"analyst", "admin_analyst"}:
        _analyst_and_channel(db_session, actor_id)
    elif role != "missing":
        db_session.add(User(telegram_user_id=actor_id, username="w4_role_fixture", user_type=UserType.TRADER, is_active=role != "inactive"))
        db_session.flush()
    monkeypatch.setattr(webapp.settings, "TELEGRAM_ADMIN_CHAT_ID", str(actor_id if role in {"admin", "admin_analyst", "inactive"} else actor_id + 1))
    monkeypatch.setattr(webapp.settings, "API_KEY", "isolated-test-key")
    monkeypatch.setattr(webapp, "session_scope", lambda: nullcontext(db_session))
    monkeypatch.setattr(webapp, "independent_read_session", lambda: nullcontext(db_session))
    app = FastAPI()
    app.include_router(webapp.router)
    app.state.services = {"creation_service": _creation_service()}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid",
                                 headers={"Authorization": "Bearer isolated-test-key"}) as client:
        position = await client.get(f"/api/webapp/read-models/trader/{actor_id}/recommendations")
        creation = await client.post("/api/webapp/recommendations/preview", json={
            "actor_telegram_id": actor_id, "asset": "BTCUSDT", "market": "Futures", "side": "LONG",
            "order_type": "LIMIT", "entry": 100, "stop_loss": 95, "targets_raw": "110@100", "channel_ids": []})
        audit = await client.get("/api/webapp/historical/intake", params={"actor_telegram_id": actor_id})
        operations = await client.get("/api/webapp/owner/review-batches", params={"actor_telegram_id": actor_id})
        assert (position.is_success, creation.is_success and creation.json().get("ok"), audit.is_success, operations.is_success) == expected
        access = await client.get("/api/webapp/identity/workspace-role", params={"actor_telegram_id": actor_id})
        assert access.json()["role"] == ("user" if role in {"missing", "inactive"} else "admin" if role == "admin_analyst" else role)
        assert access.json()["can_create_recommendation"] is expected[1]


@pytest.mark.asyncio
async def test_owner_approval_rejects_a_missing_or_changed_snapshot(db_session, monkeypatch):
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt, HistoricalImportBatch

    owner, _ = _analyst_and_channel(db_session, 874390)
    batch = HistoricalImportBatch(batch_ref="W4-SYNTHETIC", source_kind="TELEGRAM_FORWARD", manifest_hash="a" * 64,
                                  status="REVIEW_REQUIRED", total_records=1, accepted_records=1, rejected_records=0)
    db_session.add(batch)
    db_session.flush()
    receipt = HistoricalForwardReceipt(batch_id=batch.id, receiver_chat_id=1, receiver_message_id=1,
                                        source_origin_type="TEST_FIXTURE", content_hash="b" * 64, validation_status="STAGED", raw_text="Synthetic reviewed content" + "x" * 400)
    db_session.add(receipt)
    db_session.flush()
    monkeypatch.setattr(webapp.settings, "TELEGRAM_ADMIN_CHAT_ID", str(owner.telegram_user_id))
    monkeypatch.setattr(webapp.settings, "API_KEY", "isolated-test-key")
    monkeypatch.setattr(webapp, "session_scope", lambda: nullcontext(db_session))
    monkeypatch.setattr(webapp, "independent_read_session", lambda: nullcontext(db_session))
    app = FastAPI()
    app.include_router(webapp.router)
    path = "/api/webapp/owner/review-batches"
    order = dict(actor_telegram_id=owner.telegram_user_id, batch_id=batch.id, approved=True, idempotency_key="synthetic-approval-0001")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid",
                                 headers={"Authorization": "Bearer isolated-test-key"}) as client:
        assert (await client.post(path, json=order)).status_code == 403
        async def preview():
            result = await client.get(f"{path}/{batch.id}/preview", params={"actor_telegram_id": owner.telegram_user_id})
            assert result.is_success
            return result.json()["batch"]
        first = await preview()
        assert first["can_approve"] and first["contents"][0]["raw_text"] == receipt.raw_text and first["receipt_ids"] == [receipt.id]
        # Change beyond the old excerpt, without touching the supplied source hash.
        receipt.raw_text += " changed after the old excerpt"
        db_session.flush()
        assert (await client.post(path, json={**order, "reviewed_snapshot": first["snapshot"]})).status_code == 403
        assert batch.status == "REVIEW_REQUIRED"
        updated = await preview()
        approval = await client.post(path, json={**order, "reviewed_snapshot": updated["snapshot"]})
        assert approval.json()["status"] == "VALIDATED"
        assert batch.metadata_json["owner_review"]["receipt_ids"] == [receipt.id]
        assert batch.metadata_json["owner_review"]["reviewed_snapshot"] == updated["snapshot"]


@pytest.mark.asyncio
async def test_owner_review_pages_bind_later_raw_records_and_approve_only_staged_ids(db_session, monkeypatch):
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt, HistoricalImportBatch

    owner, _ = _analyst_and_channel(db_session, 874391)
    batch = HistoricalImportBatch(batch_ref="W4-SYNTHETIC-PAGES", source_kind="TELEGRAM_FORWARD", manifest_hash="a" * 64,
                                  status="REVIEW_REQUIRED", total_records=12, accepted_records=11, rejected_records=1)
    db_session.add(batch)
    db_session.flush()
    rows = [HistoricalForwardReceipt(batch_id=batch.id, receiver_chat_id=1, receiver_message_id=n + 1,
                                      source_origin_type="TEST_FIXTURE", content_hash=f"{n:064x}",
                                      validation_status="STAGED" if n != 10 else "REJECTED",
                                      raw_text=f"Synthetic record {n}:" + "x" * 400) for n in range(12)]
    db_session.add_all(rows)
    db_session.flush()
    staged_ids = [row.id for row in rows if row.validation_status == "STAGED"]
    monkeypatch.setattr(webapp.settings, "TELEGRAM_ADMIN_CHAT_ID", str(owner.telegram_user_id))
    monkeypatch.setattr(webapp.settings, "API_KEY", "isolated-test-key")
    monkeypatch.setattr(webapp, "session_scope", lambda: nullcontext(db_session))
    monkeypatch.setattr(webapp, "independent_read_session", lambda: nullcontext(db_session))
    app = FastAPI()
    app.include_router(webapp.router)
    path = "/api/webapp/owner/review-batches"
    params = {"actor_telegram_id": owner.telegram_user_id}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid",
                                 headers={"Authorization": "Bearer isolated-test-key"}) as client:
        async def preview(page):
            response = await client.get(f"{path}/{batch.id}/preview", params={**params, "page": page})
            assert response.is_success
            return response.json()["batch"]

        first, last = await preview(0), await preview(1)
        assert first["page_count"] == last["page_count"] == 2
        assert first["snapshot"] == last["snapshot"]
        assert first["receipt_ids"] == last["receipt_ids"] == staged_ids
        assert [item["id"] for item in first["contents"] + last["contents"]] == [row.id for row in rows]
        assert last["contents"][-1]["raw_text"] == rows[-1].raw_text
        assert not (await client.get(f"{path}/{batch.id}/preview", params={**params, "page": 2})).is_success
        rows[-1].raw_text += " changed on page two"
        db_session.flush()
        order = dict(**params, batch_id=batch.id, approved=True, idempotency_key="synthetic-approval-pages")
        assert (await client.post(path, json={**order, "reviewed_snapshot": first["snapshot"]})).status_code == 403
        updated = await preview(1)
        saved = await client.post(path, json={**order, "reviewed_snapshot": updated["snapshot"]})
        assert saved.json()["status"] == "VALIDATED"
        assert batch.metadata_json["owner_review"]["receipt_ids"] == staged_ids


@pytest.mark.asyncio
async def test_public_reference_over_web_limit_is_rejected_before_any_lookup(monkeypatch):
    monkeypatch.setattr(webapp.settings, "API_KEY", "isolated-test-key")

    def forbidden_lookup():
        pytest.fail("An oversized Web reference must not reach a Core database lookup")

    monkeypatch.setattr(webapp, "session_scope", forbidden_lookup)
    monkeypatch.setattr(webapp, "independent_read_session", forbidden_lookup)
    app = FastAPI()
    app.include_router(webapp.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid",
                                 headers={"Authorization": "Bearer isolated-test-key"}) as client:
        path = "/api/webapp/read-models/trader/874491/recommendations/" + "R" * 81
        for params in ({}, {"paper_proof": True}):
            assert (await client.get(path, params=params)).status_code == 404
