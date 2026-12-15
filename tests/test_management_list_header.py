import pytest
from capitalguard.interfaces.telegram import management_handlers as mh


@pytest.mark.parametrize("lt,expected", [
    ("activated", "📋 <b>🚀 All active items</b>"),
    ("tracked", "📋 <b>📡 Tracked Analyst Signals</b>"),
])
def test_known_list_types_keep_titles(lt, expected):
    assert mh._list_header(lt) == expected


def test_unknown_list_type_is_escaped_not_raw_html():
    out = mh._list_header("<b>x</b>&<a href=\"u\">")
    assert "<a" not in out and "</b>x" not in out and "&amp;" in out and "&lt;" in out
    assert out.startswith("📋 <b>") and out.endswith("</b>") and out.count("<b>") == 1


import types
from capitalguard.interfaces.telegram.schemas import TypedCallback


async def _drive(monkeypatch, list_type):
    sent = []

    async def fake_edit(bot, chat_id, message_id, text=None, reply_markup=None, parse_mode="HTML"):
        sent.append(text)
        return True

    async def fake_kb(*a, **k):
        return None

    trade = types.SimpleNamespace(get_open_positions_for_user=lambda *a, **k: [],
                                  get_history_for_user=lambda *a, **k: [])
    monkeypatch.setattr(mh, "safe_edit_message", fake_edit)
    monkeypatch.setattr(mh, "build_open_recs_keyboard", fake_kb)
    monkeypatch.setattr(mh, "get_service", lambda ctx, name, cls: trade if name == "trade_service" else object())
    msg = types.SimpleNamespace(chat_id=1, message_id=2)
    upd = types.SimpleNamespace(callback_query=types.SimpleNamespace(message=msg))
    ctx = types.SimpleNamespace(bot=object())
    user = types.SimpleNamespace(id=1, telegram_user_id=1)
    cb = TypedCallback.parse(f"mgmt:show_list:{list_type}:1")
    await mh.PortfolioController.handle_list_navigation(upd, ctx, None, user, cb)
    return sent


@pytest.mark.asyncio
async def test_handler_hostile_list_type_reaches_edit_escaped(monkeypatch):
    sent = await _drive(monkeypatch, "<b>x</b>&<i>")
    assert len(sent) == 1
    assert "<i>" not in sent[0].lower() and "<b>x</b>" not in sent[0].lower() and "&lt;b&gt;" in sent[0].lower()
    assert sent[0].startswith("📋 <b>") and sent[0].endswith("</b>") and sent[0].count("<b>") == 1


@pytest.mark.asyncio
async def test_handler_watchlist_heading_matches_hub_scope(monkeypatch):
    sent = await _drive(monkeypatch, "watchlist")
    assert sent == ["📋 <b>👁️ All watchlist items</b>"]
