from contextlib import nullcontext
from datetime import datetime, timezone
from inspect import unwrap
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.api.routers import webapp
from tests.test_publication_outbox import _recommendation


@pytest.mark.parametrize("case,expected", [
    ("match", {"matched": [{"channel_id": "-10012345", "message_id": "25"}], "conflicting_channel_ids": []}),
    ("other_message", {"matched": [], "conflicting_channel_ids": ["-10012345"]}),
    ("pending", {"matched": [], "conflicting_channel_ids": []}),
    ("update_only", {"matched": [], "conflicting_channel_ids": []}),
    ("no_saved_message", {"matched": [], "conflicting_channel_ids": []}),
    ("no_sent_time", {"matched": [], "conflicting_channel_ids": []}),
    ("other_recommendation", {"matched": [], "conflicting_channel_ids": []}),
])
def test_owner_scoped_opt_in_requires_agreeing_saved_and_sent_create_rows(db_session, monkeypatch, case, expected):
    analyst = UserRepository(db_session).find_or_create(telegram_id=818170, is_active=True, user_type=UserType.ANALYST)
    rec = _recommendation(db_session)
    rec.analyst_id = analyst.id
    rec.public_ref = "REC-FIXTURE-42"
    other = UserRepository(db_session).find_or_create(telegram_id=818171, is_active=True, user_type=UserType.ANALYST)
    sent_at = None if case == "no_sent_time" else datetime.now(timezone.utc)
    db_session.add(PublicationDelivery(recommendation_id=rec.id, telegram_channel_id=-10012345,
        operation="UPDATE" if case == "update_only" else "CREATE", status="PENDING" if case == "pending" else "SENT",
        idempotency_key="fixture-delivery", telegram_message_id=25, sent_at=sent_at))
    if case != "no_saved_message":
        linked_rec = _recommendation(db_session) if case == "other_recommendation" else rec
        db_session.add(PublishedMessage(recommendation_id=linked_rec.id, telegram_channel_id=-10012345,
            telegram_message_id=26 if case == "other_message" else 25))
    db_session.flush()
    before = db_session.query(PublicationDelivery).count(), db_session.query(PublishedMessage).count()
    monkeypatch.setattr(webapp, "require_core_service_key", lambda _: None)
    monkeypatch.setattr(webapp, "session_scope", lambda: nullcontext(db_session))
    get = unwrap(webapp.get_analyst_recommendation_publication)
    request = SimpleNamespace(headers={})
    unextended = get(rec.public_ref, analyst.telegram_user_id, request)
    assert "link_evidence" not in unextended["publication"]
    checked = get(rec.public_ref, analyst.telegram_user_id, request, include_link_evidence=True)
    assert checked["public_ref"] == rec.public_ref
    assert checked["publication"].pop("link_evidence") == expected
    assert checked == unextended
    with pytest.raises(HTTPException) as failure:
        get(rec.public_ref, other.telegram_user_id, request, include_link_evidence=True)
    assert failure.value.status_code == 404
    assert (db_session.query(PublicationDelivery).count(), db_session.query(PublishedMessage).count()) == before
