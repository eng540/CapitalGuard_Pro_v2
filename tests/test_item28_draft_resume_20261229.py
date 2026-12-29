"""Item 28 (2026-12-29): wrong-draft resume after a direction-check rejection.

Witness: the preview a cancel/resume button belonged to was no longer the
active preview (replaced after the rejection), so cancel saved nothing yet
announced «مسودتك محفوظة», and resume silently opened the older draft in the
single saved slot with different values. The fix: drafts are saved under the
preview's pid identity, cancel/expiry announce a save only when one actually
happened, resume proves identity before opening (mismatch = explicit notice
naming the actually-saved draft, never a silent older open), and the WebApp
«تعديل القيم» button always has the text edit path beside it.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from capitalguard.interfaces.telegram import text_signal_handler as tsh

_UID = 9100777
_BTC = {"asset": "BTCUSDT", "side": "LONG", "entry": "60000", "stop_loss": "59000",
        "targets": [{"price": "61000", "close_percent": 100.0}], "market": "Futures",
        "leverage": 20}
_ETH = {"asset": "ETHUSDT", "side": "SHORT", "entry": "3000", "stop_loss": "3100",
        "targets": [{"price": "2900", "close_percent": 100.0}], "market": "Futures",
        "leverage": 10}


def _preview(reading=_BTC, **over):
    p = tsh.new_preview_state(f"{reading['asset']} text", dict(reading), 42, None)
    p["shares_choice"] = "as_written"
    p.update(over)
    return p


def _ctx(user_data):
    return SimpleNamespace(user_data=user_data, chat_data={},
                           bot=SimpleNamespace(username="b"))


def _cb(data):
    q = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock(),
                        message=SimpleNamespace(message_id=77, chat_id=_UID,
                                                reply_html=AsyncMock(
                                                    return_value=SimpleNamespace(message_id=888))),
                        from_user=SimpleNamespace(id=_UID))
    return SimpleNamespace(callback_query=q, message=None, effective_message=q.message,
                           effective_user=SimpleNamespace(id=_UID),
                           effective_chat=SimpleNamespace(id=_UID, type="private")), q


def _buttons(q):
    markup = q.edit_message_text.await_args.kwargs.get("reply_markup")
    if markup is None:
        return []
    return [b for row in markup.inline_keyboard for b in row]


def _run(data, ctx):
    upd, q = _cb(data)
    with patch.object(tsh, "send_creation_preview", new=AsyncMock()) as send:
        asyncio.run(tsh.text_signal_callback(upd, ctx))
    return q, send


def test_witness_mismatched_cancel_and_resume_never_open_older_draft():
    older = _preview(_ETH)
    ctx = _ctx({})
    assert tsh.save_draft(ctx, older) == older["pid"]
    # The announced preview was replaced after a direction-check rejection:
    # its cancel button now carries a pid that is not the active preview.
    replaced = _preview(_BTC)
    ctx.user_data[tsh.PREVIEW_KEY] = replaced
    q, send = _run(f"txtrec:no:{older['pid']}", ctx)
    text = q.edit_message_text.await_args.args[0]
    assert "تعذّر حفظ" in text and "مسودتك محفوظة" not in text
    assert _buttons(q) == []  # no misleading resume button
    assert ctx.user_data[tsh.SAVED_DRAFT_KEY]["asset"] == "ETHUSDT"
    # Resuming a pid that is not the saved identity: explicit notice naming
    # the actually-saved draft, nothing opened.
    q, send = _run("txtrec:resume:deadbeef0000", ctx)
    text = q.edit_message_text.await_args.args[0]
    assert "ليست هي المحفوظة" in text and "ETHUSDT" in text
    send.assert_not_awaited()
    assert [b.callback_data for b in _buttons(q)] == [f"txtrec:resume:{older['pid']}"]
    # Opening the named saved draft under its own identity works, same values.
    q, send = _run(f"txtrec:resume:{older['pid']}", ctx)
    send.assert_awaited_once()
    opened = send.await_args.args[2]
    assert opened["asset"] == "ETHUSDT" and opened["entry"] == "3000"


def test_matching_cancel_saves_under_pid_and_resume_reopens_same_values():
    p = _preview()
    ctx = _ctx({tsh.PREVIEW_KEY: p})
    q, _ = _run(f"txtrec:no:{p['pid']}", ctx)
    assert "مسودتك محفوظة" in q.edit_message_text.await_args.args[0]
    assert [b.callback_data for b in _buttons(q)] == [f"txtrec:resume:{p['pid']}"]
    assert ctx.user_data[tsh.SAVED_DRAFT_KEY]["pid"] == p["pid"]
    assert tsh.PREVIEW_KEY not in ctx.user_data
    q, send = _run(f"txtrec:resume:{p['pid']}", ctx)
    send.assert_awaited_once()
    opened = send.await_args.args[2]
    assert opened["asset"] == "BTCUSDT" and opened["entry"] == "60000"
    assert opened["pid"] != p["pid"]  # fresh preview, same values


def test_save_draft_identity_and_refusals():
    ctx = _ctx({})
    assert tsh.save_draft(ctx, _preview(review_only=True)) is None
    assert tsh.save_draft(ctx, _preview(source="forward")) is None
    assert tsh.SAVED_DRAFT_KEY not in ctx.user_data
    # Guided-creation drafts carry no preview pid: identity "saved" matches
    # the existing txtrec:resume:saved button and opens directly.
    assert tsh.save_draft(ctx, {"asset": "BTCUSDT", "raw_text": "x"}) == "saved"
    q, send = _run("txtrec:resume:saved", ctx)
    send.assert_awaited_once()
    assert send.await_args.args[2]["asset"] == "BTCUSDT"


def test_legacy_draft_without_pid_opens_only_via_generic_resume():
    ctx = _ctx({tsh.SAVED_DRAFT_KEY: {"asset": "ETHUSDT", "side": "SHORT",
                                      "raw_text": "old", "entry": "3000"}})
    q, send = _run("txtrec:resume:someoldpid00", ctx)
    send.assert_not_awaited()
    assert "ETHUSDT" in q.edit_message_text.await_args.args[0]
    assert [b.callback_data for b in _buttons(q)] == ["txtrec:resume:saved"]
    q, send = _run("txtrec:resume:saved", ctx)
    send.assert_awaited_once()


def test_expiry_announces_save_only_when_saved():
    stale = _preview()
    stale["issued_at"] = (datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat()
    ctx = _ctx({tsh.PREVIEW_KEY: stale})
    upd, q = _cb(f"txtrec:ed:values:{stale['pid']}")
    assert asyncio.run(tsh._guard_preview(q, ctx, stale["pid"])) is None
    assert "مسودتك محفوظة" in q.edit_message_text.await_args.args[0]
    assert [b.callback_data for b in _buttons(q)] == [f"txtrec:resume:{stale['pid']}"]
    # A stale forwarded preview is never saved: no saved claim, no button.
    stale_fwd = _preview(source="forward")
    stale_fwd["issued_at"] = stale["issued_at"]
    ctx = _ctx({tsh.PREVIEW_KEY: stale_fwd})
    upd, q = _cb(f"txtrec:ed:values:{stale_fwd['pid']}")
    assert asyncio.run(tsh._guard_preview(q, ctx, stale_fwd["pid"])) is None
    text = q.edit_message_text.await_args.args[0]
    assert "تعذّر حفظ" in text and "مسودتك محفوظة" not in text
    assert _buttons(q) == []
    assert tsh.SAVED_DRAFT_KEY not in ctx.user_data


def test_edit_values_text_path_always_beside_webapp():
    p = _preview()
    with patch.object(tsh, "_preview_form_url",
                      return_value="https://example.test/preview/values?draft=x"):
        buttons = [b for row in tsh.preview_keyboard(p).inline_keyboard for b in row]
    assert any(b.web_app is not None and "تعديل القيم" in b.text for b in buttons)
    assert any(b.callback_data == f"txtrec:ed:values:{p['pid']}" for b in buttons)
    with patch.object(tsh, "_preview_form_url", return_value=None):
        buttons = [b for row in tsh.preview_keyboard(p).inline_keyboard for b in row]
    assert any(b.callback_data == f"txtrec:ed:values:{p['pid']}" for b in buttons)
