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


def test_chart_with_current_price_caption_gets_one_review_notice_and_nothing_is_staged(monkeypatch):
    e = Env(monkeypatch, CAPTION, ai=_no_signal, media=PHOTO, image=IMG_OK)
    e.run()
    assert e.staged == [] and e.discovered == [] and e.materialized == []
    assert len(e.replies) == 1
    msg = e.replies[0]
    assert "بالسعر الحالي" in msg and "لم تُشغّل محاكاة" in msg and "غير مؤكدة" in msg
    assert "NON_SIGNAL" not in msg and "AI_NO_SIGNAL" not in msg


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
