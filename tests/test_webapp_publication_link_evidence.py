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


@pytest.mark.parametrize("case,complete,edited", [
    ("material", True, [{"channel_id": "-10012345", "message_id": "25"}]),
    ("no_baseline", True, []),
    ("wrong_post", True, []),
    ("other_recommendation", True, []),
    ("pending", False, []),
    ("saved_only", False, []),
    ("conflict", False, []),
    ("no_records", False, []),
])
def test_post_audit_discloses_only_coherent_pairs_and_scoped_material_edit_facts(db_session, monkeypatch, case, complete, edited):
    from capitalguard.application.services.channel_post_edit_audit import ALERT, observe_edit
    from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
    from capitalguard.infrastructure.db.models import Channel
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    repo = UserRepository(db_session)
    author = repo.find_or_create(818180, is_active=True, user_type=UserType.ANALYST)
    stranger = repo.find_or_create(818181, is_active=True, user_type=UserType.ANALYST)
    monkeypatch.setattr(webapp.settings, "TELEGRAM_ADMIN_CHAT_ID", str(stranger.telegram_user_id))
    rec = _recommendation(db_session)
    rec.analyst_id, rec.public_ref = author.id, "REC-CORRECT"
    db_session.add(Channel(analyst_id=author.id, telegram_channel_id=-10012345, is_active=True))
    outbox = PublicationOutboxService(RecommendationRepository(), None)
    if case != "no_records":
        saved_id = 26 if case == "conflict" else 25
        db_session.add(PublishedMessage(recommendation_id=rec.id, telegram_channel_id=-10012345, telegram_message_id=saved_id))
        if case != "saved_only":
            create, = outbox.enqueue_create_deliveries(db_session, rec.id, [-10012345], wake_worker=False)
            create.status, create.telegram_message_id = "SENT", 25
            create.sent_at = datetime.fromtimestamp(1797500000, timezone.utc)
            if case != "no_baseline":
                create.payload_json = {"channel_post_edit_evidence":{"system_text":"private original body","system_time":1797500000}}
    if case == "pending":
        outbox.enqueue_create_deliveries(db_session, rec.id, [-10088888], wake_worker=False)
    db_session.flush()
    if case in {"material", "no_baseline"}:
        outcome = observe_edit(db_session, outbox, channel_id=-10012345, message_id=25, timestamp=1797500001,
                               text="private edited body")
        assert outcome == ("MATERIAL_EDIT" if case == "material" else "NO_BASELINE")
        for alert in db_session.query(PublicationDelivery).filter_by(operation=ALERT):
            alert.status = "FAILED"  # The evidence exists even if private notification did not reach its recipient.
    elif case in {"wrong_post", "other_recommendation"}:
        wrong = _recommendation(db_session) if case == "other_recommendation" else rec
        post_id = 25 if case == "other_recommendation" else 88
        db_session.add(PublicationDelivery(recommendation_id=wrong.id, telegram_channel_id=author.telegram_user_id,
            operation=ALERT, idempotency_key=f"fixture:event:post-edit:-10012345:{post_id}:1797500001:{'a' * 64}",
            payload_json={"text":"private edited body"}))
    db_session.flush()
    before = db_session.query(PublicationDelivery).count(), db_session.query(PublishedMessage).count()
    monkeypatch.setattr(webapp, "require_core_service_key", lambda _: None)
    monkeypatch.setattr(webapp, "session_scope", lambda: nullcontext(db_session))
    get = unwrap(webapp.get_analyst_recommendation_publication)
    request = SimpleNamespace(headers={})
    old = get(rec.public_ref, author.telegram_user_id, request, include_link_evidence=True)
    assert "post_audit" not in old["publication"]["link_evidence"]
    answer = get(rec.public_ref, author.telegram_user_id, request, include_link_evidence=True, include_post_audit=True)
    assert answer["publication"]["link_evidence"]["post_audit"] == {"edited":edited,"complete":complete}
    for secret in ("private original body", "private edited body", str(stranger.telegram_user_id), "idempotency_key"):
        assert secret not in str(answer)
    assert (db_session.query(PublicationDelivery).count(), db_session.query(PublishedMessage).count()) == before
    with pytest.raises(HTTPException) as failure:
        get(rec.public_ref, stranger.telegram_user_id, request, include_link_evidence=True, include_post_audit=True)
    assert failure.value.status_code == 404


@pytest.mark.parametrize('case', ['duplicate_sent', 'undated_competitor', 'duplicate_saved'])
def test_ambiguous_receipts_do_not_produce_a_positive_pasted_link_verdict(db_session, monkeypatch, case):
    analyst = UserRepository(db_session).find_or_create(telegram_id=818190, is_active=True, user_type=UserType.ANALYST)
    rec = _recommendation(db_session)
    rec.analyst_id, rec.public_ref = analyst.id, 'REC-CONFLICT'
    target, clear = -10012345, -10045678
    now = datetime.now(timezone.utc)
    for channel_id in (target, clear):
        db_session.add(PublishedMessage(recommendation_id=rec.id, telegram_channel_id=channel_id, telegram_message_id=25))
        db_session.add(PublicationDelivery(recommendation_id=rec.id, telegram_channel_id=channel_id,
            operation='CREATE', status='SENT', sent_at=now, telegram_message_id=25, idempotency_key=f'fixture:{channel_id}'))
    if case == 'duplicate_saved':
        db_session.add(PublishedMessage(recommendation_id=rec.id, telegram_channel_id=target, telegram_message_id=25))
    else:
        duplicate = case == 'duplicate_sent'
        db_session.add(PublicationDelivery(recommendation_id=rec.id, telegram_channel_id=target,
            operation='CREATE', status='SENT', sent_at=now if duplicate else None,
            telegram_message_id=25 if duplicate else 26, idempotency_key='conflicting-receipt'))
    db_session.add(PublicationDelivery(recommendation_id=rec.id, telegram_channel_id=analyst.telegram_user_id,
        operation='POST_EDIT_ALERT', idempotency_key=f'fixture:event:post-edit:{target}:25:1797500001:{"a" * 64}',
        payload_json={'text':'private fixture text'}))
    db_session.flush()
    before = db_session.query(PublicationDelivery).count(), db_session.query(PublishedMessage).count()
    monkeypatch.setattr(webapp, 'require_core_service_key', lambda _: None)
    monkeypatch.setattr(webapp, 'session_scope', lambda: nullcontext(db_session))
    get = unwrap(webapp.get_analyst_recommendation_publication)
    request = SimpleNamespace(headers={})
    response = get(rec.public_ref, analyst.telegram_user_id, request, include_link_evidence=True, include_post_audit=True)
    assert response['publication']['link_evidence'] == {
        'matched':[{'channel_id':str(clear), 'message_id':'25'}], 'conflicting_channel_ids':[str(target)],
        'post_audit':{'edited':[], 'complete':False},
    }
    assert 'private fixture text' not in str(response)
    assert (db_session.query(PublicationDelivery).count(), db_session.query(PublishedMessage).count()) == before
