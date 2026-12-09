"""Owner 86489571 (2026-12-09, replacing D29/63547638): a pending order NEVER expires — continuous tracking,
and the owner is asked weekly instead. The simulation produces no ENTRY_EXPIRED run: an unfilled signal is
tracked to the data horizon (HORIZON_REACHED_UNTRIGGERED), and a fill after the old 7-day line now counts.
Stored historical runs keep their recorded ENTRY_EXPIRED outcome; the card rendering for them stays."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from capitalguard.application.services import entry_zones as ez
from capitalguard.application.services.entry_zones import simulate_zones, zone_edge_order
from capitalguard.interfaces.telegram.financial_timeline import format_financial_replay_result

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
TG = [{"price": "71000", "close_percent": 100, "pct_observed": True}]


def C(minutes, o, h, l, c):
    return SimpleNamespace(open_time=T0 + timedelta(minutes=minutes), open=o, high=h, low=l, close=c)


def test_no_expiry_constant_or_function_exists_anywhere():
    import inspect
    from capitalguard.application.services import historical_market_replay_service as m
    assert not hasattr(ez, "ENTRY_EXPIRY") and not hasattr(ez, "entry_has_expired")
    assert "entry_has_expired" not in inspect.getsource(m) and "ENTRY_EXPIRY" not in inspect.getsource(m)
    assert "ENTRY_EXPIRED" not in inspect.getsource(m)   # the replay engine can no longer produce the outcome


def test_a_touch_after_the_old_seven_days_now_fills():
    late = 7 * 24 * 60 + 5   # the old D29 line, plus five minutes
    r = simulate_zones("LONG", "70000", "70300", "69500", TG, [C(0, 70600, 70700, 70500, 70650), C(late, 70600, 70650, 69900, 70000)], T0)
    assert r["zones_filled"] >= 1 and "entry_expired" not in r
    never = simulate_zones("LONG", "70000", "70300", "69500", TG, [C(0, 70600, 70700, 70500, 70650), C(late, 70600, 70650, 70600, 70650)], T0)
    assert never["zones_filled"] == 0 and "entry_expired" not in never   # never touched: tracked to the data end, no expiry flag


def test_the_card_says_continuous_tracking_and_never_expired():
    from capitalguard.interfaces.telegram.zones_card import _edge_lines
    late = 7 * 24 * 60 + 5
    z = zone_edge_order("LONG", "70000", "70300", "69500", TG, [C(0, 70600, 70700, 70500, 70650), C(late, 70600, 70650, 70600, 70650)], T0)
    lines = _edge_lines(z)
    assert not any("انتهت الصلاحية" in line for line in lines)
    assert any("التتبع مستمر بلا انتهاء آلي" in line for line in lines)


def test_a_stored_expired_run_still_renders_as_recorded():
    """Historical truth: runs recorded before the policy change keep their ENTRY_EXPIRED outcome on the card."""
    lines = format_financial_replay_result({"lifecycle_status": "PENDING_ORDER", "termination_reason": "ENTRY_EXPIRED", "status": "COMPLETED"})
    text = "\n".join(lines)
    assert "انتهت الصلاحية" in text and "0.00%" in text and "لم تُفتح صفقة" in text


def test_adaptive_replay_tracks_an_unfilled_order_to_the_horizon(db_session):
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
    for d in range(2, 20):   # price stays at 100 for days; on day 14 (past the old line) it dips to the entry
        low = "89" if d == 14 else "99"
        daily.append(c(datetime(2025, 1, d, tzinfo=UTC), "100", "101", low, "100"))
    provider = AdaptiveFakeProvider(daily, minutes)
    result = HistoricalMarketReplayService().replay_g6(db_session, signal_id=signal.id, materialization_id=bridge.id, start=signal.decision_timestamp, replay_end=datetime(2025, 1, 20, tzinfo=UTC), provider=provider)
    assert result["run"].termination_reason != "ENTRY_EXPIRED"
    assert "ACTIVATED" in [e.event_type for e in result["events"]]   # the day-14 touch fills now
    assert result["run"].result_json["entry_expired"] is False


def test_adaptive_replay_marks_a_never_touched_order_untriggered_at_the_horizon(db_session):
    from decimal import Decimal
    from tests.test_stop_before_entry_terminal_20261204 import AdaptiveFakeProvider, _setup, c, _flat_minutes
    from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
    UTC = timezone.utc
    signal, bridge = _setup(db_session)
    signal.decision_timestamp = datetime(2025, 1, 1, 22, 30, tzinfo=UTC)
    signal.entry = Decimal("80"); signal.stop_loss = Decimal("75"); signal.targets = [{"price": "110", "close_percent": 100}]
    minutes = _flat_minutes(signal.decision_timestamp, 60)
    daily = [c(datetime(2025, 1, d, tzinfo=UTC), "100", "101", "99", "100") for d in range(2, 20)]
    provider = AdaptiveFakeProvider(daily, minutes)
    result = HistoricalMarketReplayService().replay_g6(db_session, signal_id=signal.id, materialization_id=bridge.id, start=signal.decision_timestamp, replay_end=datetime(2025, 1, 20, tzinfo=UTC), provider=provider)
    assert result["run"].termination_reason == "HORIZON_REACHED_UNTRIGGERED"
    assert "ACTIVATED" not in [e.event_type for e in result["events"]]
    assert result["run"].result_json["entry_expired"] is False


def test_progression_item_still_carries_the_expiry_field():
    import inspect
    from capitalguard.application.services import historical_forwarding_service as f
    src = inspect.getsource(f)
    assert '"termination_reason": result.get("termination_reason"),\n            "entry_expired"' in src
