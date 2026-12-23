"""A channel forward sent while /link_channel awaits it must reach the linking conversation, not historical staging.
Without a link wait it reaches the one historical entry handler (plan stage 3:
historical_forward_entry_handler routes declared staging vs Direct)."""
from datetime import datetime, timezone

from telegram import Chat, Message, MessageOriginChannel, Update, User
from telegram.ext import Application, ConversationHandler

from capitalguard.interfaces.telegram import channel_linking_handler as cl
from capitalguard.interfaces.telegram import historical_forwarding_handler as hf
from capitalguard.interfaces.telegram.handlers import register_all_handlers


def _app():
    app = Application.builder().token("123456:TESTTOKENNOTREAL").build()
    register_all_handlers(app)
    return app


def _forward_update():
    u = User(id=9100001, first_name="t", is_bot=False)
    priv = Chat(id=9100001, type="private")
    ch = Chat(id=-1009999999999, type="channel", title="T")
    now = datetime.now(timezone.utc)
    m = Message(message_id=1, date=now, chat=priv, from_user=u, text="TEST non-signal check",
                forward_origin=MessageOriginChannel(date=now, chat=ch, message_id=5))
    return Update(update_id=1, message=m)


def _first_group0_match(app, upd):
    for h in app.handlers[0]:
        r = h.check_update(upd)
        if r:
            return h
    return None


def _link_conv(app):
    return next(h for h in app.handlers[0] if isinstance(h, ConversationHandler) and h.name == "channel_linking_conversation")


def test_forward_during_link_wait_goes_to_the_linking_conversation():
    app = _app()
    upd = _forward_update()
    _link_conv(app)._conversations[(9100001, 9100001)] = cl.AWAITING_CHANNEL_FORWARD
    assert _first_group0_match(app, upd) is _link_conv(app)


def test_forward_without_link_wait_still_reaches_historical_staging():
    app = _app()
    h = _first_group0_match(app, _forward_update())
    assert h is not None and getattr(h, "callback", None) is not None
    assert h.callback.__name__ == "historical_forward_entry_handler"
