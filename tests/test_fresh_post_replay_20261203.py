from datetime import datetime, timezone, timedelta
from decimal import Decimal
import pytest
import capitalguard.infrastructure.market.binance_client as bc
from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider
from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
from tests.test_g6_annual_macro_replay import _setup
UTC = timezone.utc
END = datetime(2026,12,3,12,30,8,984701,tzinfo=UTC)

class Resp:
    status_code = 200
    def __init__(self, rows): self._rows = rows
    def json(self): return self._rows
    def raise_for_status(self): pass

def fake_get(url, params=None, timeout=None, allow_redirects=True):
    assert allow_redirects is False  # deadline path follows redirects manually
    s, e, iv = params["startTime"], params["endTime"], params["interval"]
    step = 60 if iv=="1m" else 300 if iv=="5m" else 86400
    rows=[]; t = s - (s % (step*1000))
    while t <= e and len(rows) < params.get("limit", 1000):
        if t >= s:
            rows.append([t, "100","101","99","100","10", t+step*1000-1, "x", 1, "x","x","0"])
        t += step*1000
    return Resp(rows)

def _run(db_session, decision, monkeypatch):
    monkeypatch.setattr(bc.requests, "get", fake_get)
    signal, bridge = _setup(db_session)
    signal.decision_timestamp = decision
    signal.entry = Decimal("100"); signal.stop_loss = Decimal("90")
    signal.targets = [{"price":"110","close_percent":100}]
    return HistoricalMarketReplayService().replay_g6(
        db_session, signal_id=signal.id, materialization_id=bridge.id,
        start=decision, replay_end=END, interval="1m", provider=BinanceHistoricalOhlcvProvider())

@pytest.mark.parametrize("decision", [
    datetime(2026,12,3,12,29,54,tzinfo=UTC),   # fresh post, seconds old
    datetime(2026,12,3,12,29,0,tzinfo=UTC),    # fresh post exactly on a minute
    datetime(2026,12,3,12,28,30,tzinfo=UTC),   # fresh post, ~98s old
    datetime(2026,12,3,11,59,30,tzinfo=UTC),   # ~30 min old
])
def test_bounds_matrix(db_session, decision, monkeypatch):
    try:
        res = _run(db_session, decision, monkeypatch)
        print("OK", decision, res.get("status"), "events:", len(res.get("events") or []), [str(e.event_type) for e in (res.get("events") or [])])
        assert not [e for e in (res.get("events") or []) if str(e.event_type) == "ACTIVATED" and e.event_timestamp < decision], "event before publication"
    except Exception as exc:
        print("RAISED", decision, type(exc).__name__, str(exc)[:80])
        raise
