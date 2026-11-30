"""Read-only golden audit: pure hit logic, data integrity, admin-only command, no sends but the admin reply."""
import asyncio
import inspect
import pathlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from capitalguard.application.services import golden_replay_audit as A
from capitalguard.application.services.historical_market_replay_service import MarketCandle
from capitalguard.interfaces.telegram import admin_commands

T0 = datetime(2026, 9, 11, 13, 0, tzinfo=timezone.utc)


def candle(i, high, low):
    return MarketCandle(asset="BTCUSDT", market="FUTURES", open_time=T0 + timedelta(minutes=i), open=Decimal(100),
                        high=Decimal(high), low=Decimal(low), close=Decimal(100), volume=Decimal(1), data_source="t")


LONG = {"post_id": 1, "side": "LONG", "entry": "100", "stop": "90", "tps": ["110", "120"], "tp_hit_flags": [True, False],
        "exit": "90", "format": "exit", "duration_min": 30, "posted_at": "2026-09-11T13:30:00+00:00"}
SHORT = {**LONG, "post_id": 2, "side": "SHORT", "stop": "110", "tps": ["90", "80"], "exit": "110"}


def test_long_tp1_then_stop_matches_a_card_that_says_tp1_then_stop():
    out = A.engine_outcome(LONG, [candle(0, 105, 99), candle(1, 111, 100), candle(2, 105, 89)])
    assert out == A.Engine("STOP", 1, False)
    assert A.compare(A.stated_outcome(LONG), out) == "MATCH"


def test_short_uses_mirrored_levels():
    out = A.engine_outcome(SHORT, [candle(0, 101, 99), candle(1, 101, 89), candle(2, 111, 100)])
    assert out == A.Engine("STOP", 1, False)


def test_same_candle_touching_stop_and_target_is_ambiguous_not_a_match():
    out = A.engine_outcome(LONG, [candle(0, 105, 99), candle(1, 111, 89)])
    assert out.ambiguous and A.compare(A.stated_outcome(LONG), out) == "AMBIGUOUS"


def test_card_says_stop_but_price_never_reached_it_is_a_mismatch():
    out = A.engine_outcome(LONG, [candle(0, 105, 95)])
    assert out.final == "NONE" and A.compare(A.stated_outcome(LONG), out) == "MISMATCH"


def test_last_price_card_or_missing_duration_is_not_comparable():
    assert A.stated_outcome({**LONG, "format": "last_price", "exit": None}) is None
    assert A.window({**LONG, "duration_min": None}) is None
    summary = A.run_audit([{**LONG, "format": "last_price", "exit": None}], provider=None)
    assert summary["counts"] == {"NOT_COMPARABLE": 1}


class P:
    def __init__(self, candles=None, boom=False):
        self.candles, self.boom, self.calls = candles or [], boom, []

    def fetch(self, **kw):
        self.calls.append(kw)
        if self.boom:
            raise RuntimeError("secret detail")
        return self.candles, "fake"


def test_run_audit_counts_and_requests_the_futures_trading_symbol():
    p = P([candle(0, 105, 99), candle(1, 111, 100), candle(2, 105, 89)])
    res = A.run_audit([LONG], p)
    assert res["counts"] == {"MATCH": 1}
    assert p.calls[0]["asset"] == "BTCUSDT" and p.calls[0]["market"] == "FUTURES" and p.calls[0]["interval"] == "1m"
    assert p.calls[0]["start"] == datetime(2026, 9, 11, 13, 0, tzinfo=timezone.utc)


def test_provider_failure_and_empty_data_are_reported_not_raised_and_not_leaked():
    assert A.run_audit([LONG], P(boom=True))["counts"] == {"FETCH_FAILED": 1}
    assert A.run_audit([LONG], P([]))["counts"] == {"NO_DATA": 1}
    assert "secret" not in A.format_summary(A.run_audit([LONG], P(boom=True)))


def test_long_windows_use_the_coarser_interval():
    s = T0
    assert A.interval_for(s, s + timedelta(hours=23)) == "1m" and A.interval_for(s, s + timedelta(days=3)) == "15m"


def test_cards_are_loaded_only_from_a_private_source_never_from_the_repository(tmp_path, monkeypatch):
    monkeypatch.delenv("GOLDEN_AUDIT_DATA_JSON", raising=False)
    monkeypatch.delenv("GOLDEN_AUDIT_DATA_PATH", raising=False)
    assert A.load_cards() == []
    f = tmp_path / "c.json"
    f.write_text('[{"post_id": 7}]')
    assert A.load_cards(path=f) == [{"post_id": 7}]
    monkeypatch.setenv("GOLDEN_AUDIT_DATA_JSON", '[{"post_id": 8}]')
    assert A.load_cards() == [{"post_id": 8}]
    assert not list(pathlib.Path("src").rglob("coincryptobtc*"))


def test_module_is_read_only_no_db_no_telegram_no_network_imports():
    src = inspect.getsource(A)
    for banned in ("Session", "sqlalchemy", "telegram", "requests", "send_message", "commit("):
        assert banned not in src


class Msg:
    def __init__(self):
        self.sent = []

    async def reply_text(self, text, **kw):
        self.sent.append(text)


def _update(chat_id):
    m = Msg()
    return SimpleNamespace(effective_chat=SimpleNamespace(id=chat_id), message=m), m


def test_command_is_admin_only(monkeypatch):
    monkeypatch.setattr(admin_commands.settings, "TELEGRAM_ADMIN_CHAT_ID", "111", raising=False)
    upd, m = _update(222)
    asyncio.run(admin_commands.golden_replay_audit_cmd(upd, None))
    assert m.sent == []


def test_command_replies_only_to_the_admin_with_a_summary(monkeypatch):
    monkeypatch.setattr(admin_commands.settings, "TELEGRAM_ADMIN_CHAT_ID", "111", raising=False)
    import capitalguard.infrastructure.market.historical_ohlcv_provider as mod
    monkeypatch.setattr(mod, "BinanceHistoricalOhlcvProvider", lambda: P([candle(0, 105, 95)]))
    monkeypatch.setenv("GOLDEN_AUDIT_DATA_JSON", __import__("json").dumps([LONG]))
    upd, m = _update(111)
    asyncio.run(admin_commands.golden_replay_audit_cmd(upd, None))
    assert len(m.sent) == 2 and "1 cards" in m.sent[1]


def test_command_is_registered_behind_the_admin_filter(monkeypatch):
    monkeypatch.setattr(admin_commands, "ADMIN_USERNAMES", ["boss"])
    added = []
    app = SimpleNamespace(add_handler=lambda h, *a, **k: added.append(h))
    admin_commands.register_admin_commands(app)
    hs = [h for h in added if "golden_replay_audit" in getattr(h, "commands", ())]
    assert len(hs) == 1 and hs[0].filters is admin_commands.admin_filter


def test_a_target_touched_in_the_stop_candle_is_not_counted_as_hit_before_the_stop():
    assert A.engine_outcome(LONG, [candle(0, 105, 99), candle(1, 111, 89)]) == A.Engine("STOP", 0, True)


def test_window_starts_duration_before_the_post_and_ends_15_minutes_after_it():
    start, end = A.window(LONG)
    assert start == datetime(2026, 9, 11, 13, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 9, 11, 13, 45, tzinfo=timezone.utc)


def test_a_target_in_the_entry_candle_is_ambiguous_and_the_trade_starts_after_it():
    out = A.engine_outcome(LONG, [candle(0, 111, 99), candle(1, 105, 95)])
    assert out.ambiguous and out.final == "NONE"


def test_price_that_never_reaches_the_entry_is_a_finding_not_a_match():
    out = A.engine_outcome(LONG, [candle(0, 99, 95), candle(1, 98, 90)])
    assert out.final == "NO_ENTRY" and A.compare(A.stated_outcome(LONG), out) == "MISMATCH"


def test_touching_a_target_again_with_the_stop_in_a_later_candle_is_not_ambiguous():
    out = A.engine_outcome(LONG, [candle(0, 105, 99), candle(1, 111, 100), candle(2, 111, 89)])
    assert out == A.Engine("STOP", 1, False)


def test_stop_in_an_earlier_candle_ends_the_trade_before_a_later_target():
    out = A.engine_outcome(LONG, [candle(0, 105, 99), candle(1, 101, 89), candle(2, 125, 100)])
    assert out == A.Engine("STOP", 0, False)


def test_summary_says_a_mismatch_is_a_finding_not_proof():
    assert "not proof" in A.format_summary({"total": 0, "counts": {}, "rows": []})


def test_fetch_failure_logs_only_the_error_type(caplog):
    import logging
    with caplog.at_level(logging.WARNING):
        A.run_audit([LONG], P(boom=True))
    assert "RuntimeError" in caplog.text and "secret detail" not in caplog.text


def test_command_without_configured_data_says_so_and_fetches_nothing(monkeypatch):
    monkeypatch.setattr(admin_commands.settings, "TELEGRAM_ADMIN_CHAT_ID", "111", raising=False)
    monkeypatch.delenv("GOLDEN_AUDIT_DATA_JSON", raising=False)
    monkeypatch.delenv("GOLDEN_AUDIT_DATA_PATH", raising=False)
    upd, m = _update(111)
    asyncio.run(admin_commands.golden_replay_audit_cmd(upd, None))
    assert m.sent == ["no data configured (GOLDEN_AUDIT_DATA_PATH / _JSON)"]
