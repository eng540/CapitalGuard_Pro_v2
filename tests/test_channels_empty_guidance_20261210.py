"""The empty /channels reply tells the analyst how to link a channel (Arabic, names /link_channel)."""
from capitalguard.interfaces.telegram import commands


def test_empty_channels_text_guides_to_link_channel():
    text = commands.CHANNELS_EMPTY_TEXT
    assert "/link_channel" in text
    assert "No channels linked" not in text
    assert "لا توجد قنوات" in text


def test_channels_cmd_uses_the_guidance_text():
    import inspect
    assert "CHANNELS_EMPTY_TEXT" in inspect.getsource(commands.channels_cmd)


def test_empty_group_lists_both_linking_steps_in_bot_private_chat():
    import asyncio
    import inspect
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    group = SimpleNamespace(type="supergroup", id=-100555)
    message = SimpleNamespace(chat=group, reply_html=AsyncMock())
    update = SimpleNamespace(effective_chat=group, message=message)
    session = MagicMock()
    session.query.return_value.filter.return_value.order_by.return_value.all.return_value = []
    asyncio.run(inspect.unwrap(commands.channels_cmd)(update, MagicMock(), session, SimpleNamespace(id=7)))
    message.reply_html.assert_awaited_once()
    text = message.reply_html.await_args.args[0]
    assert "في محادثتك الخاصة مع البوت" in text and "/link_channel" in text and "أعد توجيه" in text
    assert "هذه المحادثة" not in text
