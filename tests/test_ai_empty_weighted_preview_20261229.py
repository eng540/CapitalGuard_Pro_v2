import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from capitalguard.interfaces.telegram import text_signal_handler as tsh

WEIGHTED = "BTCUSDT LONG Futures Entry 1 48800 (60%) Entry 2 48400 (40%) SL 47900 TP1 49400 TP2 49900"


def _decision(stage, data=None, failure=None):
    return SimpleNamespace(stage=stage, data=data or {}, failure_class=failure)


def test_transient_failure_retried_once_then_weighted_preview(monkeypatch):
    good = _decision(True, {
        "asset": "BTCUSDT", "side": "LONG", "market": "FUTURES", "entry": "48800",
        "entry_kind": "LADDER", "stop_loss": "47900",
        "entry_levels": [{"price": "48800", "weight_pct": "60"},
                         {"price": "48400", "weight_pct": "40"}],
        "targets": [{"price": "49400", "close_percent": None},
                    {"price": "49900", "close_percent": None}],
    })
    read = AsyncMock(side_effect=[_decision(False, failure="AI_PROVIDER_UNAVAILABLE"), good])
    monkeypatch.setattr(tsh, "read_signal_text", read)
    preview = asyncio.run(tsh.build_preview_from_text(WEIGHTED, 1, 2, None))
    assert read.await_count == 2
    assert preview["asset"] == "BTCUSDT"
    assert preview["entry_terms"] == [{"price": "48800", "weight": "60"},
                                       {"price": "48400", "weight": "40"}]
    assert "reader_failure" not in preview


def test_persistent_failure_named_not_silent_empty(monkeypatch):
    read = AsyncMock(return_value=_decision(False, failure="AI_MALFORMED_OUTPUT"))
    monkeypatch.setattr(tsh, "read_signal_text", read)
    preview = asyncio.run(tsh.build_preview_from_text(WEIGHTED, 1, 2, None))
    assert read.await_count == 2  # one bounded retry, never a loop
    assert preview["reader_failure"] == "AI_MALFORMED_OUTPUT"
    card = tsh.render_preview_card(preview)
    assert "لم تكتمل قراءة الذكاء" in card
    assert "جواب الذكاء غير صالح الشكل" in card
    buttons = [b.callback_data for row in tsh.preview_keyboard(preview).inline_keyboard for b in row]
    assert any(str(b).startswith("txtrec:ai:") for b in buttons)


def test_no_signal_not_retried(monkeypatch):
    read = AsyncMock(return_value=_decision(False, failure="AI_NO_SIGNAL"))
    monkeypatch.setattr(tsh, "read_signal_text", read)
    preview = asyncio.run(tsh.build_preview_from_text(WEIGHTED, 1, 2, None))
    assert read.await_count == 1
    assert preview["reader_failure"] == "AI_NO_SIGNAL"


SAVED_DATE = "2026-12-29T07:30:00+00:00"


class _Card:
    """The failed preview card: records edits and any new-card sends."""

    message_id = 42

    def __init__(self):
        self.edits = []
        self.sent = []

    async def reply_html(self, text, **k):
        self.sent.append(text)
        return SimpleNamespace(message_id=99)


class _Query:
    def __init__(self, pid):
        self.data = f"txtrec:ai:{pid}"
        self.message = _Card()
        self.from_user = SimpleNamespace(id=1)
        self.answers = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append(text)

    async def edit_message_text(self, text, **k):
        self.message.edits.append((text, k))

    async def edit_message_reply_markup(self, **k):
        self.message.edits.append(("markup", k))


def _run_ai_callback(monkeypatch):
    """Drive txtrec:ai on a failed preview with a saved message_date."""
    failed = tsh.new_preview_state(WEIGHTED, {"reader_failure": "AI_PROVIDER_UNAVAILABLE"}, 7, None)
    failed["message_date"] = SAVED_DATE
    fresh = tsh.new_preview_state(WEIGHTED, {"asset": "BTCUSDT", "side": "LONG"}, 7, None)
    build = AsyncMock(return_value=fresh)
    monkeypatch.setattr(tsh, "build_preview_from_text", build)
    monkeypatch.setattr(tsh, "_is_analyst_user", lambda *a, **k: True)
    query = _Query(failed["pid"])
    update = SimpleNamespace(callback_query=query)
    context = SimpleNamespace(user_data={tsh.PREVIEW_KEY: failed})
    asyncio.run(tsh.text_signal_callback(update, context, None, SimpleNamespace(id=1)))
    return query, context, fresh, build


def test_reread_edits_failed_card_in_place_no_new_card(monkeypatch):
    query, context, fresh, _build = _run_ai_callback(monkeypatch)
    assert len(query.message.edits) == 1  # the same card is edited
    assert query.message.sent == []  # no second card with stale buttons left behind
    assert context.user_data[tsh.PREVIEW_KEY] is fresh
    assert fresh["card_message_id"] == 42  # bound to the edited card, not a new one
    edited_buttons = [b.callback_data for row in query.message.edits[0][1]["reply_markup"].inline_keyboard
                      for b in row if b.callback_data]
    assert all(fresh["pid"] in str(b) for b in edited_buttons)


def test_reread_passes_saved_message_date(monkeypatch):
    from datetime import datetime, timezone

    _query, _context, _fresh, build = _run_ai_callback(monkeypatch)
    build.assert_awaited_once()
    args = build.await_args.args
    assert args[0] == WEIGHTED and args[2] == 7
    # The saved original moment travels into the re-read (never None), so
    # MARKET/ZONE candle entry resolution keys off the right time.
    assert args[3] == datetime(2026, 12, 29, 7, 30, tzinfo=timezone.utc)
