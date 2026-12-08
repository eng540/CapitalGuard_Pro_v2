"""The confirmation card created from a text signal (txtrec:ok) must answer every button through the REAL registration
(Application.process_update), with and without the Redis-style persistence the live app uses. A failed card edit must alert
the user instead of leaving a button that looks dead."""
import asyncio
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from telegram import CallbackQuery, Chat, Message, User
from telegram import Update
from telegram.ext import Application, ExtBot

sys.path.insert(0, os.path.dirname(__file__))
import test_forward_text_draft_card_20261208 as base  # noqa: E402  (reuses its DB/auth wiring)
from capitalguard.domain.entities import UserType  # noqa: E402
from capitalguard.interfaces.api.main import RedisPersistence  # noqa: E402
from capitalguard.interfaces.telegram import conversation_handlers as ch  # noqa: E402
from capitalguard.interfaces.telegram import text_signal_handler as tsh  # noqa: E402
from capitalguard.interfaces.telegram.handlers import register_all_handlers  # noqa: E402


class FakeRedis:
    def __init__(self):
        self.h, self.k = {}, {}

    def get(self, k): return self.k.get(k)
    def set(self, k, v): self.k[k] = v
    def delete(self, k): self.k.pop(k, None); self.h.pop(k, None)
    def hget(self, n, k): return self.h.get(n, {}).get(k)
    def hset(self, n, k, v): self.h.setdefault(n, {})[k] = v
    def hgetall(self, n): return dict(self.h.get(n, {}))
    def hdel(self, n, k): self.h.get(n, {}).pop(k, None)


def _run(monkeypatch, db_session, persist, action, edit_fails=False, jq=False):
    builder = Application.builder().token("123456:TESTTOKEN")
    if persist:
        builder = builder.persistence(RedisPersistence(FakeRedis()))
    app = builder.build()
    register_all_handlers(app)
    now = datetime.now(timezone.utc)
    preview = tsh.new_preview_state("BTC long", {"asset": "BTCUSDT", "side": "LONG", "entry": Decimal("47000"),
                                                 "stop_loss": Decimal("46000"), "targets": [{"price": Decimal("48000")}]}, 5, now)
    preview.update(order_type="LIMIT", market="Futures")
    user, _ = base._wire(monkeypatch, db_session, app, preview)
    user.user_type = UserType.ANALYST
    db_session.flush()
    calls = []

    async def post(self, endpoint, data=None, *a, **k):
        calls.append((endpoint, str(data)))
        if edit_fails and endpoint == "editMessageText":
            from telegram.error import BadRequest
            raise BadRequest("Message can't be edited")
        return {"message_id": 99, "date": 0, "chat": {"id": 555, "type": "private"}} if endpoint in ("sendMessage", "editMessageText") else True
    monkeypatch.setattr(ExtBot, "_post", lambda self, endpoint, data=None, *a, **k: post(self, endpoint, data))
    monkeypatch.setattr(ch, "get_service", lambda c, n, t: type("S", (), {"get_cached_price": AsyncMock(return_value=47000.0)})())

    def cb(app, i, data):
        m = Message(message_id=99, date=now, chat=Chat(id=555, type="private"), from_user=User(id=1, first_name="b", is_bot=True))
        m.set_bot(app.bot)
        q = CallbackQuery(id=str(i), from_user=User(id=555, first_name="T", is_bot=False), chat_instance="x", data=data, message=m)
        q.set_bot(app.bot)
        return Update(update_id=i, callback_query=q)

    async def go():
        async with app:
            if jq:
                await app.job_queue.start()
            app.user_data[555][tsh.PREVIEW_KEY] = preview
            await app.process_update(cb(app, 2, f"txtrec:ok:{preview['pid']}"))
            token = app.user_data[555]["rec_creation_draft"]["token"][:12]
            calls.append(("MARK", "review"))
            await app.process_update(cb(app, 3, f"rec:{action}:{token}"))
            if jq:
                await app.job_queue.stop(wait=False)
    asyncio.run(go())
    return calls[[c[0] for c in calls].index("MARK"):]


@pytest.mark.parametrize("jq", [False, True])
@pytest.mark.parametrize("persist", [False, True])
@pytest.mark.parametrize("action,expected", [("cancel", "إلغاء العملية"), ("add_notes", "أضف ملاحظاتك"), ("choose_channels", "اختر القنوات")])
def test_every_review_button_changes_the_card_after_txtrec_ok(monkeypatch, db_session, persist, jq, action, expected):
    calls = _run(monkeypatch, db_session, persist, action, jq=jq)
    edits = [d for e, d in calls if e == "editMessageText"]
    assert edits and expected in edits[0], calls


@pytest.mark.parametrize("action", ["cancel", "add_notes", "choose_channels"])
def test_a_failed_card_edit_alerts_instead_of_looking_dead(monkeypatch, db_session, action):
    calls = _run(monkeypatch, db_session, True, action, edit_fails=True)
    alerts = [d for e, d in calls if e == "answerCallbackQuery" and "show_alert': True" in d]
    assert alerts and "تعذّر تحديث البطاقة" in alerts[0], calls
