"""PR A (owner directive 153857997): the single Core result contract for the simulation card and
for aggregated performance. Covers the accepted sample states: partial target then stop with a
positive net, open with a residual, never entered, unknown shares, invalid shares, measured
breakeven, declared-vs-measured kept separate, and the aggregation basis (breakeven is not a
loss, every ratio carries its denominator and scope, an empty scope is "no sample", never 0%).
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from capitalguard.application.services.performance_service import PerformanceService
from capitalguard.application.services.replay_measurement import Levels, claim_from_stated, measure
from capitalguard.domain.entities import UserType
from capitalguard.domain.result_contract import (
    aggregation_contract, classify_sign, may_label_net_after_costs, measurement_contract, ResultSign,
)
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum, WatchedChannel
from capitalguard.infrastructure.db.performance_repository import PerformanceRepository
from capitalguard.infrastructure.db.repository import UserRepository

T = datetime(2026, 12, 16, 11, 0, tzinfo=timezone.utc)


def ev(kind, minutes, price):
    return {"type": kind, "timestamp": T + timedelta(minutes=minutes), "price": price}


def test_partial_target_then_stop_positive_net_close_reason_separate_from_sign():
    # Half closed at TP1 (+10%), the remainder stopped at the entry price: net +5.00, close reason STOP.
    lv = Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.5")))
    m = measure(lv, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("SL", 9, "100")])
    c = m["result_contract"]
    assert m["status"] == "CLOSED_STOP" and m["pnl_pct"] == "5.00" and m["r_multiple"] == "0.50"
    assert c["value"] == "5.00" and c["unit"] == "PRICE_RETURN_PCT" and c["basis"] == "MEASURED"
    assert c["sign"] == "WIN" and c["close_reason"] == "STOP"  # the stop is the reason, not a verdict on the net
    assert c["availability"] == "MEASURED" and c["residual_pct"] == "0.00" and c["realized_pct"] == "100.00"
    assert c["r_multiple"] == {"value": "0.50", "unit": "R_MULTIPLE", "partial": False}
    assert c["denominator"] == 1 and c["scope"] == "SIMULATION"


def test_open_with_residual_declared_and_partial_r_flagged():
    lv = Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.5")))
    m = measure(lv, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])
    c = m["result_contract"]
    assert c["availability"] == "PARTIAL_REALIZED_ONLY" and "REALIZED_PART_ONLY" in c["notes"]
    assert c["realized_pct"] == "50.00" and c["residual_pct"] == "50.00"
    assert c["value"] == "5.00" and c["r_multiple"]["partial"] is True  # a partial R never poses as total
    assert c["close_reason"] == "OPEN"


def test_never_entered_is_no_result_not_zero():
    c = measure(Levels("LONG", D(100), D(90), (D(110),)), [])["result_contract"]
    assert c["availability"] == "NOT_ENTERED" and c["value"] is None and c["sign"] == "NONE"
    assert c["r_multiple"] is None and c["denominator"] == 0


def test_unknown_shares_no_total_return_and_no_r():
    lv = Levels("LONG", D(100), D(90), (D(110), D(120)))  # no stated close split
    m = measure(lv, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])
    c = m["result_contract"]
    assert m["pnl_pct"] is None and c["availability"] == "SHARES_UNKNOWN"
    assert c["value"] is None and c["r_multiple"] is None and c["sign"] == "NONE"


def test_invalid_shares_refused_not_smoothed():
    lv = Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.6")))  # sums to 110%
    m = measure(lv, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("TP2", 6, "120")])
    c = m["result_contract"]
    assert m["pnl_note"] == "SHARES_INVALID" and c["availability"] == "SHARES_INVALID" and c["value"] is None


def test_measured_breakeven_is_a_real_value_and_not_a_loss():
    lv = Levels("LONG", D(100), D(90), (D(110),))
    m = measure(lv, [ev("ACTIVATED", 0, "100"), ev("SL", 7, "100")])  # stopped at the entry price
    c = m["result_contract"]
    assert m["pnl_pct"] == "0.00" and c["value"] == "0.00"  # a measured 0 is a value, never "unavailable"
    assert c["sign"] == "BREAKEVEN" and c["availability"] == "MEASURED"
    assert classify_sign(D("0")) is ResultSign.BREAKEVEN and classify_sign(None) is ResultSign.NONE


def test_declared_and_measured_carried_without_premature_contradiction():
    lv = Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.5")))
    m = measure(lv, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("SL", 9, "100")])
    claim = claim_from_stated({"stated_result_pct": "2.5", "exit_price": "110"}, "90")
    c = measurement_contract(m, claim)
    assert c["basis"] == "MEASURED" and c["value"] == "5.00"
    assert c["declared"]["stated_pct"] == "2.50" and c["declared"]["basis"] == "DECLARED"
    assert c["declared"]["comparison"] is None  # not judged contradictory before one shared basis


def test_net_after_costs_label_only_when_costs_computed():
    assert may_label_net_after_costs(False) is False and may_label_net_after_costs(True) is True
    c = measure(Levels("LONG", D(100), D(90), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])["result_contract"]
    assert c["costs_included"] is False and c["net_after_costs_label_allowed"] is False


def _mk(s, uid, ref, pnl, basis, wc_id=None, asset="BTCUSDT"):
    s.add(UserTrade(user_id=uid, public_ref=ref, asset=asset, side="LONG", entry=D("100"), stop_loss=D("95"),
                    targets=[{"price": "110", "close_percent": 100}], status=UserTradeStatusEnum.CLOSED,
                    activated_at=datetime.now(timezone.utc), pnl_percentage=D(pnl), pnl_basis=basis,
                    watched_channel_id=wc_id))


def test_aggregation_breakeven_not_a_loss_and_contract_carries_unit_denominator_basis(db_session):
    u = UserRepository(db_session).find_or_create(telegram_id=9100131, user_type=UserType.TRADER, first_name="A")
    _mk(db_session, u.id, "PRA-1", "15.0000", "WEIGHTED_EXITS")
    _mk(db_session, u.id, "PRA-2", "0.0000", "WEIGHTED_EXITS")   # breakeven: its own outcome
    _mk(db_session, u.id, "PRA-3", "-11.0000", "EXITS_INCOMPLETE")
    db_session.flush()
    rep = PerformanceService(PerformanceRepository).get_trader_performance_report(db_session, u.id)
    assert (rep["winning_trades"], rep["losing_trades"], rep["breakeven_trades"]) == (1, 1, 1)
    assert rep["losing_trades"] == 1  # was total - winning = 2 before the fix: breakeven is not a loss
    c = rep["result_contract"]
    assert c["value"] == "4.00" and c["unit"] == "PRICE_RETURN_PCT" and c["denominator"] == 3
    assert c["scope"] == "PERSONAL_CLOSED_ACTIVATED" and c["not_capital_return"] is True
    assert c["kind"] == "SUM_OF_TRADE_PRICE_RETURNS" and c["availability"] == "MEASURED"
    assert c["counts"] == {"winning": 1, "losing": 1, "breakeven": 1}
    assert c["basis_mix"] == {"WEIGHTED_EXITS": 2, "LEGACY_LAST_EXIT": 0, "EXITS_INCOMPLETE": 1}
    assert c["win_rate_pct"] == {"value": "33.33", "numerator": 1, "denominator": 3}


def test_aggregation_empty_scope_is_no_sample_never_zero_percent(db_session):
    u = UserRepository(db_session).find_or_create(telegram_id=9100132, user_type=UserType.TRADER, first_name="E")
    rep = PerformanceService(PerformanceRepository).get_trader_performance_report(db_session, u.id)
    c = rep["result_contract"]
    assert c["availability"] == "NO_RESULT" and c["value"] is None and c["denominator"] == 0
    assert c["win_rate_pct"] == {"value": None, "numerator": 0, "denominator": 0}


def test_channel_scoped_report_uses_the_same_selection_and_declares_its_scope(db_session):
    u = UserRepository(db_session).find_or_create(telegram_id=9100133, user_type=UserType.TRADER, first_name="C")
    wc = WatchedChannel(user_id=u.id, telegram_channel_id=-100777, channel_title="Chan A", is_active=True)
    db_session.add(wc)
    db_session.flush()
    _mk(db_session, u.id, "PRA-4", "10.0000", "WEIGHTED_EXITS", wc_id=wc.id)
    _mk(db_session, u.id, "PRA-5", "20.0000", "WEIGHTED_EXITS")  # other rows stay out of the channel scope
    db_session.flush()
    rep = PerformanceService(PerformanceRepository).get_trader_performance_report(db_session, u.id, watched_channel_id=wc.id)
    assert rep["total_trades"] == 1 and rep["result_contract"]["denominator"] == 1
    assert rep["result_contract"]["scope"] == "PERSONAL_CLOSED_ACTIVATED_BY_CHANNEL"
    assert rep["result_contract"]["value"] == "10.00"


def test_same_asset_in_two_markets_stays_two_rows_no_silent_merge(db_session):
    u = UserRepository(db_session).find_or_create(telegram_id=9100134, user_type=UserType.TRADER, first_name="M")
    _mk(db_session, u.id, "PRA-6", "10.0000", "WEIGHTED_EXITS")
    _mk(db_session, u.id, "PRA-7", "-4.0000", "WEIGHTED_EXITS")  # same asset, another market's row: counted, never merged
    db_session.flush()
    rep = PerformanceService(PerformanceRepository).get_trader_performance_report(db_session, u.id)
    assert rep["total_trades"] == 2 and rep["result_contract"]["value"] == "6.00"


def test_aggregation_contract_empty_directly():
    c = aggregation_contract(scope="SIMULATION_BATCH", total=0, winning=0, losing=0, breakeven=0,
                             aggregate=D("0"), weighted=0, legacy=0, incomplete=0)
    assert c["availability"] == "NO_RESULT" and c["value"] is None and c["scope"] == "SIMULATION_BATCH"
