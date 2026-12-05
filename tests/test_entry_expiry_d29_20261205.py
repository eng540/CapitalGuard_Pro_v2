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
    assert ENTRY_EXPIRY == timedelta(days=7) and m.ENTRY_EXPIRY is ez.ENTRY_EXPIRY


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
