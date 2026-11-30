"""F-48: one parse mode per message. Review/error cards use HTML with escaped values; no Markdown tokens."""
import types

import pytest

from capitalguard.interfaces.telegram import forward_parsing_handler as fph
from capitalguard.interfaces.telegram import conversation_handlers as ch

HOSTILE = "Chan_<b>x</b>&*[`_~"


def _ctx(data):
    return types.SimpleNamespace(user_data=data, bot=object())


async def _run_correction(monkeypatch, field, text, channel):
    sent = []

    async def fake_edit(bot, chat_id, message_id, text=None, reply_markup=None, parse_mode=None, **k):
        sent.append({"text": text, "parse_mode": parse_mode})
        return True

    async def delete():
        return None

    monkeypatch.setattr(fph, "smart_safe_edit", fake_edit)
    monkeypatch.setattr(fph, "get_service", lambda *a, **k: types.SimpleNamespace(_validate_recommendation_data=lambda **k: None))
    data = {
        fph.EDITING_FIELD_KEY: field,
        fph.CURRENT_EDIT_DATA_KEY: {"asset": "BTC", "side": "LONG", "entry": 1, "stop_loss": 1, "targets": []},
        fph.ORIGINAL_MESSAGE_ID_KEY: 5,
        fph.FORWARD_AUDIT_DATA_KEY: {"channel_info": {"title": channel}},
    }
    upd = types.SimpleNamespace(message=types.SimpleNamespace(text=text, delete=delete),
                                effective_chat=types.SimpleNamespace(id=1), effective_user=types.SimpleNamespace(id=1))
    await __import__("inspect").unwrap(fph.correction_value_handler)(upd, _ctx(data), None, None)
    return sent


@pytest.mark.asyncio
async def test_value_updated_card_is_html_with_escaped_channel(monkeypatch):
    sent = await _run_correction(monkeypatch, "asset", "eth", HOSTILE)
    assert len(sent) == 1 and sent[0]["parse_mode"] == "HTML"
    t = sent[0]["text"]
    assert "<b>Source:</b> <code>Chan_&lt;b&gt;x&lt;/b&gt;&amp;*[`_~</code>" in t
    assert "<b>x</b>" not in t and "\\" not in t


@pytest.mark.asyncio
async def test_invalid_input_card_is_html_without_markdown_tokens(monkeypatch):
    sent = await _run_correction(monkeypatch, "side", "SIDEWAYS", HOSTILE)
    assert len(sent) == 1 and sent[0]["parse_mode"] == "HTML"
    t = sent[0]["text"]
    assert "**" not in t and t.startswith("⚠️ <b>Invalid Input:</b> Side must be LONG or SHORT.")
    assert "<b>Side</b>" in t or "<b>side</b>" in t.lower()


@pytest.mark.asyncio
async def test_partial_percent_error_card_escapes_and_has_no_markdown(monkeypatch):
    sent = []

    class Bot:
        async def edit_message_text(self, **k):
            sent.append(k)

    def boom(_):
        raise ValueError("<i>bad</i>&")

    async def delete():
        return None

    async def no_timeout(*a, **k):
        return False

    monkeypatch.setattr(ch, "parse_number", boom)
    monkeypatch.setattr(ch, "handle_timeout", no_timeout)
    data = {ch.PARTIAL_CLOSE_REC_ID_KEY: 7, ch.ORIGINAL_MESSAGE_CHAT_ID_KEY: 1, ch.ORIGINAL_MESSAGE_MESSAGE_ID_KEY: 2}
    ctx = types.SimpleNamespace(user_data=data, bot=Bot())
    upd = types.SimpleNamespace(message=types.SimpleNamespace(text="x", delete=delete))
    await __import__("inspect").unwrap(ch.partial_close_percent_received)(upd, ctx, None, None)
    t = sent[-1]["text"]
    assert sent[-1]["parse_mode"] == "HTML"
    assert "**" not in t and "<i>" not in t and "bad" not in t and ch._GENERIC_USER_ERROR in t and t.startswith("⚠️ <b>Invalid Percentage:</b>")
