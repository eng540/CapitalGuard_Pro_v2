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
    assert c["r_multiple"] == {"value": "0.50", "value_exact": "0.5", "unit": "R_MULTIPLE", "partial": False}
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


# --- Reviewer-hold follow-ups on 6d283339: denominators, pre-rounding sign, invalid weights, consumers ---

def test_explicit_all_zero_shares_never_yield_a_measured_total_or_residual():
    lv = Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0"), D("0")))
    m = measure(lv, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("SL", 9, "90")])
    c = m["result_contract"]
    assert m["pnl_note"] == "SHARES_INVALID" and c["availability"] == "SHARES_INVALID"
    assert c["value"] is None and c["residual_pct"] is None and c["r_multiple"] is None


def test_over_limit_shares_refused_and_residual_never_out_of_range():
    lv = Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.6"), D("0.6")))
    m = measure(lv, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("TP2", 6, "120")])
    c = m["result_contract"]
    assert c["availability"] == "SHARES_INVALID" and c["value"] is None and c["residual_pct"] is None


def test_true_tiny_positive_is_not_rounded_into_breakeven():
    lv = Levels("LONG", D("10000"), D("9000"), (D("10000.4"),))
    m = measure(lv, [ev("ACTIVATED", 0, "10000"), ev("TP1", 5, "10000.4")])
    c = m["result_contract"]
    assert c["value"] == "0.00" and c["value_exact"] == "0.004"  # display rounds, the contract keeps the truth
    assert c["sign"] == "WIN" and classify_sign(D("0.004")) is ResultSign.WIN


def test_aggregate_sign_decided_before_display_rounding():
    c = aggregation_contract(scope="S", total=1, winning=0, losing=1, breakeven=0,
                             aggregate=D("-0.004"), weighted=1, legacy=0, incomplete=0)
    assert c["value"] == "-0.00" and c["value_exact"] == "-0.004" and c["sign"] == "LOSS"


def test_market_context_flows_into_the_contract():
    lv = Levels("LONG", D(100), D(90), (D(110),), market="Spot", market_basis="WRITTEN")
    m = measure(lv, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])
    c = m["result_contract"]
    assert c["market"] == "Spot" and c["market_basis"] == "WRITTEN"
    m2 = measure(Levels("LONG", D(100), D(90), (D(110),)), [])
    assert m2["result_contract"]["market"] is None and m2["result_contract"]["market_basis"] is None


def test_batch_contract_excludes_unavailable_from_the_denominator_with_reason_counts():
    from capitalguard.domain.result_contract import batch_contract
    win = measure(Levels("LONG", D(100), D(90), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])["result_contract"]
    loss = measure(Levels("LONG", D(100), D(90), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("SL", 5, "90")])["result_contract"]
    part = measure(Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.5"))), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])["result_contract"]
    unentered = measure(Levels("LONG", D(100), D(90), (D(110),)), [])["result_contract"]
    unknown = measure(Levels("LONG", D(100), D(90), (D(110), D(120))), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])["result_contract"]
    b = batch_contract([win, loss, part, unentered, unknown], scope="SIMULATION_BATCH")
    assert b["denominator"] == 2 and b["measured_count"] == 2 and b["value"] == "0.00" and b["sign"] == "BREAKEVEN"
    assert b["partial_count"] == 1 and b["partials"][0]["residual_pct"] == "50.00"  # declared, never in the total
    assert b["excluded"] == {"NOT_ENTERED": 1, "SHARES_UNKNOWN": 1}
    assert b["total_input_count"] == 5 == b["measured_count"] + b["partial_count"] + sum(b["excluded"].values())
    assert batch_contract([unentered], scope="S")["availability"] == "NO_RESULT"


def test_unavailable_closed_rows_are_excluded_from_the_denominator_and_counted(db_session):
    u = UserRepository(db_session).find_or_create(telegram_id=9100135, user_type=UserType.TRADER, first_name="U")
    _mk(db_session, u.id, "PRA-8", "10.0000", "WEIGHTED_EXITS")
    db_session.add(UserTrade(user_id=u.id, public_ref="PRA-9", asset="ETHUSDT", side="LONG", entry=D("100"),
                             stop_loss=D("95"), targets=[{"price": "110", "close_percent": 100}],
                             status=UserTradeStatusEnum.CLOSED, activated_at=datetime.now(timezone.utc),
                             pnl_percentage=None, pnl_basis=None))
    db_session.flush()
    rep = PerformanceService(PerformanceRepository).get_trader_performance_report(db_session, u.id)
    c = rep["result_contract"]
    assert rep["total_trades"] == 1 and c["denominator"] == 1 and c["measured_count"] == 1
    assert c["excluded"] == {"NO_RESULT": 1} and rep["unavailable_trades"] == 1


def test_actual_card_consumer_now_consumes_the_contract():
    # Stage A kept the contract additive (card output unchanged by the key). Stage B rewires the
    # card to the contract, so that invariant is intentionally retired here; the card must render
    # the contract's value and basis, and a contract-less dict falls back to the same legacy math.
    from capitalguard.interfaces.telegram.measurement_card import measurement_card
    m = measure(Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.5"))),
                [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("SL", 9, "95")])
    c = m["result_contract"]
    text = measurement_card(m)
    assert c["value"] in text and "المقام: توصية واحدة بنتيجة مقاسة" in text  # consumes the Core contract, no separate UI math


# --- Second reviewer-hold follow-ups: unavailable denominator, risk category, valid-value batch, in-bounds residual ---

def test_unavailable_individual_results_have_no_measured_denominator():
    unknown = measure(Levels("LONG", D(100), D(90), (D(110), D(120))), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])["result_contract"]
    invalid = measure(Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.6"))),
                      [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("TP2", 6, "120")])["result_contract"]
    unentered = measure(Levels("LONG", D(100), D(90), (D(110),)), [])["result_contract"]
    assert unknown["denominator"] == 0 and invalid["denominator"] == 0 and unentered["denominator"] == 0
    measured = measure(Levels("LONG", D(100), D(90), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])["result_contract"]
    assert measured["denominator"] == 1


def test_uncalculable_risk_is_its_own_category_not_unknown_shares():
    lv = Levels("LONG", D(100), D(100), (D(110),))  # entry == stop: no risk basis
    m = measure(lv, [ev("ACTIVATED", 0, "100"), ev("SL", 5, "100")])
    c = m["result_contract"]
    assert m["pnl_note"] == "NO_RISK_BASIS" and c["availability"] == "RISK_UNCALCULABLE"
    assert c["value"] is None and c["r_multiple"] is None and c["denominator"] == 0


def test_batch_excludes_a_measured_record_with_an_invalid_value_never_coercing_zero():
    from capitalguard.domain.result_contract import batch_contract
    good = measure(Levels("LONG", D(100), D(90), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])["result_contract"]
    bad = {"availability": "MEASURED", "value": "abc", "value_exact": "abc"}
    nonfinite = {"availability": "MEASURED", "value": "Infinity", "value_exact": "Infinity"}
    nullval = {"availability": "MEASURED", "value": None, "value_exact": None}
    b = batch_contract([good, bad, nonfinite, nullval], scope="SIMULATION_BATCH")
    assert b["denominator"] == 1 and b["measured_count"] == 1 and b["value"] == "10.00"
    assert b["excluded"] == {"INVALID_VALUE": 3} and b["total_input_count"] == 4


def test_contradictory_weights_rejected_pnl_r_and_remainder_reconcile():
    # Over-100% totals are contradictory: refused, never normalized after the fact.
    for shares in ((D("0.6"), D("0.401"), D("0")), (D("0.5"), D("0.5009"))):
        lv = Levels("LONG", D(100), D(90), (D(110), D(120), D(130)) if len(shares) == 3 else (D(110), D(120)), tuple(shares))
        m = measure(lv, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("TP2", 6, "120")])
        c = m["result_contract"]
        assert m["pnl_note"] == "SHARES_INVALID" and c["availability"] == "SHARES_INVALID"
        assert c["value"] is None and c["r_multiple"] is None and c["residual_pct"] is None
    # a per-leg share above 100% is refused outright
    leg = measure(Levels("LONG", D(100), D(90), (D(110),), (D("1.0009"),)),
                  [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])["result_contract"]
    assert leg["availability"] == "SHARES_INVALID" and leg["value"] is None
    # Under-100% source dust within tolerance is measured; the unaccounted remainder stays visible,
    # and the same weights feed the legs, the percentage and the residual (calculation == presentation).
    m = measure(Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.4995"), D("0.5"))),
                [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("TP2", 6, "120")])
    c = m["result_contract"]
    assert c["value_exact"] == "14.995" and c["value"] == "15.00" and c["r_multiple"]["value_exact"] == "1.4995"
    assert c["realized_pct"] == "99.95" and c["residual_pct"] == "0.00"  # 0.05% dust never hidden
    assert c["unallocated_pct"] == "0.05" and c["complete"] is False  # exposed, and it does not count as complete
    # OPEN replay with the full 100% already realized at targets: economically complete (0% left at TP3),
    # measured in full, R not partial; the replay state stays OPEN - no close event is invented.
    m = measure(Levels("LONG", D(100), D(90), (D(110), D(120), D(130)), (D("0.5"), D("0.5"), D("0"))),
                [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("TP2", 6, "120")])
    c = m["result_contract"]
    assert m["status"] == "OPEN" and c["close_reason"] == "OPEN"
    assert c["availability"] == "MEASURED" and "OPEN_FULLY_REALIZED" in c["notes"]
    assert c["complete"] is True and c["realized_pct"] == "100.00" and c["residual_pct"] == "0.00"
    assert c["value_exact"] == "15" and c["r_multiple"]["partial"] is False
    # OPEN partial: realized + residual always reconcile to the whole position.
    m = measure(Levels("LONG", D(100), D(90), (D(110), D(120), D(130)), (D("0.3995"), D("0.3"), D("0.3"))),
                [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])
    c = m["result_contract"]
    assert c["realized_pct"] == "39.95" and c["residual_pct"] == "60.05"
    assert D(c["realized_pct"]) + D(c["residual_pct"]) == D("100.00")


# --- Third reviewer-hold follow-ups: invalid != unknown at the attach boundary, real series provenance ---

def test_attach_boundary_keeps_invalid_shares_distinct_from_unknown():
    from types import SimpleNamespace
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService as F
    events = [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("SL", 9, "90")]
    bad_split = SimpleNamespace(side="LONG", entry=100, stop_loss=90,
                                targets=[{"price": 110, "close_percent": 30}, {"price": 120, "close_percent": 30}])
    item = {}
    F._attach_measurement(item, bad_split, events, {}, "COMPLETED", T)
    assert item["measurement"]["pnl_pct"] is None
    assert item["measurement"]["result_contract"]["availability"] == "SHARES_INVALID"  # stated but contradictory
    no_split = SimpleNamespace(side="LONG", entry=100, stop_loss=90, targets=[{"price": 110}, {"price": 120}])
    item = {}
    F._attach_measurement(item, no_split, events, {}, "COMPLETED", T)
    assert item["measurement"]["result_contract"]["availability"] == "SHARES_UNKNOWN"  # never stated


def test_attach_carries_actual_series_provenance_or_explicit_missing():
    from types import SimpleNamespace
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService as F
    events = [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")]
    stated = SimpleNamespace(side="LONG", entry=100, stop_loss=90, market="FUTURES",
                             targets=[{"price": 110, "close_percent": 100}])
    item = {}
    F._attach_measurement(item, stated, events, {}, "COMPLETED", T)
    assert item["measurement"]["result_contract"]["market"] == "FUTURES"
    assert item["measurement"]["result_contract"]["market_basis"] == "WRITTEN"
    assumed = SimpleNamespace(side="LONG", entry=100, stop_loss=90, market=None,
                              targets=[{"price": 110, "close_percent": 100}])
    replay = {"assumed_market": "SPOT", "market_assumed": True, "market_fallback": True}
    item = {}
    F._attach_measurement(item, assumed, events, replay, "COMPLETED", T)
    c = item["measurement"]["result_contract"]
    assert c["market"] == "SPOT" and c["market_basis"] == "ASSUMED" and "SERIES_FALLBACK_SPOT" in c["notes"]
    item = {}
    F._attach_measurement(item, assumed, events, {}, "COMPLETED", T)
    c = item["measurement"]["result_contract"]
    assert c["market"] is None and c["market_basis"] is None  # explicit missing provenance, never a guess


# --- Fourth reviewer-hold: one matrix over allocation, zero/missing/malformed, completeness, R, aggregate eligibility ---

def test_allocation_matrix_completeness_and_aggregate_eligibility():
    from capitalguard.domain.result_contract import batch_contract
    E = [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("TP2", 6, "120")]

    def contract(targets, shares, events=E, cls=Levels):
        return measure(cls("LONG", D(100), D(90), tuple(D(t) for t in targets),
                         tuple(D(s) for s in shares) if shares is not None else None), events)["result_contract"]

    exact = contract([110, 120], ["0.5", "0.5"])                                   # exact 100%
    assert (exact["availability"], exact["complete"]) == ("MEASURED", True) and exact["unallocated_pct"] == "0.00"
    under = contract([110, 120], ["0.4995", "0.5"])                                # 99.95%: measured, exposed, not complete
    assert (under["availability"], under["complete"], under["unallocated_pct"]) == ("MEASURED", False, "0.05")
    over = contract([110, 120], ["0.5", "0.5009"])                                 # over 100%: rejected
    assert over["availability"] == "SHARES_INVALID" and over["value"] is None
    zero = contract([110, 120], ["0", "0"])                                        # explicit all-zero: refused
    assert zero["availability"] == "SHARES_INVALID"
    missing = contract([110, 120], None)                                           # never stated: unknown, no value
    assert missing["availability"] == "SHARES_UNKNOWN" and missing["value"] is None
    open_full = contract([110, 120, 130], ["0.5", "0.5", "0"])                     # OPEN, 100% settled: complete, R total
    assert open_full["availability"] == "MEASURED" and open_full["complete"] is True and open_full["r_multiple"]["partial"] is False
    open_part = measure(Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.5"))),
                        [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])["result_contract"]  # OPEN, funded remainder
    assert open_part["availability"] == "PARTIAL_REALIZED_ONLY" and open_part["complete"] is False
    assert open_part["r_multiple"]["partial"] is True and open_part["residual_pct"] == "50.00"
    stop_filled = measure(Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.5"))),
                          [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("SL", 9, "90")])["result_contract"]
    assert stop_filled["complete"] is True and stop_filled["unallocated_pct"] == "0.00"  # stop top-up accounts the rest

    b = batch_contract([exact, under, open_full, open_part, stop_filled], scope="SIMULATION_BATCH")
    assert b["measured_count"] == 3 and b["denominator"] == 3                       # exact + open_full + stop_filled
    assert b["excluded"] == {"INCOMPLETE_ALLOCATION": 1} and b["incomplete"][0]["unallocated_pct"] == "0.05"
    assert b["partial_count"] == 1 and b["partials"][0]["residual_pct"] == "50.00"
    assert b["total_input_count"] == 5 == b["measured_count"] + b["partial_count"] + sum(b["excluded"].values())


def test_explicit_zero_price_is_malformed_named_result_not_missing_not_crash():
    c = measure(Levels("LONG", D(100), D(90), (D(110),)),
                [{"type": "ACTIVATED", "timestamp": T, "price": "0"}, ev("TP1", 5, "110")])["result_contract"]
    assert c["availability"] == "INVALID_VALUE" and c["value"] is None and c["denominator"] == 0
    missing_price = measure(Levels("LONG", D(100), D(90), (D(110),)),
                            [{"type": "ACTIVATED", "timestamp": T, "price": None}, ev("TP1", 5, "110")])
    assert missing_price["result_contract"]["availability"] == "MEASURED"  # missing event price -> planned entry, not malformed


def test_malformed_share_is_named_invalid_not_an_omission():
    from types import SimpleNamespace
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService as F
    sig = SimpleNamespace(side="LONG", entry=100, stop_loss=90, market=None,
                          targets=[{"price": 110, "close_percent": "abc"}, {"price": 120, "close_percent": 50}])
    item = {}
    F._attach_measurement(item, sig, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")], {}, "COMPLETED", T)
    assert "measurement" in item and item["measurement"]["result_contract"]["availability"] == "SHARES_INVALID"


# --- Fifth reviewer-hold: pre-rounding completeness, invalid explicit exit prices, full boundary matrix ---

def test_sub_rounding_residual_is_not_complete_and_r_stays_partial():
    from capitalguard.domain.result_contract import batch_contract
    m = measure(Levels("LONG", D(100), D(90), (D(110),), (D("0.99996"),)),
                [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])
    c = m["result_contract"]
    assert c["realized_pct"] == "100.00" and c["realized_exact"] == "99.996"  # display rounds, truth is kept
    assert c["complete"] is False and c["unallocated_exact"] == "0.004" and c["unallocated_pct"] == "0.00"
    assert c["r_multiple"]["partial"] is True
    b = batch_contract([c], scope="SIMULATION_BATCH")
    assert b["measured_count"] == 0 and b["excluded"] == {"INCOMPLETE_ALLOCATION": 1}  # never enters a complete total


def test_explicit_invalid_exit_prices_are_unavailable_never_measured():
    base = [ev("ACTIVATED", 0, "100")]
    for bad in ("0", "-5", "Infinity", "-Infinity", "NaN"):
        c = measure(Levels("LONG", D(100), D(90), (D(110),)), base + [ev("TP1", 5, bad)])["result_contract"]
        assert c["availability"] == "INVALID_VALUE" and c["value"] is None, bad
        c = measure(Levels("LONG", D(100), D(90), (D(110),)), base + [ev("SL", 5, bad)])["result_contract"]
        assert c["availability"] == "INVALID_VALUE" and c["value"] is None, bad


def test_entry_and_exit_boundary_matrix_missing_fallback_vs_malformed():
    L = lambda: Levels("LONG", D(100), D(90), (D(110),))
    # missing exit price: legitimate named fallback to the planned level, still measured
    c = measure(L(), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, None)])["result_contract"]
    assert c["availability"] == "MEASURED" and c["value"] == "10.00"
    # supplied but unparseable entry or exit: malformed, INVALID_VALUE, never measured
    c = measure(L(), [ev("ACTIVATED", 0, "abc"), ev("TP1", 5, "110")])["result_contract"]
    assert c["availability"] == "INVALID_VALUE" and c["value"] is None
    c = measure(L(), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "abc")])["result_contract"]
    assert c["availability"] == "INVALID_VALUE" and c["value"] is None
    # explicit zero / negative / non-finite entry: malformed, never a measured value
    for bad in ("0", "-100", "Infinity"):
        c = measure(L(), [ev("ACTIVATED", 0, bad), ev("TP1", 5, "110")])["result_contract"]
        assert c["availability"] == "INVALID_VALUE" and c["value"] is None, bad
    # no signed-to-zero conversion: a tiny negative result keeps its sign
    c = measure(Levels("LONG", D("10000"), D("9000"), (D("11000"),)), [ev("ACTIVATED", 0, "10000"), ev("SL", 5, "9999.6")])["result_contract"]
    assert c["value"] == "-0.00" and c["value_exact"] == "-0.004" and c["sign"] == "LOSS"


def test_invalid_exit_price_at_the_actual_attach_consumer():
    from types import SimpleNamespace
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService as F
    sig = SimpleNamespace(side="LONG", entry=100, stop_loss=90, market=None,
                          targets=[{"price": 110, "close_percent": 100}])
    item = {}
    F._attach_measurement(item, sig, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "0")], {}, "COMPLETED", T)
    c = item["measurement"]["result_contract"]
    assert c["availability"] == "INVALID_VALUE" and c["value"] is None and c["denominator"] == 0
    item = {}
    F._attach_measurement(item, sig, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "abc")], {}, "COMPLETED", T)
    assert item["measurement"]["result_contract"]["availability"] == "INVALID_VALUE"
    item = {}
    F._attach_measurement(item, sig, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, None)], {}, "COMPLETED", T)
    assert item["measurement"]["result_contract"]["availability"] == "MEASURED"  # absent price: planned fallback


# --- Sixth reviewer-hold: only accepted price events are validated; planned fallback is tagged ---

def test_discarded_malformed_events_never_poison_a_valid_result():
    lv = Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.5")))
    events = [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"),
              ev("TP1", 6, "0"),                    # duplicate TP1 with a malformed price: discarded by the engine
              ev("TP2", 7, "120"), ev("SL", 9, "abc")]  # after-close SL with a malformed price: discarded too
    m = measure(lv, events)
    c = m["result_contract"]
    assert m["status"] == "CLOSED_TARGETS" and c["availability"] == "MEASURED" and c["value"] == "15.00"
    assert m["after_close_events"] == ["SL"]


def test_accepted_event_with_malformed_price_is_still_invalid():
    c = measure(Levels("LONG", D(100), D(90), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "abc")])["result_contract"]
    assert c["availability"] == "INVALID_VALUE" and c["value"] is None


def test_planned_fallback_is_tagged_not_presented_as_observed():
    m = measure(Levels("LONG", D(100), D(90), (D(110),)),
                [{"type": "ACTIVATED", "timestamp": T, "price": None}, ev("TP1", 5, None)])
    c = m["result_contract"]
    assert c["availability"] == "MEASURED" and c["value"] == "10.00"
    assert m["planned_price_fallback"] == ["ENTRY", "TP1"]
    assert all(t.get("planned") for t in m["timeline"])
    assert any(n.startswith("PLANNED_PRICE_FALLBACK:ENTRY,TP1") for n in c["notes"])
    observed = measure(Levels("LONG", D(100), D(90), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])
    assert observed["planned_price_fallback"] == [] and observed["result_contract"]["notes"] == []


def test_discarded_malformed_at_actual_attach_consumer():
    from types import SimpleNamespace
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService as F
    sig = SimpleNamespace(side="LONG", entry=100, stop_loss=90, market=None,
                          targets=[{"price": 110, "close_percent": 100}])
    item = {}
    F._attach_measurement(item, sig, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("TP1", 6, "0")], {}, "COMPLETED", T)
    assert item["measurement"]["result_contract"]["availability"] == "MEASURED"


# --- Owner 154438103: explicit discarded-vs-accepted malformed-price matrix, engine and actual consumer ---

def test_owner_matrix_discarded_vs_accepted_malformed_prices():
    from types import SimpleNamespace
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService as F
    lv = Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.5")))
    sig = SimpleNamespace(side="LONG", entry=100, stop_loss=90, market=None,
                          targets=[{"price": 110, "close_percent": 50}, {"price": 120, "close_percent": 50}])

    clean = [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("TP2", 7, "120")]
    base = measure(lv, clean)["result_contract"]
    # discarded duplicates / after-close events with malformed prices: same value, same contract
    dirty = measure(lv, clean + [ev("TP1", 6, "0"), ev("TP2", 8, "abc"), ev("SL", 9, "0")])["result_contract"]
    assert dirty["value"] == base["value"] == "15.00" and dirty["availability"] == "MEASURED"
    assert dirty["value_exact"] == base["value_exact"] and dirty["denominator"] == base["denominator"] == 1
    # malformed on the ACCEPTED entry: INVALID_VALUE, no value, denominator 0
    bad_entry = measure(lv, [ev("ACTIVATED", 0, "abc"), ev("TP1", 5, "110"), ev("TP2", 7, "120")])["result_contract"]
    assert bad_entry["availability"] == "INVALID_VALUE" and bad_entry["value"] is None and bad_entry["denominator"] == 0
    # malformed on an ACCEPTED exit: INVALID_VALUE, no value, denominator 0
    bad_exit = measure(lv, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("TP2", 7, "abc")])["result_contract"]
    assert bad_exit["availability"] == "INVALID_VALUE" and bad_exit["value"] is None and bad_exit["denominator"] == 0
    # the engine has NO pre-entry discard rule: a malformed TP before activation is an accepted event
    pre_entry = measure(lv, [ev("TP1", -5, "abc"), ev("ACTIVATED", 0, "100"), ev("TP2", 7, "120")])["result_contract"]
    assert pre_entry["availability"] == "INVALID_VALUE" and pre_entry["value"] is None
    # the same cases at the actual historical consumer
    item = {}
    F._attach_measurement(item, sig, clean + [ev("TP1", 6, "0")], {}, "COMPLETED", T)
    assert item["measurement"]["result_contract"]["availability"] == "MEASURED"
    assert item["measurement"]["result_contract"]["value"] == base["value"]
    item = {}
    F._attach_measurement(item, sig, [ev("ACTIVATED", 0, "abc"), ev("TP1", 5, "110")], {}, "COMPLETED", T)
    assert item["measurement"]["result_contract"]["availability"] == "INVALID_VALUE"
    assert item["measurement"]["result_contract"]["denominator"] == 0
    # consumer-visible planned fallback marker at the attach consumer
    item = {}
    F._attach_measurement(item, sig, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, None), ev("TP2", 7, "120")], {}, "COMPLETED", T)
    m = item["measurement"]
    assert m["planned_price_fallback"] == ["TP1"] and m["timeline"][1].get("planned") is True
    assert any(n.startswith("PLANNED_PRICE_FALLBACK:TP1") for n in m["result_contract"]["notes"])


# --- Owner 154488243: a malformed accepted leg is never tagged as planned fallback ---

def test_malformed_accepted_legs_carry_no_fallback_price_and_no_planned_marker():
    from types import SimpleNamespace
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService as F
    for bad in ("abc", "0", "-5", "Infinity", "NaN"):
        m = measure(Levels("LONG", D(100), D(90), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, bad)])
        c = m["result_contract"]
        assert c["availability"] == "INVALID_VALUE" and c["value"] is None and c["denominator"] == 0, bad
        assert m["planned_price_fallback"] == [] and all("PLANNED_PRICE_FALLBACK" not in n for n in c["notes"]), bad
        tp_line = [t for t in m["timeline"] if t["event"] == "TP1"][0]
        assert tp_line["price"] is None and tp_line["planned"] is False, bad
        m = measure(Levels("LONG", D(100), D(90), (D(110),)), [ev("ACTIVATED", 0, bad), ev("TP1", 5, "110")])
        c = m["result_contract"]
        assert c["availability"] == "INVALID_VALUE" and m["planned_price_fallback"] == [], bad
        assert m["timeline"][0]["price"] is None and m["timeline"][0]["planned"] is False, bad
        assert all("PLANNED_PRICE_FALLBACK" not in n for n in c["notes"]), bad
        sig = SimpleNamespace(side="LONG", entry=100, stop_loss=90, market=None,
                              targets=[{"price": 110, "close_percent": 100}])
        item = {}
        F._attach_measurement(item, sig, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, bad)], {}, "COMPLETED", T)
        c = item["measurement"]["result_contract"]
        assert c["availability"] == "INVALID_VALUE" and item["measurement"]["planned_price_fallback"] == [], bad
    # the absent case keeps its positive marker
    m = measure(Levels("LONG", D(100), D(90), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, None)])
    assert m["planned_price_fallback"] == ["TP1"] and m["timeline"][1]["planned"] is True


# --- Reviewer precedence: INVALID_PRICE is primary; secondary reasons preserved; SL on both surfaces ---

def test_invalid_price_is_primary_over_shares_and_risk_reasons():
    # malformed accepted price + contradictory shares: INVALID_VALUE primary, SHARES_INVALID preserved
    m = measure(Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.6"))),
                [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "abc")])
    c = m["result_contract"]
    assert m["pnl_note"] == "INVALID_PRICE" and m["pnl_note_secondary"] == ["SHARES_INVALID"]
    assert c["availability"] == "INVALID_VALUE" and c["denominator"] == 0 and "SECONDARY:SHARES_INVALID" in c["notes"]
    # malformed accepted price + entry == stop: INVALID_VALUE primary, NO_RISK_BASIS preserved
    m = measure(Levels("LONG", D(100), D(100), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("SL", 5, "0")])
    c = m["result_contract"]
    assert m["pnl_note"] == "INVALID_PRICE" and m["pnl_note_secondary"] == ["NO_RISK_BASIS"]
    assert c["availability"] == "INVALID_VALUE" and "SECONDARY:NO_RISK_BASIS" in c["notes"]
    # malformed accepted exit + never-stated multi-target shares: SHARES_UNKNOWN preserved
    m = measure(Levels("LONG", D(100), D(90), (D(110), D(120))), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "0")])
    c = m["result_contract"]
    assert c["availability"] == "INVALID_VALUE" and "SECONDARY:SHARES_UNKNOWN" in c["notes"]
    # single target: the engine's whole-position fill resolved the allocation, so SHARES_UNKNOWN is never claimed
    m = measure(Levels("LONG", D(100), D(90), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "abc")])
    assert "pnl_note_secondary" not in m and "SECONDARY:SHARES_UNKNOWN" not in m["result_contract"]["notes"]
    # two simultaneous secondary causes, deterministic order: unknown shares, then uncalculable risk
    m = measure(Levels("LONG", D(100), D(100), (D(110), D(120))), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "0")])
    assert m["pnl_note_secondary"] == ["SHARES_UNKNOWN", "NO_RISK_BASIS"]
    assert m["result_contract"]["notes"].count("SECONDARY:SHARES_UNKNOWN") == 1 and "SECONDARY:NO_RISK_BASIS" in m["result_contract"]["notes"]
    # no malformed price: the other reasons keep their own names
    assert measure(Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.6"))),
                   [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])["result_contract"]["availability"] == "SHARES_INVALID"
    assert measure(Levels("LONG", D(100), D(100), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("SL", 5, "100")])["result_contract"]["availability"] == "RISK_UNCALCULABLE"


def test_malformed_accepted_sl_marker_matrix_at_engine_and_attach():
    from types import SimpleNamespace
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService as F
    sig = SimpleNamespace(side="LONG", entry=100, stop_loss=90, market=None,
                          targets=[{"price": 110, "close_percent": 100}])
    for bad in ("abc", "0", "-5", "Infinity"):
        m = measure(Levels("LONG", D(100), D(90), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("SL", 5, bad)])
        c = m["result_contract"]
        assert c["availability"] == "INVALID_VALUE" and c["value"] is None and c["denominator"] == 0, bad
        assert m["planned_price_fallback"] == [] and m["timeline"][1]["price"] is None and m["timeline"][1]["planned"] is False, bad
        assert all("PLANNED_PRICE_FALLBACK" not in n for n in c["notes"]), bad
        item = {}
        F._attach_measurement(item, sig, [ev("ACTIVATED", 0, "100"), ev("SL", 5, bad)], {}, "COMPLETED", T)
        c = item["measurement"]["result_contract"]
        assert c["availability"] == "INVALID_VALUE" and c["denominator"] == 0, bad
        assert item["measurement"]["planned_price_fallback"] == [], bad
    # absent SL price keeps the positive marker on both surfaces
    m = measure(Levels("LONG", D(100), D(90), (D(110),)), [ev("ACTIVATED", 0, "100"), ev("SL", 5, None)])
    assert m["planned_price_fallback"] == ["SL"] and m["timeline"][1]["planned"] is True
    assert m["result_contract"]["availability"] == "MEASURED" and m["result_contract"]["value"] == "-10.00"


def test_secondary_causes_at_the_actual_attach_consumer_and_absent_sl_control():
    from types import SimpleNamespace
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService as F
    unknown = SimpleNamespace(side="LONG", entry=100, stop_loss=90, market=None,
                              targets=[{"price": 110}, {"price": 120}])
    item = {}
    F._attach_measurement(item, unknown, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "abc")], {}, "COMPLETED", T)
    c = item["measurement"]["result_contract"]
    assert c["availability"] == "INVALID_VALUE" and "SECONDARY:SHARES_UNKNOWN" in c["notes"]
    stated = SimpleNamespace(side="LONG", entry=100, stop_loss=90, market=None,
                             targets=[{"price": 110, "close_percent": 100}])
    item = {}
    F._attach_measurement(item, stated, [ev("ACTIVATED", 0, "100"), ev("SL", 5, None)], {}, "COMPLETED", T)
    c = item["measurement"]["result_contract"]
    assert c["availability"] == "MEASURED" and c["value"] == "-10.00"
    assert item["measurement"]["planned_price_fallback"] == ["SL"] and item["measurement"]["timeline"][1]["planned"] is True
