"""Reviewer item 19: performance-denominator classification contract.

Producer shapes mirrored from the writers:
- MARKET creation is born ACTIVE, stamps activated_at and records CREATED_ACTIVE only
  (creation_service); no ACTIVATED event is ever written for it.
- A manual cancel of a never-activated PENDING record writes status=CLOSED with a
  PENDING_CANCELLED event (lifecycle E-M2).
- Every recommendation close writes FINAL_CLOSE with the cause in event_data.reason
  (lifecycle _stage_recommendation_close); the trailing stop's reason is SL_HIT.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

from capitalguard.application.services.summary_contract import (
    BUCKET_CANCELLED, BUCKET_CLOSED_MANUAL, BUCKET_CLOSED_STOP, BUCKET_CLOSED_TARGETS,
    BUCKET_EXPIRED_BEFORE_ENTRY, classify_record, has_activation_evidence,
    measurable_closed_result, summarize_records,
)

_T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _ev(etype, minute=1, data=None):
    return NS(event_type=etype, event_data=data or {},
              event_timestamp=_T0 + timedelta(minutes=minute), id=minute)


def _rec(events=(), *, activated_at=None, pnl=None, basis=None, targets=2):
    return NS(
        status=NS(value="CLOSED"),
        events=list(events),
        activated_at=activated_at,
        targets=NS(values=[NS(price=NS(value=100 + i), close_percent=50)
                           for i in range(1, targets + 1)]),
        entry=NS(value=100),
        exit_price=NS(value=105) if pnl is not None else None,
        side="LONG",
        pnl_percentage=pnl,
        pnl_basis=basis,
    )


def test_market_created_active_is_activation_evidence():
    market = _rec(
        [_ev("CREATED_ACTIVE", 1),
         _ev("FINAL_CLOSE", 5, {"reason": "MANUAL_CLOSE", "mode": "MANUAL", "price": 99.88})],
        activated_at=_T0, pnl="-0.12", basis="LEGACY_LAST_EXIT",
    )
    assert has_activation_evidence(market)
    assert classify_record(market) == BUCKET_CLOSED_MANUAL
    bucket, value, _basis, reason = measurable_closed_result(market)
    assert bucket == BUCKET_CLOSED_MANUAL
    assert value == Decimal("-0.12") and reason is None


def test_activated_at_alone_is_activation_evidence():
    rec = _rec([_ev("FINAL_CLOSE", 5, {"reason": "SL_HIT", "mode": "AUTO"})],
               activated_at=_T0, pnl="-5.0", basis="LEGACY_LAST_EXIT")
    assert classify_record(rec) == BUCKET_CLOSED_STOP


def test_closed_market_result_enters_the_denominator():
    market_loss = _rec(
        [_ev("CREATED_ACTIVE", 1),
         _ev("FINAL_CLOSE", 5, {"reason": "MANUAL_CLOSE", "mode": "MANUAL"})],
        activated_at=_T0, pnl="-0.12", basis="LEGACY_LAST_EXIT",
    )
    contract = summarize_records([market_loss], scope={"kind": "analyst", "id": 1})
    breakdown = contract["inputs"]["breakdown"]
    assert breakdown[BUCKET_EXPIRED_BEFORE_ENTRY] == 0
    assert breakdown[BUCKET_CLOSED_MANUAL] == 1
    measurable = contract["outcome"]["measurable"]
    assert measurable["count"] == 1 and measurable["loss"] == 1
    assert measurable["win_rate_pct"] == 0.0


def test_pending_cancelled_is_cancelled_not_expired():
    cancelled = _rec([_ev("CREATED_PENDING", 1),
                      _ev("PENDING_CANCELLED", 3, {"mode": "MANUAL", "reason": "MANUAL_CLOSE"})])
    assert classify_record(cancelled) == BUCKET_CANCELLED
    contract = summarize_records([cancelled], scope={"kind": "analyst", "id": 1})
    assert contract["inputs"]["breakdown"][BUCKET_CANCELLED] == 1
    assert contract["inputs"]["breakdown"][BUCKET_EXPIRED_BEFORE_ENTRY] == 0
    assert contract["outcome"]["measurable"]["count"] == 0


def test_stop_and_profit_stop_reasons_are_closed_stop_not_manual():
    for reason in ("SL_HIT", "PROFIT_STOP_HIT"):
        rec = _rec([_ev("ACTIVATED", 1),
                    _ev("FINAL_CLOSE", 5, {"reason": reason, "mode": "AUTO"})],
                   pnl="-5.0", basis="LEGACY_LAST_EXIT")
        assert classify_record(rec) == BUCKET_CLOSED_STOP, reason
    # Trailing stop: SL_HIT after a partial target exit is still the stop bucket.
    trailing = _rec(
        [_ev("CREATED_ACTIVE", 1), _ev("TP1_HIT", 3),
         _ev("SL_UPDATED", 4, {"mode": "TRAILING"}),
         _ev("FINAL_CLOSE", 6, {"reason": "SL_HIT", "mode": "AUTO"})],
        activated_at=_T0, pnl="2.0", basis="LEGACY_LAST_EXIT",
    )
    assert classify_record(trailing) == BUCKET_CLOSED_STOP


def test_manual_close_stays_manual_and_all_targets_stays_targets():
    manual = _rec([_ev("ACTIVATED", 1), _ev("TP1_HIT", 3),
                   _ev("FINAL_CLOSE", 5, {"reason": "MANUAL_CLOSE", "mode": "MANUAL"})],
                  pnl="3.0", basis="LEGACY_LAST_EXIT")
    assert classify_record(manual) == BUCKET_CLOSED_MANUAL
    full = _rec([_ev("ACTIVATED", 1), _ev("TP1_HIT", 3), _ev("TP2_HIT", 4),
                 _ev("FINAL_CLOSE", 5, {"reason": "TP_HIT", "mode": "AUTO"})],
                pnl="8.0", basis="LEGACY_LAST_EXIT")
    assert classify_record(full) == BUCKET_CLOSED_TARGETS
    # An unreadable/missing reason is never invented into a stop close.
    unreadable = _rec([_ev("ACTIVATED", 1), _ev("FINAL_CLOSE", 5, {"mode": "AUTO"})],
                      pnl="1.0", basis="LEGACY_LAST_EXIT")
    assert classify_record(unreadable) == BUCKET_CLOSED_MANUAL


def test_no_activation_evidence_still_expires_before_entry():
    rec = _rec([_ev("CREATED_PENDING", 1),
                _ev("FINAL_CLOSE", 5, {"reason": "MANUAL_CLOSE", "mode": "MANUAL"})],
               pnl="-1.0", basis="LEGACY_LAST_EXIT")
    assert not has_activation_evidence(rec)
    assert classify_record(rec) == BUCKET_EXPIRED_BEFORE_ENTRY


def test_discovery_denominator_is_the_summary_contract(db_session):
    """One declared denominator: /find_analysts counts exactly the summary contract's
    measurable closed population - MARKET included, pre-activation cancel excluded."""
    from capitalguard.application.services.analyst_discovery_service import AnalystDiscoveryService
    from capitalguard.application.services.summary_contract import summarize_analyst
    from capitalguard.domain.entities import ExitStrategy, OrderType, RecommendationStatus, UserType
    from capitalguard.infrastructure.db.models import (
        AnalystProfile, Recommendation, RecommendationEvent,
    )
    from capitalguard.infrastructure.db.repository import UserRepository

    analyst = UserRepository(db_session).find_or_create(
        telegram_id=41919, user_type=UserType.ANALYST, first_name="Item19 Analyst")
    db_session.add(AnalystProfile(user_id=analyst.id, public_name="Item19", is_public=True))

    def _closed(entry, exit_price, events, activated_at=None):
        rec = Recommendation(
            analyst_id=analyst.id, asset="BTCUSDT", side="LONG", entry=Decimal(entry),
            stop_loss=Decimal("90"), targets=[{"price": "120", "close_percent": 100}],
            status=RecommendationStatus.CLOSED, order_type=OrderType.MARKET,
            exit_strategy=ExitStrategy.CLOSE_AT_FINAL_TP,
            exit_price=Decimal(exit_price) if exit_price is not None else None,
            activated_at=activated_at, is_shadow=False,
        )
        db_session.add(rec)
        db_session.flush()
        for event_type, data in events:
            db_session.add(RecommendationEvent(
                recommendation_id=rec.id, event_type=event_type, event_data=data))
        db_session.flush()
        return rec

    # Closed MARKET loss: CREATED_ACTIVE + activated_at, no ACTIVATED event.
    _closed(100, "99.88",
            [("CREATED_ACTIVE", {}),
             ("FINAL_CLOSE", {"reason": "MANUAL_CLOSE", "mode": "MANUAL", "price": 99.88})],
            activated_at=_T0)
    # Closed stop loss through the recorded FINAL_CLOSE reason.
    _closed(100, "95",
            [("ACTIVATED", {}),
             ("FINAL_CLOSE", {"reason": "SL_HIT", "mode": "AUTO", "price": 95})],
            activated_at=_T0)
    # Cancelled before activation: CLOSED status, no result, not in any denominator.
    _closed(100, None,
            [("CREATED_PENDING", {}),
             ("PENDING_CANCELLED", {"mode": "MANUAL", "reason": "MANUAL_CLOSE"})])
    db_session.expire_all()

    discovery = AnalystDiscoveryService(minimum_sample_size=1).get_analyst(db_session, analyst.id)
    contract = summarize_analyst(db_session, analyst.id)
    assert contract["outcome"]["measurable"]["count"] == 2
    assert contract["inputs"]["breakdown"][BUCKET_CANCELLED] == 1
    assert contract["inputs"]["breakdown"][BUCKET_CLOSED_STOP] == 1
    assert discovery["sample_size"] == contract["outcome"]["measurable"]["count"] == 2
    assert discovery["win_rate_pct"] == Decimal("0")
