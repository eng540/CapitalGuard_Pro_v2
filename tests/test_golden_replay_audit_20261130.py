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
        await asyncio.sleep(0)   # a real send yields to the loop
        self.kw = getattr(self, 'kw', []) + [kw]
        self.sent.append(text)


def _invoke(upd):
    async def go():
        await admin_commands.golden_replay_audit_cmd(upd, None)
        if admin_commands._AUDIT_TASKS:
            await asyncio.gather(*list(admin_commands._AUDIT_TASKS))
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
    monkeypatch.setattr(mod, "BinanceHistoricalOhlcvProvider", lambda: P([candle(0, 105, 95)]))
    monkeypatch.setenv("GOLDEN_AUDIT_DATA_JSON", __import__("json").dumps([LONG]))
    upd, m = _update(111)
    _invoke(upd)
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
    _invoke(upd)
    assert m.sent == ["no data configured (GOLDEN_AUDIT_DATA_PATH / _JSON)"]


# ---- reason codes and diagnostics (counts and minutes only, no card values) ----------------------------------

def _row(card, candles):
    return A.run_audit([card], P(candles))["rows"][0]


def test_reason_no_entry_with_gap_and_window_numbers():
    r = _row(LONG, [candle(0, 98, 95), candle(1, 97, 94)])
    assert r["verdict"] == "MISMATCH" and r["reason"] == "NO_ENTRY"
    assert r["entry_gap_pct"] == "2" and r["window_min"] == 45 and r["interval"] == "1m" and r["first_candle_offset_min"] == 0


def test_reason_stop_vs_none():
    r = _row(LONG, [candle(0, 105, 99), candle(1, 105, 95)])
    assert r["reason"] == "STOP_VS_NONE" and r["stop_offset_min"] is None


def test_reason_none_vs_stop_with_stop_offset():
    card = {**LONG, "exit": "115", "tp_hit_flags": [True, False]}
    r = _row(card, [candle(0, 105, 99), candle(1, 105, 89)])
    assert r["reason"] == "NONE_VS_STOP" and r["stop_offset_min"] == 1 and r["stated_tps"] == 1 and r["engine_tps"] == 0


def test_reason_tp_count():
    card = {**LONG, "tp_hit_flags": [True, True]}
    r = _row(card, [candle(0, 105, 99), candle(1, 111, 100), candle(2, 105, 89)])
    assert r["reason"] == "TP_COUNT" and (r["stated_tps"], r["engine_tps"]) == (2, 1)


def test_match_and_ambiguous_codes():
    assert _row(LONG, [candle(0, 105, 99), candle(1, 111, 100), candle(2, 105, 89)])["reason"] is None
    assert _row(LONG, [candle(0, 105, 99), candle(1, 111, 89)])["reason"] == "AMBIGUOUS_SAME_CANDLE"


def test_summary_groups_reasons_and_prints_no_card_values():
    cards = [LONG, {**LONG, "post_id": 7}]
    res = A.run_audit(cards, P([candle(0, 98, 95)]))
    text = A.format_summary(res)
    assert "Reasons: NO_ENTRY=2" in text and "1 NO_ENTRY" not in text.replace("NO_ENTRY=2", "")
    assert "win=45m iv=1m t0+0m tp=1/0 gap=2%" in text
    for secret in ("100", "110", "120", "13:30"):
        assert secret not in text.replace("win=45m", "").replace("2026", "")


def test_command_sends_exactly_the_summary_text_never_rows_or_json(monkeypatch):
    monkeypatch.setattr(admin_commands.settings, "TELEGRAM_ADMIN_CHAT_ID", "111", raising=False)
    import json as _json
    import capitalguard.infrastructure.market.historical_ohlcv_provider as mod
    monkeypatch.setattr(mod, "BinanceHistoricalOhlcvProvider", lambda: P([candle(0, 98, 95)]))
    cards = [{**LONG, "post_id": 4000 + i} for i in range(40)]
    monkeypatch.setenv("GOLDEN_AUDIT_DATA_JSON", _json.dumps(cards))
    upd, m = _update(111)
    _invoke(upd)
    expected = A.format_summary(A.run_audit(cards, P([candle(0, 98, 95)])))
    assert len(m.sent) == 2 and m.sent[1] == expected
    assert len(expected) < 4000 and expected.count("MISMATCH NO_ENTRY") == 30      # capped list, fits one message
    assert "{" not in expected and "[" not in expected and '"' not in expected     # no JSON / row dump
    assert "gap=2%" in expected and "gap=2.0" not in expected                      # whole percent


def _setup(monkeypatch):
    monkeypatch.setattr(admin_commands.settings, "TELEGRAM_ADMIN_CHAT_ID", "111", raising=False)
    monkeypatch.setenv("GOLDEN_AUDIT_DATA_JSON", __import__("json").dumps([LONG]))
    admin_commands._AUDIT_TASKS.clear()


def test_handler_returns_before_the_audit_finishes_so_other_updates_are_not_blocked(monkeypatch):
    import threading
    _setup(monkeypatch)
    gate = threading.Event()
    monkeypatch.setattr(A, "run_audit", lambda cards, provider, **k: (gate.wait(5), {"cards": 1})[1])
    monkeypatch.setattr(A, "format_summary", lambda r: "SUMMARY")
    import capitalguard.infrastructure.market.historical_ohlcv_provider as mod
    monkeypatch.setattr(mod, "BinanceHistoricalOhlcvProvider", lambda: object())
    upd, m = _update(111)
    other = []

    async def go():
        await admin_commands.golden_replay_audit_cmd(upd, None)      # returns at once
        before = list(m.sent)
        other.append("another update handled")                       # the loop is free while the audit runs
        await asyncio.sleep(0.05)
        upd2, m2 = _update(111)
        await admin_commands.golden_replay_audit_cmd(upd2, None)     # second run is refused, not queued
        gate.set()
        await asyncio.gather(*list(admin_commands._AUDIT_TASKS))
        return before, m2.sent
    before, second = asyncio.run(go())
    assert len(before) == 1 and "background" in before[0] and "SUMMARY" not in before[0]
    assert other and second and "already running" in second[0]
    assert m.sent[-1] == "SUMMARY" and not admin_commands._AUDIT_TASKS


def test_a_failing_audit_replies_with_a_static_error_and_frees_the_slot(monkeypatch, caplog):
    _setup(monkeypatch)
    monkeypatch.setattr(A, "run_audit", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("secret detail")))
    import capitalguard.infrastructure.market.historical_ohlcv_provider as mod
    monkeypatch.setattr(mod, "BinanceHistoricalOhlcvProvider", lambda: object())
    upd, m = _update(111)
    _invoke(upd)
    assert "failed" in m.sent[-1] and "secret detail" not in " ".join(m.sent) and "secret detail" not in caplog.text
    assert not admin_commands._AUDIT_TASKS


def test_two_simultaneous_commands_start_only_one_audit(monkeypatch):
    import threading
    _setup(monkeypatch)
    gate, runs = threading.Event(), []
    monkeypatch.setattr(A, "run_audit", lambda cards, provider, **k: (runs.append(1), gate.wait(5), {})[2])
    monkeypatch.setattr(A, "format_summary", lambda r: "SUMMARY")
    import capitalguard.infrastructure.market.historical_ohlcv_provider as mod
    monkeypatch.setattr(mod, "BinanceHistoricalOhlcvProvider", lambda: object())
    (u1, m1), (u2, m2) = _update(111), _update(111)

    async def go():
        await asyncio.gather(admin_commands.golden_replay_audit_cmd(u1, None), admin_commands.golden_replay_audit_cmd(u2, None))
        await asyncio.sleep(0.05)
        gate.set()
        await asyncio.gather(*list(admin_commands._AUDIT_TASKS))
    asyncio.run(go())
    assert runs == [1]
    texts = m1.sent + m2.sent
    assert sum("already running" in t for t in texts) == 1 and texts.count("SUMMARY") == 1


def test_a_failed_summary_delivery_is_not_reported_as_an_audit_failure(monkeypatch, caplog):
    _setup(monkeypatch)
    monkeypatch.setattr(A, "run_audit", lambda *a, **k: {})
    monkeypatch.setattr(A, "format_summary", lambda r: "SUMMARY")
    import capitalguard.infrastructure.market.historical_ohlcv_provider as mod
    monkeypatch.setattr(mod, "BinanceHistoricalOhlcvProvider", lambda: object())
    upd, m = _update(111)
    calls = []

    async def flaky(text, **kw):
        calls.append(text)
        if text == "SUMMARY":
            raise ConnectionError("net down")
        m.sent.append(text)
    m.reply_text = flaky
    _invoke(upd)
    assert "SUMMARY" in calls and not any("failed" in t for t in m.sent) and "ConnectionError" in caplog.text
    assert not admin_commands._AUDIT_TASKS


def test_every_reply_quotes_the_command_message(monkeypatch):
    _setup(monkeypatch)
    monkeypatch.setattr(A, "run_audit", lambda *a, **k: {})
    monkeypatch.setattr(A, "format_summary", lambda r: "SUMMARY")
    import capitalguard.infrastructure.market.historical_ohlcv_provider as mod
    monkeypatch.setattr(mod, "BinanceHistoricalOhlcvProvider", lambda: object())
    upd, m = _update(111)
    _invoke(upd)
    assert len(m.kw) == 2 and all(k.get("do_quote") is True for k in m.kw)
    monkeypatch.delenv("GOLDEN_AUDIT_DATA_JSON")
    monkeypatch.delenv("GOLDEN_AUDIT_DATA_PATH", raising=False)
    upd2, m2 = _update(111)
    _invoke(upd2)
    assert m2.kw[0].get("do_quote") is True


def test_summary_lists_every_card_verdict_ids_only():
    from capitalguard.application.services.golden_replay_audit import format_summary
    rows = [{"post_id": 5, "verdict": "MATCH"}, {"post_id": 2, "verdict": "MATCH"}, {"post_id": 9, "verdict": "AMBIGUOUS"},
            {"post_id": 7, "verdict": "NOT_COMPARABLE"}, {"post_id": 3, "verdict": "MISMATCH", "reason": "R", "window_min": 10,
             "interval": "1m", "first_candle_offset_min": 0, "stated_tps": 0, "engine_tps": 0}]
    out = format_summary({"total": 5, "counts": {"MATCH": 2, "AMBIGUOUS": 1, "NOT_COMPARABLE": 1, "MISMATCH": 1}, "rows": rows})
    lines = out.splitlines()
    assert "Per card MATCH: 2 5" in lines
    assert "Per card AMBIGUOUS: 9" in lines
    assert "Per card NOT_COMPARABLE: 7" in lines
    assert "Per card MISMATCH: 3" in lines
    assert len(out) < 4000

# ---- boundary cases of the shared scan (scan_card), pinned for the audit and the MAE command ----

def _ec(i, high, low):
    return candle(i, high, low)


def test_entry_equal_to_candle_low_enters():
    out = A.engine_outcome(LONG, [_ec(0, 105, 100)])          # low == entry
    assert out.final == "NONE" and out.entry_offset_min == 0


def test_entry_equal_to_candle_high_enters():
    out = A.engine_outcome(LONG, [_ec(0, 100, 95)])           # high == entry
    assert out.final == "NONE" and out.entry_offset_min == 0


def test_entry_just_outside_the_range_does_not_enter():
    assert A.engine_outcome(LONG, [_ec(0, 105, 101)]).final == "NO_ENTRY"
    assert A.engine_outcome(LONG, [_ec(0, 99, 95)]).final == "NO_ENTRY"


def test_stop_candle_touching_a_target_hit_earlier_is_not_ambiguous():
    c = [_ec(0, 105, 99), _ec(1, 111, 100), _ec(2, 112, 89)]  # TP1 in candle 1; candle 2 stops AND re-touches TP1
    out = A.engine_outcome(LONG, c)
    assert out == A.Engine("STOP", 1, False)


def test_stop_candle_touching_a_new_target_is_ambiguous():
    c = [_ec(0, 105, 99), _ec(1, 111, 89)]                    # TP1 first touched in the stop candle
    out = A.engine_outcome(LONG, c)
    assert out.ambiguous and out.tps_hit == 0


def test_shared_scan_events_drive_both_the_audit_and_the_mae_events():
    from capitalguard.application.services import golden_replay_mae as M
    c = [_ec(0, 105, 99), _ec(1, 111, 100), _ec(2, 105, 89)]
    kinds = [e["type"] for e in A.scan_card(LONG, c).events]
    assert kinds == [e["type"] for e in M.card_events(LONG, c)] == ["ENTRY", "TP1", "SL"]
