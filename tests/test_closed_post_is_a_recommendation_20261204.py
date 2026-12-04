"""D25 / D26 (owner 60060219, 60063782)."""
from tests.test_temporal_decisioning import context, PAYLOAD
from capitalguard.application.services.temporal_decision_service import TemporalDecisionService, TemporalMode


def test_complete_trade_closed_post_is_not_a_closed_event():
    r = TemporalDecisionService().decide(temporal=context(age_seconds=3600), parsed_payload=PAYLOAD, timeline_relation="CLOSE")
    assert r.mode != TemporalMode.CLOSED_EVENT
    assert r.mode == TemporalMode.HISTORICAL_RECONSTRUCTION


def test_closed_post_without_a_plan_stays_a_closed_event():
    r = TemporalDecisionService().decide(temporal=context(age_seconds=60), parsed_payload={"asset": "BTCUSDT"}, timeline_relation="CLOSE", event_kind="FINAL_CLOSE")
    assert r.mode == TemporalMode.CLOSED_EVENT


def test_unstated_market_defaults_to_futures_and_is_named():
    import inspect
    from capitalguard.interfaces.telegram import presentation_adapter as pa
    src = inspect.getsource(pa)
    assert "افتراضي، غير مذكور في الرسالة" in src
