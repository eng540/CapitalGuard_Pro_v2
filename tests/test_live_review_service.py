import pytest

from capitalguard.application.services.live_review_service import LiveReviewService


def test_live_eligible_plan_requires_explicit_review_action():
    service = LiveReviewService()
    plan = service.prepare({
        "mode": "LIVE_ELIGIBLE",
        "route": "LIVE_REVIEW",
        "reason_codes": ["FRESH_SOURCE_WITHIN_ENTRY_ENVELOPE"],
    })
    assert "ACCEPT_LIVE_REVIEW" in plan.allowed_actions
    assert plan.creates_live_entity is False
    outcome = service.apply(plan, "ACCEPT_LIVE_REVIEW")
    assert outcome.status == "LIVE_REVIEW_ACCEPTED"
    assert outcome.creates_live_entity is False


def test_stale_signal_can_be_recovered_or_imported_without_copy_trading():
    service = LiveReviewService()
    plan = service.prepare({
        "mode": "LIVE_STALE",
        "route": "HISTORICAL_CANDIDATE",
        "reason_codes": ["STALE_LIVE_CANDIDATE"],
    })
    assert "RECOVER_REVIEW" in plan.allowed_actions
    assert service.apply(plan, "RECOVER_REVIEW").creates_live_entity is False
    assert service.apply(plan, "IMPORT_HISTORICAL").status == "HISTORICAL_REVIEW_REQUESTED"


def test_conflict_cannot_be_accepted_as_live():
    service = LiveReviewService()
    plan = service.prepare({"mode": "CONFLICT_REVIEW", "route": "QUARANTINE"})
    with pytest.raises(ValueError, match="not allowed"):
        service.apply(plan, "ACCEPT_LIVE_REVIEW")
    assert service.apply(plan, "REVIEW_CONFLICT").status == "CONFLICT_REVIEW_REQUIRED"


import pytest as _pytest  # noqa: E402


@_pytest.mark.parametrize("mode", ["LIVE_STALE", "HISTORICAL_RECONSTRUCTION", "CLOSED_EVENT", "CONFLICT_REVIEW"])
def test_only_a_live_eligible_item_can_be_accepted_as_live(mode):
    """v4.1 M3 acceptance 'LIVE_STALE is refused': a stale (or older/closed/conflicting) item can never be accepted as live."""
    service = LiveReviewService()
    plan = service.prepare({"mode": mode, "route": "HISTORICAL_CANDIDATE", "reason_codes": []})
    assert "ACCEPT_LIVE_REVIEW" not in plan.allowed_actions
    with _pytest.raises(ValueError):
        service.apply(plan, "ACCEPT_LIVE_REVIEW")
