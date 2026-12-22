"""P0-1 acceptance (owner directive 57282759-90): event times are touch times (+-1 minute), measured on frozen Binance
Spot 1m candles (explicit proxy for futures data, which the sandbox cannot reach). The engine's adaptive replay is compared
with an independent scan of the same minutes. Levels are those of the audit cases R-000018, R-000025 (09-09), R-000024."""
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService, MarketCandle
from tests.test_g6_annual_macro_replay import AdaptiveFakeProvider, _setup

UTC = timezone.utc
FX = Path(__file__).parent / "fixtures" / "binance_spot_1m_frozen"


def _load(name):
    raw = json.loads((FX / f"{name}.json").read_text())
    t0 = datetime.strptime(raw["start"].split(" UTC")[0], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    rows = [r for r in raw["rows"] if datetime.fromtimestamp(r[0] / 1000, UTC) < t0 + timedelta(hours=48)]
    minutes = [MarketCandle(asset="BTCUSDT", market="Futures", open_time=datetime.fromtimestamp(r[0] / 1000, UTC), open=Decimal(r[1]), high=Decimal(r[2]),
                            low=Decimal(r[3]), close=Decimal(r[4]), volume=Decimal("1"), data_source="BINANCE_FUTURES") for r in rows]
    days = {}
    for m in minutes:
        days.setdefault(m.open_time.replace(hour=0, minute=0), []).append(m)
    daily = [MarketCandle(asset="BTCUSDT", market="Futures", open_time=d, open=v[0].open, high=max(x.high for x in v), low=min(x.low for x in v),
                          close=v[-1].close, volume=Decimal("1"), data_source="BINANCE_FUTURES") for d, v in sorted(days.items())]
    return minutes, daily


def _oracle(minutes, post, side, entry, stop, targets):
    """Independent scan: first minute (after the post) whose range touches each level.

    Entry-candle target order (#1064, waffarM decision 2026-12-22): a target touched
    in the entry candle counts there only when the fill is proven at that candle's
    open (it opens exactly at the entry, or already beyond it against the reference
    price, i.e. a gap fill). An intra-candle TOUCH fill has no proven order against
    a same-candle target, so the target scan starts at the next candle. The stop
    scan is unchanged and still starts at the entry candle. For r24_long the entry
    candle 15:43 also touches TP1, so TP1 is proven at its next touch, 15:48.
    (IMMEDIATE fills are disabled in entry_zones; enabling them revisits this oracle.)
    """
    long = side == "LONG"
    ms = [m for m in minutes if m.open_time >= post.replace(second=0) + timedelta(minutes=1)]
    ei = next(i for i, m in enumerate(ms) if m.low <= entry <= m.high)
    out = {"ACTIVATED": ms[ei].open_time}
    reference = ms[0].open
    entry_candle = ms[ei]
    if long:
        crossed_open = entry_candle.open < entry if entry < reference else entry_candle.open > entry
    else:
        crossed_open = entry_candle.open > entry if entry > reference else entry_candle.open < entry
    target_start = ei if (crossed_open or entry_candle.open == entry) else ei + 1
    for i, tp in enumerate(targets, 1):
        j = next((k for k in range(target_start, len(ms)) if (ms[k].high >= tp if long else ms[k].low <= tp)), None)
        out[f"TP{i}"] = ms[j].open_time if j is not None else None
    j = next((k for k in range(ei, len(ms)) if (ms[k].low <= stop if long else ms[k].high >= stop)), None)
    out["SL"] = ms[j].open_time if j is not None else None
    return out


CASES = [
    # name, post time, side, entry, stop, targets, events that must exist, and the first terminal one
    ("r18_short", datetime(2026, 8, 22, 16, 24, 32, tzinfo=UTC), "SHORT", "77222.4", "78000", ["76600", "76500"], ["ACTIVATED", "TP1", "TP2"]),
    ("r25_0909_long", datetime(2026, 9, 9, 17, 41, 9, tzinfo=UTC), "LONG", "78699.9", "78000", ["78900", "79000"], ["ACTIVATED", "SL"]),
    ("r24_long", datetime(2026, 8, 26, 15, 40, 44, tzinfo=UTC), "LONG", "78049.5", "77800", ["78100", "78300"], ["ACTIVATED", "TP1", "TP2"]),
]


@pytest.mark.parametrize("name,post,side,entry,stop,targets,expected", CASES)
def test_engine_event_times_equal_the_independent_minute_scan(db_session, name, post, side, entry, stop, targets, expected):
    minutes, daily = _load(name)
    signal, bridge = _setup(db_session)
    signal.decision_timestamp = post
    signal.side = side
    signal.entry = Decimal(entry); signal.stop_loss = Decimal(stop)
    signal.targets = [{"price": t, "close_percent": 50} for t in targets]
    provider = AdaptiveFakeProvider(daily, minutes)
    end = datetime(2026, 12, 4, tzinfo=UTC)
    result = HistoricalMarketReplayService().replay_g6(db_session, signal_id=signal.id, materialization_id=bridge.id, start=post, replay_end=end, provider=provider)
    got = {}
    for e in result["events"]:
        got.setdefault(str(e.event_type), e.event_timestamp)
    want = _oracle(minutes, post, side, Decimal(entry), Decimal(stop), [Decimal(t) for t in targets])
    for kind in expected:
        assert kind in got, (kind, sorted(got))
        gt = got[kind] if got[kind].tzinfo else got[kind].replace(tzinfo=UTC)
        assert abs((gt - want[kind]).total_seconds()) <= 60, (kind, gt, want[kind])
    types = [str(e.event_type) for e in result["events"]]
    assert len(types) == len(set(types)), types          # no duplicated event (the old loop replayed a closed day again)
    if "SL" in types:
        assert len(provider.minute_calls) == 1            # the closing day was resolved once; later days were not fetched
    # nothing after the terminal event
    terminal = [i for i, t in enumerate(types) if t == "SL" or (t == "TP2")]
    if terminal:
        assert terminal[0] == len(types) - 1, types


def test_r18_literal_times_match_the_audit_measurement(db_session):
    """Audit numbers for R-000018: entry 16:28, TP2 04:59 next day (the old 4h engine recorded 20:00 and 04:00)."""
    minutes, daily = _load("r18_short")
    want = _oracle(minutes, CASES[0][1], "SHORT", Decimal("77222.4"), Decimal("78000"), [Decimal("76600"), Decimal("76500")])
    assert want["ACTIVATED"] == datetime(2026, 8, 22, 16, 28, tzinfo=UTC)
    assert want["TP1"] == datetime(2026, 8, 23, 4, 48, tzinfo=UTC) and want["TP2"] == datetime(2026, 8, 23, 4, 59, tzinfo=UTC)
