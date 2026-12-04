"""A chart photo whose caption says 'enter at the current price' (no number): one precise review notice, no simulation;
and a caption that was not a signal never leaves its empty reading as the record beside the image's values."""
from types import SimpleNamespace

from capitalguard.interfaces.telegram import historical_forwarding_handler as h
from tests.test_historical_handler_routing import Env, PHOTO, IMG_OK

CAPTION = "SOLUSDT / الدخول بالسعر الحالي / الوقف فريم يوم"
NO_SIGNAL = {"status": "error", "parser_path_used": "failed"}


async def _no_signal(text):
    return NO_SIGNAL


def test_caption_wording_detection():
    for t in [CAPTION, "Entry: CMP", "enter at market", "entry now", "دخول بسعر السوق", "Current price entry"]:
        assert h.caption_states_current_price_entry(t), t
    for t in ["", None, "Entry: 100", "BTC long, target now reached", "TEST ONLY verification message"]:
        assert not h.caption_states_current_price_entry(t), t


def _patch_price(monkeypatch, value):
    async def fake(raw_text, post_time, symbols=None):
        fake.calls.append((raw_text, post_time, symbols))
        return value
    fake.calls = []
    monkeypatch.setattr(h, "market_entry_price", fake)
    return fake


def test_chart_with_current_price_caption_and_no_candle_gets_one_review_notice(monkeypatch):
    _patch_price(monkeypatch, None)
    e = Env(monkeypatch, CAPTION, ai=_no_signal, media=PHOTO, image=IMG_OK)
    e.run()
    assert e.staged == [] and e.discovered == [] and e.materialized == []
    assert len(e.replies) == 1
    msg = e.replies[0]
    assert "بالسعر الحالي" in msg and "لم تُشغّل محاكاة" in msg and "غير مؤكدة" in msg
    assert "NON_SIGNAL" not in msg and "AI_NO_SIGNAL" not in msg


def test_chart_with_current_price_caption_enters_at_the_post_time_candle_price_not_the_picture_number(monkeypatch):
    me = {"price": "101.9", "source": "POST_TIME_CANDLE", "asset": "ETHUSDT", "market": "FUTURES", "at": "2026-09-04T22:46:00+00:00"}
    fake = _patch_price(monkeypatch, me)
    e = Env(monkeypatch, CAPTION, ai=_no_signal, media=PHOTO, image=IMG_OK)   # the picture says entry 100
    e.run()
    assert e.discovered == [1] and len(e.materialized) == 1
    got = e.materialized[0]
    assert got["data"]["entry"] == "101.9" and got["market_entry"] == me   # not the 100 read from the picture
    assert fake.calls[-1][2] == ["ETHUSDT"]


def test_chart_with_a_non_signal_caption_drops_the_caption_only_record(monkeypatch):
    stored = []
    monkeypatch.setattr(h, "store_record", lambda *a, **k: stored.append(a[2]) or h.WRITTEN)
    e = Env(monkeypatch, "my chart for today", ai=_no_signal, media=PHOTO, image=IMG_OK)
    e.run()
    assert e.discovered == [1] and e.materialized == [IMG_OK]
    assert stored == []   # no "reader did not complete" record rides along with the image's values


def test_text_with_a_priced_entry_is_unchanged(monkeypatch):
    async def ok(text):
        return {"status": "success", "data": {"asset": "ETHUSDT", "side": "LONG", "entry": 100, "stop_loss": 90, "targets": [{"price": 110}]}}
    e = Env(monkeypatch, "eth long entry 100 stop 90 target 110", ai=ok)
    e.run()
    assert len(e.staged) == 1
