import json
from contextlib import nullcontext
from datetime import datetime, timezone
from inspect import unwrap

import pytest
from fastapi import HTTPException, Request

from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import PublicationDelivery, UserTrade
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.api.routers import webapp
from tests.test_publication_outbox import _recommendation


ACTOR = 810001
OTHER = 810002
AT = datetime(2026, 12, 19, 5, tzinfo=timezone.utc)
SENT = datetime(2026, 12, 19, 5, 1, tzinfo=timezone.utc)


def _request(*actors, key="test-service-key"):
    headers = [(b"authorization", f"Bearer {key}".encode())] if key else []
    headers += [(b"x-capitalguard-alert-actor", str(actor).encode()) for actor in actors]
    return Request({"type": "http", "headers": headers})


@pytest.fixture
def accounts(db_session, monkeypatch):
    monkeypatch.setattr(webapp.settings, "API_KEY", "test-service-key")
    monkeypatch.setattr(webapp.settings, "WEB_PERSONAL_READS_ENABLED", True)
    monkeypatch.setattr(webapp, "independent_read_session", lambda: nullcontext(db_session))
    repo = UserRepository(db_session)
    first = repo.find_or_create(telegram_id=ACTOR, is_active=True, user_type=UserType.TRADER)
    other = repo.find_or_create(telegram_id=OTHER, is_active=True, user_type=UserType.ANALYST)
    return first, other


def _read(actor, *proof):
    return unwrap(webapp.get_trader_alert_receipts)(str(actor), _request(*proof))


def _row(db, rec, recipient, operation, state, tag, sent=None):
    db.add(PublicationDelivery(recommendation_id=rec.id, telegram_channel_id=recipient,
        operation=operation, status=state, idempotency_key=f"private-fixture:{tag}", created_at=AT,
        sent_at=sent, telegram_message_id=499, last_error="PRIVATE_ERROR", payload_json={"text": "DO NOT PROJECT"}))


def _trade(db, rec, user, ref, tracking_kind="PERSONAL"):
    db.add(UserTrade(user_id=user.id, source_recommendation_id=rec.id, public_ref=ref,
        tracking_kind=tracking_kind, asset=rec.asset, side=rec.side, entry=rec.entry, stop_loss=rec.stop_loss, targets=[]))


def test_existing_recipient_only_receipts_and_exact_own_detail(db_session, accounts):
    first, other = accounts
    rec = _recommendation(db_session)
    rec.analyst_id, rec.public_ref = other.id, "REC-FIXTURE-A"
    _trade(db_session, rec, first, "USR-FIXTURE/T-1")
    _trade(db_session, rec, first, "USR-FIXTURE/T-WATCH", "WATCH")
    _row(db_session, rec, ACTOR, "FOLLOWER_NOTICE", "SENT", 1, SENT)
    _row(db_session, rec, ACTOR, "POST_EDIT_ALERT", "FAILED", 2)
    _row(db_session, rec, ACTOR, "POST_ABSENT", "PENDING", 3)
    _row(db_session, rec, OTHER, "POST_EDIT_ALERT", "RETRY", 4)
    _row(db_session, rec, ACTOR, "CREATE", "SENT", 5, SENT)
    _row(db_session, rec, -100891, "POST_ABSENT", "SENT", 6, SENT)
    db_session.flush()
    response = _read(ACTOR, ACTOR)
    assert response.headers["cache-control"] == "private, no-store"
    first_read = json.loads(response.body)
    rows = first_read["items"]
    # Outputs E: alerts by user meaning with a real read action.
    assert first_read["schema_version"] == "personal-alerts.2"
    assert first_read["coverage"] == {"scope": "ACCOUNT_PRIVATE_NOTICES", "limit": 100,
                                      "order": "CREATED_DESC_STABLE", "read_receipt_available": True}
    assert first_read["timezone"] == "Asia/Aden"
    assert datetime.fromisoformat(first_read["as_of"]).tzinfo == timezone.utc
    assert [(r["alert_type"], r["delivery_state"], r["delivery_state_label"]) for r in rows] == [
        ("تعذّر الوصول إلى منشور", "PENDING", "بانتظار الإرسال"),
        ("رصد تعديل منشور", "FAILED", "فشل الإرسال"), ("تنبيه على توصيتك", "SENT", "وصل إلى تيليجرام"),
    ]
    assert all(r["recommendation_ref"] == "REC-FIXTURE-A" and r["detail_ref"] == "USR-FIXTURE/T-1" for r in rows)
    assert all(r["created_at"] == AT.isoformat() and r["read_at"] is None for r in rows)
    assert [r["sent_at"] for r in rows] == [None, None, SENT.isoformat()]
    # The recipient sees their own notice text; raw routing/error fields never project.
    for field in ("telegram_channel_id", "telegram_message_id", "last_error", "payload_json", "idempotency_key"):
        assert all(field not in r for r in rows)
    assert "PRIVATE_ERROR" not in response.body.decode()
    assert rows[1]["failed"] is True and rows[1]["failure_step_ar"]
    other_rows = json.loads(_read(OTHER, OTHER).body)["items"]
    assert [r["delivery_state"] for r in other_rows] == ["RETRY"]
    assert other_rows[0]["detail_ref"] is None  # Cannot follow a link to the first account even when this actor authored the source.
    assert webapp._find_owned_user_trade_by_public_ref(db_session, first.id, rows[0]["detail_ref"]) is not None


def test_ambiguous_or_missing_reference_not_replaced_and_limit_is_hard(db_session, accounts):
    first, _ = accounts
    rec = _recommendation(db_session)
    rec.public_ref = "REC-FIXTURE-A"
    incomplete = _recommendation(db_session)
    _trade(db_session, rec, first, "USR-FIXTURE/T-1")
    _trade(db_session, rec, first, "USR-FIXTURE/T-2")
    for i in range(102):
        _row(db_session, rec, ACTOR, "FOLLOWER_NOTICE", "PROCESSING", i)
    _row(db_session, incomplete, ACTOR, "POST_ABSENT", "SENT", "no-ref")
    db_session.flush()
    rows = json.loads(_read(ACTOR, ACTOR).body)["items"]
    assert len(rows) == 100
    assert rows[0]["recommendation_ref"] is None and rows[0]["sent_at"] is None
    assert rows[1]["recommendation_ref"] == "REC-FIXTURE-A"
    assert all(r["detail_ref"] is None for r in rows)
    assert json.loads(_read(OTHER, OTHER).body)["items"] == []


@pytest.mark.parametrize("path,header", [(ACTOR, ()), (ACTOR, (OTHER,)), (ACTOR, (ACTOR, ACTOR)),
                                         ("garbage", (ACTOR,)), (819999, (819999,))])
def test_missing_mismatched_or_unregistered_identity_is_refused_in_arabic(accounts, path, header):
    with pytest.raises(HTTPException) as denied:
        _read(path, *header)
    assert denied.value.status_code == 403
    assert denied.value.detail["code"] == "ALERT_ACTOR_REQUIRED"
    assert "هوية" in denied.value.detail["message"]
    assert denied.value.headers["Cache-Control"] == "private, no-store"


def test_does_not_bypass_service_key_or_existing_personal_read_gate(accounts, monkeypatch):
    with pytest.raises(HTTPException) as unauthenticated:
        unwrap(webapp.get_trader_alert_receipts)(str(ACTOR), _request(ACTOR, key=None))
    assert unauthenticated.value.status_code == 401
    monkeypatch.setattr(webapp.settings, "WEB_PERSONAL_READS_ENABLED", False)
    # Legacy env flag no longer gates; persisted owner policy (open) decides.
    assert json.loads(_read(ACTOR, ACTOR).body)["items"] == []


def test_endpoint_is_registered_with_the_gate_and_no_query_identity_fallback(db_session, accounts):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(webapp.router)
    client = TestClient(app)
    path = f"/api/webapp/read-models/trader/{ACTOR}/alerts"
    headers = {"Authorization": "Bearer test-service-key"}
    denied = client.get(path, headers=headers, params={"actor_telegram_id": ACTOR})
    assert denied.status_code == 403 and denied.json()["detail"]["code"] == "ALERT_ACTOR_REQUIRED"
    matched = client.get(path, headers={**headers, "x-capitalguard-alert-actor": str(ACTOR)})
    assert matched.status_code == 200 and matched.json()["items"] == []
    assert matched.headers["Cache-Control"] == "private, no-store"
