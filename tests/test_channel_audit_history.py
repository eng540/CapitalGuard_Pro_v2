"""Saved public audits reuse private receipts and the existing sample report."""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from capitalguard.application.services.channel_audit_scope import (
    PublicChannelSource, current_scope_limits, legacy_scope_limits,
)
from capitalguard.application.services.channel_audit_public_reader import PublicChannelSnapshot
from capitalguard.application.services.channel_audit_service import (
    execute_public_audit, public_audit_status, reserve_public_audit,
)
from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.config import settings
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import HistoricalForwardReceipt, User
from capitalguard.interfaces.api.routers import channel_audit
from tests.test_channel_audit_engines import AT, SOURCE, isolated  # noqa: F401


PATH = "/api/webapp/historical/channel-audit/public/history"
PAGE = 20


def _batch(session, actor, *, source="PUBLIC_CHANNEL_PREVIEW", phase="FINISHED", observed_at=AT.isoformat(), limits=None):
    return HistoricalSignalService().create_import_batch(session, source_kind=source, manifest=[], requested_by_user_id=actor,
        metadata={"channel_audit": {"link": SOURCE.canonical_url, "phase": phase, "observed_at": observed_at,
                                   "scope_complete": phase == "FINISHED", "raw_text": "never returned",
                                   **(limits or {})}})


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
        "failure_breakdown": observed["failure_breakdown"],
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
        "coverage_denominator": None, "coverage": None, "failure_breakdown": None,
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
    # Legacy env flags no longer gate: open by default, owner policy decides.
    assert client.get(PATH, params={"actor_telegram_id": 111}).status_code == 200
    monkeypatch.setattr(settings, "WEB_PERSONAL_READS_ENABLED", True)
    monkeypatch.setenv("CHANNEL_AUDIT_ENABLED", "0")


def test_old_receipt_without_recorded_limits_reports_unknown_not_current_limits(isolated):
    with isolated() as session:
        old = _batch(session, 1)  # created under the former window, no limits saved
        status = public_audit_status(session, actor_id=1, audit_id=old.id)
    assert status["max_posts"] is None and status["max_pages"] is None
    assert status["read_budget_seconds"] is None
    assert (status["max_posts"], status["max_pages"]) != (200, 10)


def test_receipt_displays_the_limits_recorded_at_its_creation(isolated):
    with isolated() as session:
        recorded = _batch(session, 1, limits={"max_posts": 60, "max_pages": 3, "read_budget_seconds": 12})
        status = public_audit_status(session, actor_id=1, audit_id=recorded.id)
    assert (status["max_posts"], status["max_pages"], status["read_budget_seconds"]) == (60, 3, 12)


def test_explicitly_confirmed_limits_are_reserved_and_executed(isolated):
    import asyncio
    from datetime import datetime, timezone
    seen = {}
    def read_source(source, *, on_progress=None, limits=None):
        seen["limits"] = limits
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), (), 0, False, "SOURCE_NO_VISIBLE_POSTS")
    with isolated() as session:
        batch = reserve_public_audit(session, actor_id=1,
                                     source=PublicChannelSource.from_input(SOURCE.canonical_url),
                                     agreed_limits=current_scope_limits())
        batch_id = batch.id
        status = public_audit_status(session, actor_id=1, audit_id=batch_id)
    assert current_scope_limits() == {"max_posts": 200, "max_pages": 10, "read_budget_seconds": 45}
    assert (status["max_posts"], status["max_pages"], status["read_budget_seconds"]) == (200, 10, 45)
    assert status["scope_limits_source"] == "CONFIRMED"
    asyncio.run(execute_public_audit(batch_id, sessions=isolated, read_source=read_source))
    assert seen["limits"] == current_scope_limits()


def test_link_only_reservation_is_capped_at_the_legacy_window(isolated):
    import asyncio
    from datetime import datetime, timezone
    seen = {}
    def read_source(source, *, on_progress=None, limits=None):
        seen["limits"] = limits
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), (), 0, False, "SOURCE_NO_VISIBLE_POSTS")
    with isolated() as session:
        # An older Web build sends the link alone; it promised only 60/3/12.
        batch = reserve_public_audit(session, actor_id=1,
                                     source=PublicChannelSource.from_input(SOURCE.canonical_url))
        batch_id = batch.id
        status = public_audit_status(session, actor_id=1, audit_id=batch_id)
    assert (status["max_posts"], status["max_pages"], status["read_budget_seconds"]) == (60, 3, 12)
    assert status["scope_limits_source"] == "LEGACY_LINK_ONLY"
    asyncio.run(execute_public_audit(batch_id, sessions=isolated, read_source=read_source))
    assert seen["limits"] == legacy_scope_limits()


def test_undeclared_confirmed_scope_is_refused_before_reservation(isolated):
    import pytest
    with isolated() as session, pytest.raises(ValueError):
        reserve_public_audit(session, actor_id=1,
                             source=PublicChannelSource.from_input(SOURCE.canonical_url),
                             agreed_limits={"max_posts": 500, "max_pages": 25,
                                            "read_budget_seconds": 90})


def test_execution_runs_under_reservation_limits_not_newer_ones(isolated):
    import asyncio
    from datetime import datetime, timezone
    promised = {"max_posts": 60, "max_pages": 3, "read_budget_seconds": 12}
    seen = {}
    def read_source(source, *, on_progress=None, limits=None):
        seen["limits"] = limits
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), (), 0, False, "SOURCE_NO_VISIBLE_POSTS")
    with isolated() as session:
        batch = _batch(session, 1, phase="QUEUED", limits=promised)
        batch_id = batch.id
    asyncio.run(execute_public_audit(batch_id, sessions=isolated, read_source=read_source))
    assert seen["limits"] == promised  # the original promise, not today's 200/10/45
    with isolated() as session:
        status = public_audit_status(session, actor_id=1, audit_id=batch_id)
    assert (status["max_posts"], status["max_pages"], status["read_budget_seconds"]) == (60, 3, 12)


def test_queued_reservation_without_recorded_limits_executes_at_legacy_cap(isolated):
    import asyncio
    from datetime import datetime, timezone
    seen = {}
    def read_source(source, *, on_progress=None, limits=None):
        seen["limits"] = limits
        return PublicChannelSnapshot(source, datetime.now(timezone.utc), (), 0, False, "SOURCE_NO_VISIBLE_POSTS")
    with isolated() as session:
        batch = _batch(session, 1, phase="QUEUED")  # reserved before limits were recorded
        batch_id = batch.id
    asyncio.run(execute_public_audit(batch_id, sessions=isolated, read_source=read_source))
    # Capped at the window it was promised; the 61st post is never read and
    # the receipt basis announces the limits that actually executed.
    assert seen["limits"] == legacy_scope_limits() == {"max_posts": 60, "max_pages": 3,
                                                       "read_budget_seconds": 12}
    with isolated() as session:
        status = public_audit_status(session, actor_id=1, audit_id=batch_id)
    assert (status["max_posts"], status["max_pages"], status["read_budget_seconds"]) == (60, 3, 12)
    assert status["scope_limits_source"] == "LEGACY_UNRECORDED_RESERVATION"
