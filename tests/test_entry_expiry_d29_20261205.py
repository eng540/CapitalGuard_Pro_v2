"""D29 (owner 63547638): a pending order not filled within ENTRY_EXPIRY of the post expires: no trade, no events, no P/L."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from capitalguard.application.services import entry_zones as ez
from capitalguard.application.services.entry_zones import ENTRY_EXPIRY, simulate_zones, zone_edge_order
from capitalguard.interfaces.telegram.financial_timeline import format_financial_replay_result

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
TG = [{"price": "71000", "close_percent": 100, "pct_observed": True}]


def C(minutes, o, h, l, c):
    return SimpleNamespace(open_time=T0 + timedelta(minutes=minutes), open=o, high=h, low=l, close=c)


def test_constant_is_seven_days_and_single_source():
    from capitalguard.application.services import historical_market_replay_service as m
    assert ENTRY_EXPIRY == timedelta(days=7) and m.entry_has_expired is ez.entry_has_expired


def test_one_function_boundary_and_no_other_copy():
    import inspect, re
    from capitalguard.application.services import historical_market_replay_service as m
    t = T0
    assert ez.entry_has_expired(t, t + ENTRY_EXPIRY, False) is True
    assert ez.entry_has_expired(t, t + ENTRY_EXPIRY - timedelta(seconds=1), False) is False
    assert ez.entry_has_expired(t, t + ENTRY_EXPIRY * 3, True) is False
    assert "+ ENTRY_EXPIRY" not in inspect.getsource(m)   # the replay service holds no copy of the rule
    assert inspect.getsource(ez).count("decision_time + ENTRY_EXPIRY") == 2  # docstring + the one code line


def test_a_touch_after_expiry_is_no_entry_and_a_touch_before_still_fills():
    late = int(ENTRY_EXPIRY.total_seconds() // 60) + 5
    r = simulate_zones("LONG", "70000", "70300", "69500", TG, [C(0, 70600, 70700, 70500, 70650), C(late, 70600, 70650, 69900, 70000)], T0)
    assert r["zones_filled"] == 0 and r["entry_expired"] is True
    early = simulate_zones("LONG", "70000", "70300", "69500", TG, [C(0, 70600, 70700, 70500, 70650), C(60, 70600, 70650, 70200, 70300)], T0)
    assert early["zones_filled"] >= 1 and early["entry_expired"] is False


def test_edge_order_expiry_reaches_the_card():
    from capitalguard.interfaces.telegram.zones_card import _edge_lines
    late = int(ENTRY_EXPIRY.total_seconds() // 60) + 5
    z = zone_edge_order("LONG", "70000", "70300", "69500", TG, [C(0, 70600, 70700, 70500, 70650), C(late, 70600, 70650, 69900, 70000)], T0)
    assert z["entry_expired"] is True
    assert any("انتهت الصلاحية" in line for line in _edge_lines(z))


def test_card_for_expired_single_entry_has_no_trade_or_pnl():
    lines = format_financial_replay_result({"lifecycle_status": "PENDING_ORDER", "termination_reason": "ENTRY_EXPIRED", "status": "COMPLETED"})
    text = "\n".join(lines)
    assert "انتهت الصلاحية" in text and "0.00%" in text and "لم تُفتح صفقة" in text


def test_adaptive_replay_marks_an_unfilled_order_expired_and_does_not_fill_it_late(db_session):
    from decimal import Decimal
    from tests.test_stop_before_entry_terminal_20261204 import AdaptiveFakeProvider, _setup, c, _flat_minutes
    from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
    UTC = timezone.utc
    signal, bridge = _setup(db_session)
    signal.decision_timestamp = datetime(2025, 1, 1, 22, 30, tzinfo=UTC)
    signal.entry = Decimal("90"); signal.stop_loss = Decimal("85"); signal.targets = [{"price": "110", "close_percent": 100}]
    base = signal.decision_timestamp
    minutes = _flat_minutes(base, 60)
    daily = []
    for d in range(2, 20):   # price stays at 100 for days; on day 12 it dips to the entry
        low = "89" if d == 14 else "99"
        daily.append(c(datetime(2025, 1, d, tzinfo=UTC), "100", "101", low, "100"))
    provider = AdaptiveFakeProvider(daily, minutes)
    result = HistoricalMarketReplayService().replay_g6(db_session, signal_id=signal.id, materialization_id=bridge.id, start=signal.decision_timestamp, replay_end=datetime(2025, 1, 20, tzinfo=UTC), provider=provider)
    assert result["run"].termination_reason == "ENTRY_EXPIRED"
    assert "ACTIVATED" not in [e.event_type for e in result["events"]]
    assert result["run"].result_json["entry_expired"] is True


def test_progression_item_carries_the_expiry_so_the_card_says_so():
    import inspect
    from capitalguard.application.services import historical_forwarding_service as f
    src = inspect.getsource(f)
    assert '"termination_reason": result.get("termination_reason"),\n            "entry_expired"' in src
    text = "\n".join(format_financial_replay_result({"lifecycle_status": "PENDING_ORDER", "replay_status": "COMPLETED", "entry_expired": True, "termination_reason": "ENTRY_EXPIRED"}))
    assert "انتهت الصلاحية" in text and "لم يلامس السعر نقطة الدخول خلال الأفق" not in text
