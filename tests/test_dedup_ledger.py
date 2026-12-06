from datetime import datetime, timedelta, timezone
from decimal import Decimal

from capitalguard.application.services.dedup_service import DedupLedgerService


def _payload():
    return {
        "asset": "BTCUSDT",
        "side": "LONG",
        "entry": Decimal("60000"),
        "stop_loss": Decimal("59000"),
        "targets": [{"price": "61000", "close_percent": 100.0}],
        "source_text": "BTCUSDT LONG Entry 60000 SL 59000 TP 61000",
    }


def test_first_signal_is_accepted_and_recorded(db_session):
    service = DedupLedgerService(window_seconds=300)
    now = datetime(2026, 8, 19, 12, 0, tzinfo=timezone.utc)

    decision = service.check_and_record(
        db_session,
        user_id=1,
        source_channel_id=123,
        now=now,
        **_payload(),
    )

    assert decision.duplicate is False
    assert len(decision.fingerprint) == 64
    assert decision.ledger.outcome == "accepted"
    db_session.commit()


def test_same_signal_is_rejected_inside_window(db_session):
    service = DedupLedgerService(window_seconds=300)
    now = datetime(2026, 8, 19, 12, 0, tzinfo=timezone.utc)

    first = service.check_and_record(
        db_session,
        user_id=1,
        source_channel_id=123,
        now=now,
        **_payload(),
    )
    db_session.commit()

    second = service.check_and_record(
        db_session,
        user_id=1,
        source_channel_id=123,
        now=now + timedelta(seconds=60),
        **_payload(),
    )

    assert first.fingerprint == second.fingerprint
    assert second.duplicate is True
    assert second.ledger.id == first.ledger.id
    assert second.ledger.outcome == "duplicate"


def test_same_signal_is_accepted_in_next_window(db_session):
    service = DedupLedgerService(window_seconds=300)
    now = datetime(2026, 8, 19, 12, 0, tzinfo=timezone.utc)

    service.check_and_record(
        db_session,
        user_id=1,
        source_channel_id=123,
        now=now,
        **_payload(),
    )
    db_session.commit()

    next_window = service.check_and_record(
        db_session,
        user_id=1,
        source_channel_id=123,
        now=now + timedelta(seconds=301),
        **_payload(),
    )

    assert next_window.duplicate is False


def test_bucket_edge_forwards_are_duplicates(db_session):
    """F-65: identical forwards 2 s apart across a 5-minute bucket edge used to
    land in different buckets and both pass; the rolling window catches them."""
    service = DedupLedgerService(window_seconds=300)
    first = service.check_and_record(
        db_session,
        user_id=1,
        source_channel_id=123,
        now=datetime(2026, 8, 19, 12, 4, 59, tzinfo=timezone.utc),
        **_payload(),
    )
    db_session.commit()

    second = service.check_and_record(
        db_session,
        user_id=1,
        source_channel_id=123,
        now=datetime(2026, 8, 19, 12, 5, 1, tzinfo=timezone.utc),
        **_payload(),
    )

    assert second.duplicate is True
    assert second.ledger.id == first.ledger.id


def test_window_rolls_forward_with_each_sighting(db_session):
    """F-65: each duplicate sighting refreshes last_seen_at, so a repeat 250 s
    after the previous one is still inside the rolling 300 s window even though
    it is 500 s after the first signal."""
    service = DedupLedgerService(window_seconds=300)
    now = datetime(2026, 8, 19, 12, 0, 0, tzinfo=timezone.utc)

    first = service.check_and_record(db_session, user_id=1, source_channel_id=123, now=now, **_payload())
    db_session.commit()
    second = service.check_and_record(
        db_session, user_id=1, source_channel_id=123, now=now + timedelta(seconds=250), **_payload()
    )
    db_session.commit()
    third = service.check_and_record(
        db_session, user_id=1, source_channel_id=123, now=now + timedelta(seconds=500), **_payload()
    )

    assert second.duplicate is True
    assert third.duplicate is True
    assert third.ledger.id == first.ledger.id


def test_exactly_window_seconds_apart_is_still_duplicate(db_session):
    service = DedupLedgerService(window_seconds=300)
    now = datetime(2026, 8, 19, 12, 0, 0, tzinfo=timezone.utc)

    service.check_and_record(db_session, user_id=1, source_channel_id=123, now=now, **_payload())
    db_session.commit()
    edge = service.check_and_record(
        db_session, user_id=1, source_channel_id=123, now=now + timedelta(seconds=300), **_payload()
    )

    assert edge.duplicate is True
