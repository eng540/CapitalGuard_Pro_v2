"""Read-only golden MAE/MFE: per-card numbers from replay_measurement.measure on the audit's candle path,
admin-only command, no sends but the admin reply, nothing written."""
import asyncio
import inspect
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from capitalguard.application.services import golden_replay_audit as A
from capitalguard.application.services import golden_replay_mae as M
from capitalguard.application.services.historical_market_replay_service import MarketCandle
from capitalguard.interfaces.telegram import admin_commands

T0 = datetime(2026, 9, 11, 13, 0, tzinfo=timezone.utc)


def candle(i, high, low):
    return MarketCandle(asset="BTCUSDT", market="FUTURES", open_time=T0 + timedelta(minutes=i), open=Decimal(100),
                        high=Decimal(high), low=Decimal(low), close=Decimal(100), volume=Decimal(1), data_source="t")


LONG = {"post_id": 1, "side": "LONG", "entry": "100", "stop": "90", "tps": ["110", "120"], "tp_hit_flags": [True, False],
        "exit": "90", "format": "exit", "duration_min": 30, "posted_at": "2026-09-11T13:30:00+00:00"}
SHORT = {**LONG, "post_id": 2, "side": "SHORT", "stop": "110", "tps": ["90", "80"], "exit": "110"}
C_TP1_THEN_STOP = [candle(0, 105, 99), candle(1, 111, 100), candle(2, 105, 89)]


class P:
    def __init__(self, candles=None, boom=False):
        self.candles, self.boom, self.calls = candles or [], boom, []

    def fetch(self, **kw):
        self.calls.append(kw)
        if self.boom:
            raise RuntimeError("secret detail")
        return self.candles, "fake"


def test_events_mirror_the_audit_scan_on_the_same_candles():
    assert A.engine_outcome(LONG, C_TP1_THEN_STOP) == A.Engine("STOP", 1, False)
    kinds = [e["type"] for e in M.card_events(LONG, C_TP1_THEN_STOP)]
    assert kinds == ["ENTRY", "TP1", "SL"]          # TP1 hit, then the stop; nothing after the stop


def test_same_candle_stop_and_target_is_ambiguous_like_the_audit():
    c = [candle(0, 105, 99), candle(1, 111, 89)]
    assert A.engine_outcome(LONG, c).ambiguous
    assert [e["type"] for e in M.card_events(LONG, c)] == ["ENTRY", "AMBIGUOUS", "SL"]


def test_short_uses_mirrored_levels():
    c = [candle(0, 101, 99), candle(1, 101, 89), candle(2, 111, 100)]
    assert [e["type"] for e in M.card_events(SHORT, c)] == ["ENTRY", "TP1", "SL"]


def test_mae_mfe_come_from_measure_between_entry_and_close():
    res = M.run_mae([LONG], P(C_TP1_THEN_STOP))
    row = res["rows"][0]
    assert res["counts"] == {"OK": 1}
    assert row["status"] == "OK" and row["ambiguous"] is False
    assert row["mfe_pct"] == "11.00" and row["mae_pct"] == "11.00"
    assert row["entry_offset_min"] == 0 and row["stop_offset_min"] == 2


def test_no_entry_no_data_failure_and_not_comparable_are_statuses_not_crashes():
    assert M.run_mae([LONG], P([candle(0, 105, 103)]))["counts"] == {"NO_ENTRY": 1}
    assert M.run_mae([LONG], P([]))["counts"] == {"NO_DATA": 1}
    assert M.run_mae([LONG], P(boom=True))["counts"] == {"FETCH_FAILED": 1}
    assert M.run_mae([{**LONG, "duration_min": None}], P([]))["counts"] == {"NOT_COMPARABLE": 1}
    assert "secret" not in M.format_mae_summary(M.run_mae([LONG], P(boom=True)))


def test_summary_has_one_line_per_card_and_lists_ambiguous_ids():
    amb_card = {**LONG, "post_id": 9}
    res = M.run_mae([LONG, amb_card], P([candle(0, 105, 99), candle(1, 111, 89)]))
    text = M.format_mae_summary(res)
    assert "AMBIGUOUS ids: 1, 9" in text
    res2 = M.run_mae([LONG], P(C_TP1_THEN_STOP))
    line = [l for l in M.format_mae_summary(res2).splitlines() if l.startswith("1 ")][0]
    assert line == "1 mfe=11.00% mae=11.00% entry@+0m stop@+2m amb=0"


def test_module_is_read_only_no_db_no_telegram_no_network_imports():
    src = inspect.getsource(M)
    for banned in ("Session", "sqlalchemy", "telegram", "requests", "send_message", "commit("):
        assert banned not in src


class Msg:
    def __init__(self):
        self.sent = []

    async def reply_text(self, text, **kw):
        await asyncio.sleep(0)   # a real send yields to the loop
        self.sent.append(text)


def _invoke(upd):
    async def go():
        await admin_commands.golden_replay_mae_cmd(upd, None)
        if admin_commands._MAE_TASKS:
            await asyncio.gather(*list(admin_commands._MAE_TASKS))
    asyncio.run(go())


def _update(chat_id):
    m = Msg()
    return SimpleNamespace(effective_chat=SimpleNamespace(id=chat_id), message=m), m


def test_command_is_admin_only(monkeypatch):
    monkeypatch.setattr(admin_commands.settings, "TELEGRAM_ADMIN_CHAT_ID", "111", raising=False)
    upd, m = _update(222)
    _invoke(upd)
    assert m.sent == []


def test_command_replies_only_to_the_admin_with_a_summary(monkeypatch):
    monkeypatch.setattr(admin_commands.settings, "TELEGRAM_ADMIN_CHAT_ID", "111", raising=False)
    import capitalguard.infrastructure.market.historical_ohlcv_provider as mod
    monkeypatch.setattr(mod, "BinanceHistoricalOhlcvProvider", lambda: P(C_TP1_THEN_STOP))
    monkeypatch.setenv("GOLDEN_AUDIT_DATA_JSON", __import__("json").dumps([LONG]))
    upd, m = _update(111)
    _invoke(upd)
    assert len(m.sent) == 2 and "1 cards" in m.sent[1] and "mfe=11.00%" in m.sent[1]


def test_command_is_registered_behind_the_admin_filter(monkeypatch):
    monkeypatch.setattr(admin_commands.settings, "TELEGRAM_ADMIN_CHAT_ID", "555000", raising=False)
    added = []
    app = SimpleNamespace(add_handler=lambda h, *a, **k: added.append(h))
    admin_commands.register_admin_commands(app)
    hs = [h for h in added if "golden_replay_mae" in getattr(h, "commands", ())]
    assert len(hs) == 2 and hs[0].callback is admin_commands.golden_replay_mae_cmd and hs[0].filters is admin_commands.admin_filter and hs[1].callback is admin_commands._admin_only_reply
