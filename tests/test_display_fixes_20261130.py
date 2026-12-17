import asyncio
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest

from capitalguard.interfaces.telegram import forward_parsing_handler as fph
from capitalguard.interfaces.telegram import historical_forwarding_handler as hfh
from capitalguard.interfaces.telegram import presentation_adapter as pa


class _Bot:
    def __init__(self, reject_html=False):
        self.reject_html = reject_html
        self.sent = []

    async def edit_message_text(self, **kw):
        self.sent.append(("edit", kw))
        if kw.get("parse_mode") and self.reject_html:
            raise BadRequest("Can't parse entities: bad tag")
        return True

    async def send_message(self, **kw):
        self.sent.append(("send", kw))
        if kw.get("parse_mode") and self.reject_html:
            raise BadRequest("Can't parse entities: bad tag")
        return True


def test_edit_fallback_decodes_entities_and_strips_tags():
    bot = _Bot(reject_html=True)
    ok = asyncio.run(fph.smart_safe_edit(bot, 1, 2, text="<b>Error:</b> LONG targets must be &gt; Entry."))
    assert ok
    last = bot.sent[-1][1]
    assert last["text"] == "Error: LONG targets must be > Entry."
    assert last["parse_mode"] is None


def test_historical_send_uses_html_mode():
    bot = _Bot()
    asyncio.run(hfh._send_historical_html(bot, chat_id=1, text="<b>x</b>"))
    assert bot.sent[-1][1]["parse_mode"] == "HTML"


def test_historical_send_falls_back_to_clean_plain_text():
    bot = _Bot(reject_html=True)
    asyncio.run(hfh._send_historical_html(bot, chat_id=1, text="<b>a</b> &lt;b&gt; <code>c</code>"))
    plain = bot.sent[-1][1]
    assert plain["text"] == "a <b> c"
    assert "parse_mode" not in plain


@pytest.mark.parametrize("raw,expected", [
    ("FAILED", "تعذر إكمالها"),
    ("COMPLETED", "اكتملت"),
    ("PARTIAL_WINDOW", "جزئية"),
])
def test_replay_status_arabic(raw, expected):
    assert pa._replay_status_ar(raw) == expected


def test_replay_event_arabic():
    assert pa.replay_event_label("TP2") == "تحقّق الهدف الثاني"
    assert pa.replay_event_label("SL") == "بلوغ وقف الخسارة"


def test_unknown_status_is_kept_not_hidden():
    assert pa._replay_status_ar("WEIRD") == "WEIRD"
