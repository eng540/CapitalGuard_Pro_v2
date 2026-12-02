from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from capitalguard.application.services.claimed_post_time import claimed_post_time
from capitalguard.application.services.historical_signal_materialization_service import HistoricalSignalMaterializationService
from capitalguard.infrastructure.db.models import HistoricalSignalMaterialization
from tests.test_historical_signal_materialization_service import accepted_g5_draft

FWD = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 1, 18, 5, tzinfo=timezone.utc)


def test_explicit_utc_claim_is_used():
    t = "BTCUSDT LONG FUTURES. Entry 81500. Targets 82000 / 82500. Stop 81000. Posted 2026-10-20 13:00 UTC."
    assert claimed_post_time(t, FWD, NOW) == datetime(2026, 10, 20, 13, 0, tzinfo=timezone.utc)


def test_same_claim_twice_and_boundary_are_accepted():
    assert claimed_post_time("Posted 2026-10-20 13:00 UTC / posted 2026-10-20 13:00 UTC", FWD, NOW) is not None
    assert claimed_post_time("Posted 2026-09-02 18:00 UTC", FWD, NOW) is not None  # exactly 90 days


def test_untrusted_claims_fall_back_to_forward_time():
    for t in [
        "Posted 2026-10-20 13:00",  # no timezone
        "Posted 2026-13-45 13:00 UTC",  # not a date
        "Posted 2026-12-01 19:00 UTC",  # later than the forward time
        "Posted 2027-01-01 10:00 UTC",  # future
        "Posted 2010-01-01 10:00 UTC",  # implausibly old
        "Entry 2026-10-20 13:00 UTC",  # no label
        "Posted 2026-10-20 13:00 UTC. Posted 2026-10-21 13:00 UTC",  # two distinct claims
        "Posted 2026-08-01 13:00 UTC",  # more than 90 days before the forward time
        "",
        None,
    ]:
        assert claimed_post_time(t, FWD, NOW) is None


def test_telegram_original_time_wins_over_a_stated_time(db_session):
    draft, revision = accepted_g5_draft(db_session)
    claimed = revision.source_timestamp - timedelta(days=3)
    revision.raw_text = (revision.raw_text or "") + "\nPosted " + claimed.strftime("%Y-%m-%d %H:%M") + " UTC"
    signal = HistoricalSignalMaterializationService().materialize(db_session, draft_id=draft.id)
    bridge = db_session.execute(select(HistoricalSignalMaterialization)).scalar_one()
    assert signal.decision_timestamp.replace(tzinfo=revision.source_timestamp.tzinfo) == revision.source_timestamp
    assert bridge.provenance_json["decision_time_source"] == "FORWARD"


def test_stated_time_is_the_labeled_fallback_only_without_a_telegram_time(db_session):
    draft, revision = accepted_g5_draft(db_session)
    claimed = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(days=3)
    revision.source_timestamp = None
    revision.raw_text = (revision.raw_text or "") + "\nPosted " + claimed.strftime("%Y-%m-%d %H:%M") + " UTC"
    signal = HistoricalSignalMaterializationService().materialize(db_session, draft_id=draft.id)
    bridge = db_session.execute(select(HistoricalSignalMaterialization)).scalar_one()
    assert signal.decision_timestamp.replace(tzinfo=timezone.utc) == claimed
    assert bridge.provenance_json["decision_time_source"] == "TEXT_POSTED"


def test_no_telegram_time_and_no_usable_claim_is_blocked(db_session):
    import pytest
    from capitalguard.application.services.historical_signal_materialization_service import HistoricalSignalMaterializationBlocked

    draft, revision = accepted_g5_draft(db_session)
    revision.source_timestamp = None
    with pytest.raises(HistoricalSignalMaterializationBlocked, match="SOURCE_TIMESTAMP_MISSING"):
        HistoricalSignalMaterializationService().materialize(db_session, draft_id=draft.id)


def test_materialization_without_claim_keeps_forward_time(db_session):
    draft, revision = accepted_g5_draft(db_session)
    signal = HistoricalSignalMaterializationService().materialize(db_session, draft_id=draft.id)
    bridge = db_session.execute(select(HistoricalSignalMaterialization)).scalar_one()
    assert signal.decision_timestamp.replace(tzinfo=revision.source_timestamp.tzinfo) == revision.source_timestamp
    assert bridge.provenance_json["decision_time_source"] == "FORWARD"


def test_card_states_where_the_simulation_started():
    from capitalguard.interfaces.telegram.presentation_adapter import _simulation_start_line

    text = _simulation_start_line({"decision_time_source": "TEXT_POSTED", "decision_timestamp": "2026-10-20T13:00:00+00:00"})
    fwd = _simulation_start_line({"decision_time_source": "FORWARD", "decision_timestamp": "2026-10-20T13:00:00+00:00"})
    assert "نص الرسالة" in text and "2026" in text
    assert "تيليجرام" in fwd
    assert _simulation_start_line({}) == "" and _simulation_start_line({"decision_time_source": "X", "decision_timestamp": "t"}) == ""


def test_edited_message_anchors_at_creation_time(db_session):
    # Owner rule 45862882: the simulation start is the original CREATE time, never the EDIT time.
    draft, revision = accepted_g5_draft(db_session)
    revision.source_edit_date = revision.source_timestamp + timedelta(hours=6)
    signal = HistoricalSignalMaterializationService().materialize(db_session, draft_id=draft.id)
    bridge = db_session.execute(select(HistoricalSignalMaterialization)).scalar_one()
    assert signal.decision_timestamp.replace(tzinfo=revision.source_timestamp.tzinfo) == revision.source_timestamp
    assert bridge.source_timestamp.replace(tzinfo=revision.source_timestamp.tzinfo) == revision.source_timestamp
    assert signal.decision_timestamp != revision.source_edit_date
    assert bridge.provenance_json["decision_time_source"] == "FORWARD"
