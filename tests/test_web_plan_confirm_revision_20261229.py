"""Item 24: Web weighted/zone preview succeeded, confirmation always failed.

Root cause: the Web plan revision stored was ``telegram-plan:`` plus the
signed-preview attempt reference (``preview-v1-`` + 64 hex = 75 chars),
89 characters into the String(64) ``native_acceptance_revision`` column.
PostgreSQL rejected the insert generically (``لم يصل رد مؤكد``); SQLite
ignores varchar length, so no local test caught it. These tests pin the
stored revision inside the column width for both plan shapes.
"""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from capitalguard.application.services.creation_service import bounded_plan_revision
from capitalguard.application.services.identity_service import IdentityService
from capitalguard.application.services.native_stage_b_recovery import LivePlanEvidenceRegistry
from capitalguard.config import settings
from capitalguard.domain.preview_binding import verify_recommendation_preview
from capitalguard.infrastructure.db.models.recommendation import Recommendation
from tests.test_webapp_analyst_preview_confirm import _analyst_and_channel, _creation_service
from tests.test_webapp_preview_binding_20261217 import issue_bound_token

_PLANS = [
    {"legs": [{"kind": "LIMIT", "price": "100", "weight": "40", "price_to": None},
              {"kind": "LIMIT", "price": "95", "weight": "35", "price_to": None}],
     "close_interval_ms": None, "close_inclusive": True},
    {"legs": [{"kind": "LIMIT", "price": "100", "weight": "100", "price_to": "95"}],
     "close_interval_ms": None, "close_inclusive": True},
]


def _payload(channel_id, plan):
    return {
        "asset": "BTCUSDT", "side": "LONG", "market": "Futures",
        "order_type": "LIMIT", "entry": Decimal("100"),
        "stop_loss": Decimal("90"),
        "targets": [{"price": Decimal("110"), "close_percent": Decimal("50")},
                    {"price": Decimal("120"), "close_percent": Decimal("50")}],
        "notes": "", "target_channel_ids": {channel_id},
        "entry_plan_terms": plan,
    }


def test_bounded_plan_revision_fits_column_and_keeps_short_form():
    attempt_ref = "preview-v1-" + "a" * 64
    assert len("telegram-plan:" + attempt_ref) == 89  # the overflow
    bounded = bounded_plan_revision(attempt_ref)
    assert len("telegram-plan:" + bounded) <= 64
    assert bounded == bounded_plan_revision(attempt_ref)  # deterministic
    assert bounded != bounded_plan_revision("preview-v1-" + "b" * 64)
    uuid_token = "12345678-1234-1234-1234-123456789abc"
    assert bounded_plan_revision(uuid_token) == uuid_token  # Telegram form kept
    column = Recommendation.__table__.c.native_acceptance_revision
    assert column.type.length == 64


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", _PLANS)
async def test_web_plan_confirmation_stores_revision_inside_column(db_session, monkeypatch, plan):
    analyst, channel = _analyst_and_channel(db_session, 874101)
    service = _creation_service(with_outbox=True)
    service.alert_service = SimpleNamespace(plan_evidence_owner=LivePlanEvidenceRegistry())
    monkeypatch.setattr(settings, "API_KEY", "test-preview-binding-key")
    payload = _payload(channel.telegram_channel_id, plan)

    preview = await service.preview_recommendation_async(
        str(analyst.telegram_user_id), db_session,
        explicit_channel_selection=True, **payload)
    assert preview["entry_plan_terms"] == plan

    token = issue_bound_token(analyst.telegram_user_id, payload)
    proof = verify_recommendation_preview(
        settings.API_KEY, token, analyst.telegram_user_id, payload)
    assert len(proof.attempt_ref) == 75

    # The plan writer requires the PostgreSQL dialect; the local test
    # database is SQLite, which also ignores varchar length. Present the
    # production dialect name and keep identity allocation SQLite-safe so
    # the confirmation write itself is exercised end to end.
    engine = db_session.get_bind()
    monkeypatch.setattr(engine.dialect, "name", "postgresql")
    counters = {}
    monkeypatch.setattr(
        IdentityService, "_next_value",
        classmethod(lambda cls, session, scope, scope_id=0:
                    counters.__setitem__((scope, scope_id),
                                         counters.get((scope, scope_id), 0) + 1)
                    or counters[(scope, scope_id)]))

    entity, report = await service.create_and_publish_recommendation_async(
        str(analyst.telegram_user_id), db_session, _review_proof=proof, **payload)
    assert entity is not None and report["queued"] is True

    row = db_session.query(Recommendation).filter_by(id=entity.id).one()
    assert row.native_order_kind == "PLAN"
    assert row.entry_plan_terms == plan
    assert row.native_acceptance_revision.startswith("telegram-plan:")
    assert len(row.native_acceptance_revision) <= 64
