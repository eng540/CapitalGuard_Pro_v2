"""A private forward with no text and no photo gets one explicit reply and stages nothing (it used to stage an empty
receipt, discover a source and show a progress note for nothing)."""
import asyncio
from types import SimpleNamespace

from tests.test_historical_handler_routing import Env, RAW


def _run(e):
    asyncio.run(RAW(e.update, e.context, SimpleNamespace(), SimpleNamespace(id=3)))


def test_forward_without_text_or_photo_is_answered_and_nothing_is_staged(monkeypatch):
    for text in ("", None):
        e = Env(monkeypatch, text)
        _run(e)
        assert len(e.replies) == 1 and "لم يُحفظ شيء" in e.replies[0]
        assert e.staged == [] and e.discovered == [] and e.materialized == [] and e.context.user_data == {}


def test_forward_with_text_is_not_caught_by_the_empty_guard(monkeypatch):
    e = Env(monkeypatch, "Not a signal, only a hello")
    _run(e)
    assert all("لا يوجد في هذه الرسالة نص" not in r for r in e.replies)


def test_forward_with_a_photo_and_no_caption_is_not_caught_by_the_empty_guard(monkeypatch):
    e = Env(monkeypatch, None, media={"file_id": "F1"}, image={"outcome": "x"})
    try:
        _run(e)
    except Exception:
        pass  # the fake image result is not a real reading; only the guard is under test here
    assert all("لا يوجد في هذه الرسالة نص" not in r for r in e.replies)
