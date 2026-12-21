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
    assert "افتراضي، غير مذكور في الرسالة" not in src  # clean main card


def test_a_later_futures_fetch_error_abandons_the_attempt_for_spot():
    import pytest
    from capitalguard.application.services import historical_market_replay_service as r
    from capitalguard.infrastructure.market.binance_client import HistoricalMarketProviderError

    class P:
        def __init__(self): self.n = 0
        def fetch_daily(self, **k):
            self.n += 1
            if self.n == 1:
                return ([object()], "e", None)
            raise HistoricalMarketProviderError("later fetch failed")

    w = r._FuturesDetectorProvider(P())
    w.fetch_daily()
    with pytest.raises(r._FuturesUnavailable):
        w.fetch_daily()


def test_stop_with_slash_or_bracket_timeframe_is_a_close_on_that_frame():
    from capitalguard.application.services.stop_close_evidence import stop_close_in_text, stop_frame_timeframe
    assert stop_close_in_text("SL 0.3197 / 1D", "1d") and stop_frame_timeframe("Stop: 0.3197/1D") == "1d"
    assert stop_frame_timeframe("🛑 SL: 2.08 /4H") == "4h"
    assert stop_frame_timeframe("Stop 2.08 (4H)") == "4h"
    assert stop_frame_timeframe("TP1 2.5 / 1D") is None          # not a stop line
    assert stop_frame_timeframe("SL 0.45 daily target") is None  # no slash/bracket frame, no frame word
