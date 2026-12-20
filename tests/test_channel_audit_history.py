"""Saved public audits reuse private receipts and the existing sample report."""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from capitalguard.application.services.channel_audit_service import public_audit_status
from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.config import settings
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import HistoricalForwardReceipt, User
from capitalguard.interfaces.api.routers import channel_audit
from tests.test_channel_audit_engines import AT, SOURCE, isolated  # noqa: F401


PATH = "/api/webapp/historical/channel-audit/public/history"
PAGE = 20


def _batch(session, actor, *, source="PUBLIC_CHANNEL_PREVIEW", phase="FINISHED", observed_at=AT.isoformat()):
    return HistoricalSignalService().create_import_batch(session, source_kind=source, manifest=[], requested_by_user_id=actor,
        metadata={"channel_audit": {"link": SOURCE.canonical_url, "phase": phase, "observed_at": observed_at,
                                   "scope_complete": phase == "FINISHED", "raw_text": "never returned"}})


def _client(isolated, monkeypatch):
    monkeypatch.setattr(settings, "API_KEY", "fixture-service-key")
    monkeypatch.setenv("CHANNEL_AUDIT_ENABLED", "1")
    monkeypatch.setattr(settings, "WEB_PERSONAL_READS_ENABLED", True)
    monkeypatch.setattr(channel_audit, "independent_read_session", isolated)
    with isolated() as session:
        for id in (1, 2):
            user = session.get(User, id)
            user.is_active = True
            user.user_type = UserType.ANALYST
    app = FastAPI()
    app.include_router(channel_audit.router)
    return TestClient(app, headers={"Authorization": "Bearer fixture-service-key"})


def test_route_scopes_rows_to_owner_and_source_and_reuses_exact_core_report(isolated, monkeypatch):
    client = _client(isolated, monkeypatch)
    with isolated() as session:
        saved = _batch(session, 1)
        other = _batch(session, 2)
        _batch(session, 1, source="AUTHORIZED_USER_HISTORY")
        for i, state in enumerate(("FULL_REPLAY", "NON_AUDITABLE", "EXCLUDED"), 1):
            session.add(HistoricalForwardReceipt(batch_id=saved.id, forwarding_user_id=1, receiver_chat_id=111,
                receiver_message_id=i, source_origin_type="PUBLIC_PREVIEW", source_message_id=i,
                raw_text="private fixture", content_hash="a" * 64,
                metadata_json={"channel_audit_item": {"message_id": str(i), "state": state, "reason": "FIXTURE"}}))
        session.flush()
        observed = public_audit_status(session, actor_id=1, audit_id=saved.id)["report"]
        owned_id, other_id = saved.id, other.id
    response = client.get(PATH, params={"actor_telegram_id": 111})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"limit": PAGE, "next_before_id": None, "audits": [{
        "id": owned_id, "link": SOURCE.canonical_url, "phase": "FINISHED", "observed_at": AT.isoformat(),
        "coverage_denominator": observed["coverage_denominator"], "coverage": observed["coverage"],
    }]}
    assert response.json()["audits"][0]["coverage"] == {"numerator": 1, "denominator": 2}
    assert [row["id"] for row in client.get(PATH, params={"actor_telegram_id": 222}).json()["audits"]] == [other_id]


def test_route_empty_does_not_mean_no_other_account_or_unconfirmed_coverage(isolated, monkeypatch):
    client = _client(isolated, monkeypatch)
    with isolated() as session:
        queued_id = _batch(session, 2, phase="QUEUED", observed_at=None).id
    assert client.get(PATH, params={"actor_telegram_id": 111}).json() == {"audits": [], "limit": PAGE, "next_before_id": None}
    assert client.get(PATH, params={"actor_telegram_id": 222}).json()["audits"] == [{
        "id": queued_id, "link": SOURCE.canonical_url, "observed_at": None, "phase": "QUEUED",
        "coverage_denominator": None, "coverage": None,
    }]


def test_route_caps_newest_first_pages_without_duplicates_or_foreign_rows(isolated, monkeypatch):
    client = _client(isolated, monkeypatch)
    with isolated() as session:
        older = _batch(session, 1).id
        foreign = _batch(session, 2).id
        owned = [_batch(session, 1).id for _ in range(PAGE)]
    one = client.get(PATH, params={"actor_telegram_id": 111}).json()
    assert len(one["audits"]) == one["limit"] == PAGE
    assert [row["id"] for row in one["audits"]] == list(reversed(owned))
    assert one["next_before_id"] == owned[0]
    two = client.get(PATH, params={"actor_telegram_id": 111, "before_id": one["next_before_id"]}).json()
    assert [row["id"] for row in two["audits"]] == [older] and two["next_before_id"] is None
    # A different cursor cannot grant access to someone else's rows.
    assert [row["id"] for row in client.get(PATH, params={"actor_telegram_id": 111, "before_id": foreign}).json()["audits"]] == [older]
    assert client.get(PATH, params={"actor_telegram_id": 111, "before_id": 0}).status_code == 422


def test_route_preserves_service_feature_and_workspace_gates(isolated, monkeypatch):
    client = _client(isolated, monkeypatch)
    assert client.get(PATH, params={"actor_telegram_id": 111}, headers={"Authorization": "Bearer wrong-fixture"}).status_code in (401, 403)
    assert client.get(PATH, params={"actor_telegram_id": 333}).status_code == 403
    monkeypatch.setattr(settings, "WEB_PERSONAL_READS_ENABLED", False)
    assert client.get(PATH, params={"actor_telegram_id": 111}).status_code == 503
    monkeypatch.setattr(settings, "WEB_PERSONAL_READS_ENABLED", True)
    monkeypatch.setenv("CHANNEL_AUDIT_ENABLED", "0")
    assert client.get(PATH, params={"actor_telegram_id": 111}).status_code == 503
