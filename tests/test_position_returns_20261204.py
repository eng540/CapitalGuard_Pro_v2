from decimal import Decimal as D
from capitalguard.application.services.position_returns import position_result as pr, LEGACY, WEIGHTED, INCOMPLETE


def test_half_at_110_half_at_90_is_zero_weighted_but_last_exit_is_minus_ten():
    r = pr(100, "LONG", [{"price": 110, "pct": 50}, {"price": 90, "pct": 50}])
    assert r["basis"] == WEIGHTED and r["weighted_price_return_pct"] == D(0) and r["last_exit_price_return_pct"] == D(-10)


def test_short_and_margin_are_separate_from_price():
    r = pr(100, "SHORT", [{"price": 90, "pct": 100}], leverage=10)
    assert r["weighted_price_return_pct"] == D(10) and r["weighted_margin_return_pct"] == D(100)


def test_no_exits_is_legacy_and_bad_exits_are_incomplete_never_guessed():
    assert pr(100, "LONG", None)["basis"] == LEGACY
    assert pr(100, "LONG", [{"price": 110, "pct": 70}, {"price": 90, "pct": 50}])["basis"] == INCOMPLETE
    assert pr(100, "LONG", [{"price": 0, "pct": 50}])["basis"] == INCOMPLETE


def test_partial_close_leaves_open_share_unvalued():
    r = pr(100, "LONG", [{"price": 110, "pct": 40}])
    # F-19: incomplete exits are unresolved outside the denominator; last exit labeled separately.
    assert r["open_pct"] == D(60) and r["basis"] == INCOMPLETE
    assert r["weighted_price_return_pct"] is None and r["denominator_eligible"] is False
    assert r["last_exit_price_return_pct"] == D(10)


def test_exits_ledger_open_pct_partial_is_exact_ledger_not_weighted_result():
    from capitalguard.application.services.position_returns import exits_ledger_open_pct
    # Running ledger: partial exits validate/advance lifecycle writers even
    # though the official result stays INCOMPLETE (Stage B regression).
    assert exits_ledger_open_pct(pr(100, "LONG", [{"price": 110, "pct": 40}])) == D(60)
    assert exits_ledger_open_pct(pr(100, "LONG", [{"price": 110, "pct": 100}])) == D(0)
    # Malformed / over-100 ledgers are not trustworthy at all.
    assert exits_ledger_open_pct(pr(100, "LONG", [{"price": 0, "pct": 50}])) is None
    assert exits_ledger_open_pct(pr(100, "LONG", [{"price": 110, "pct": 70},
                                                   {"price": 90, "pct": 50}])) is None
    assert exits_ledger_open_pct(pr(100, "LONG", None)) is None


def test_audit_acceptance_test_01_is_15_and_test_02_is_minus_half():
    # CapitalGuard-review-appendix-20261203.md: test_01 LONG TP1=110 then TP2=120 at 50/50 -> 15% (old last-exit: 20)
    r1 = pr(100, "LONG", [{"price": 110, "pct": 50}, {"price": 120, "pct": 50}])
    assert r1["weighted_price_return_pct"] == D(15) and r1["last_exit_price_return_pct"] == D(20)
    # test_02 SHORT TP1=90 at 50%, then SL filled at 111 -> 0.5*10 + 0.5*(-11) = -0.5 (old last-exit: -11)
    r2 = pr(100, "SHORT", [{"price": 90, "pct": 50}, {"price": 111, "pct": 50}])
    assert r2["weighted_price_return_pct"] == D("-0.5") and r2["last_exit_price_return_pct"] == D(-11)


def test_single_exit_without_partials_equals_current_behaviour():
    r = pr(100, "LONG", [{"price": 105, "pct": 100}])
    assert r["weighted_price_return_pct"] == r["last_exit_price_return_pct"] == D(5)


from types import SimpleNamespace as NS
from capitalguard.application.services.position_returns import close_fields


def ev(t, price, amount, i):
    return NS(event_type=t, event_data={"price": str(price), "amount": amount}, event_timestamp=None, id=i)


def test_close_fields_test_01_from_recorded_events():
    f = close_fields(D(100), "LONG", [ev("TP1_HIT", 110, 50, 1)], D(120), D(50))
    assert f["pnl_basis"] == WEIGHTED and f["pnl_percentage"] == D("15.0000") and f["last_exit_pnl_percentage"] == D("20.0000")


def test_close_fields_test_02_sl_after_partial():
    f = close_fields(D(100), "SHORT", [ev("TP1_HIT", 90, 50, 1)], D(111), D(50))
    assert f["pnl_percentage"] == D("-0.5000") and f["last_exit_pnl_percentage"] == D("-11.0000")


def test_close_fields_full_partial_then_zero_final_is_complete_weighted():
    # 100% partial + final close of remaining 0%: complete ledger (Stage B
    # scalar terminal-full-partial regression), not EXITS_INCOMPLETE.
    f = close_fields(D(100), "LONG", [ev("TP1_HIT", 110, 100, 1)], D(110), D(0))
    assert f["pnl_basis"] == WEIGHTED and f["pnl_percentage"] == D("10.0000")


def test_close_fields_no_partial_equals_old_value_and_gaps_keep_old_pnl():
    f = close_fields(D(100), "LONG", [], D(105), D(100))
    assert f["pnl_percentage"] == D("5.0000") == f["last_exit_pnl_percentage"]
    g = close_fields(D(100), "LONG", [ev("TP1_HIT", 110, 50, 1)], D(120), D(20), current_pnl=D(20))   # shares do not add to 100
    assert g["pnl_basis"] == INCOMPLETE and g["pnl_percentage"] is None  # never last-exit relabeled
    h = close_fields(D(100), "LONG", [NS(event_type="TP1_HIT", event_data={}, event_timestamp=None, id=1)], D(120), D(100), current_pnl=D(20))
    assert h["pnl_basis"] == INCOMPLETE and h["pnl_percentage"] is None



def test_weighted_exit_rejects_unknown_side_instead_of_treating_it_as_long():
    r = pr('100', 'UNKNOWN', [{'price': '110', 'pct': 100}])
    assert r['basis'] == INCOMPLETE
    assert r['weighted_price_return_pct'] is None and r['last_exit_price_return_pct'] is None


def test_strict_ledger_does_not_change_the_legacy_price_fallback():
    from capitalguard.application.services.position_returns import price_return_pct as ledger_return
    from capitalguard.domain.financial_metrics import price_return_pct as legacy_return

    assert ledger_return('100', '0', 'LONG') is None
    assert legacy_return('100', '0', 'LONG') == D('-100')
    assert ledger_return('100', '111', 'SHORT') == D('-11')


def test_analyst_views_use_saved_native_weighted_return_and_do_not_reprice_old_native_rows():
    from capitalguard.application.services.analyst_comparison_service import AnalystComparisonService
    from capitalguard.application.services.analyst_discovery_service import AnalystDiscoveryService

    old_native = NS(event_type='FINAL_CLOSE', event_data={'mode': 'NATIVE_BREAKOUT', 'revision': 'r1', 'price': '90'})
    new_native = NS(event_type='FINAL_CLOSE', event_data={**old_native.event_data, 'result_basis': WEIGHTED,
                                                           'weighted_price_return_pct': '0.5'})
    for service in (AnalystComparisonService, AnalystDiscoveryService):
        row = NS(entry=D(100), side='LONG', exit_price=D(90), events=[new_native],
                 native_order_kind='BREAKOUT', native_acceptance_revision='r1')
        assert service._pnl_pct(row) == D('0.5')
        row.events = [old_native]
        assert service._pnl_pct(row) is None
        row.events = [new_native, old_native]
        assert service._pnl_pct(row) is None
        row.events = [NS(event_type='FINAL_CLOSE', event_data={'price': '90'})]
        assert service._pnl_pct(row) is None
        row.events = []
        assert service._pnl_pct(row) is None
        row.events = [new_native]
        row.native_acceptance_revision = 'r2'
        assert service._pnl_pct(row) is None
        row.native_order_kind = row.native_acceptance_revision = None
        assert service._pnl_pct(row) == D('-10')


def test_native_result_writer_and_reader_use_the_same_rounding_and_sign():
    from capitalguard.application.services.position_returns import quantize_native_return, recorded_recommendation_result

    native = NS(native_order_kind='LIMIT', native_acceptance_revision='r1', events=[NS(event_type='FINAL_CLOSE', event_data={
        'mode': 'NATIVE_LIMIT', 'revision': 'r1', 'result_basis': WEIGHTED,
    })])
    data = native.events[0].event_data
    for raw, expected in [('0.00005', '0.0000'), ('0.00015', '0.0002'), ('-0.00015', '-0.0002')]:
        written = quantize_native_return(D(raw))
        assert str(written) == expected
        data['weighted_price_return_pct'] = str(written)
        assert recorded_recommendation_result(native) == (True, D(expected))
    data['weighted_price_return_pct'] = '0.50000'
    assert recorded_recommendation_result(native) == (True, D('0.5'))
