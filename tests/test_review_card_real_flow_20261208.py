"""The confirmation card created from a text signal (txtrec:ok) must answer every button through the REAL registration
(Application.process_update), with and without the Redis-style persistence the live app uses. A failed card edit must alert
the user instead of leaving a button that looks dead."""
import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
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
from capitalguard.config import settings  # noqa: E402
from capitalguard.infrastructure.market.card_quotes import CardObservedQuote  # noqa: E402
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


def _run(monkeypatch, db_session, persist, action, edit_fails=False, jq=False, via_editor=False, stale_state=None):
    builder = Application.builder().token("123456:TESTTOKEN")
    if persist:
        builder = builder.persistence(RedisPersistence(FakeRedis()))
    app = builder.build()
    register_all_handlers(app)
    now = datetime.now(timezone.utc)
    preview = tsh.new_preview_state("BTC long", {"asset": "BTCUSDT", "side": "LONG", "entry": Decimal("47000"),
                                                 "stop_loss": Decimal("46000"), "targets": [{"price": Decimal("48000")}]}, 5, now)
    preview["card_message_id"] = 99
    if not via_editor:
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
    creator = ch.CreationService.__new__(ch.CreationService)
    price_service = type("S", (), {"get_cached_price": AsyncMock(return_value=47000.0)})()
    creator.price_service = price_service
    creator.alert_service = SimpleNamespace(observed_card_quote=lambda asset, market: CardObservedQuote(
        asset, market, 'BINANCE_WS', Decimal('47000'), datetime.now(timezone.utc)))
    monkeypatch.setattr(ch, "get_service", lambda c, n, t: creator if n == "creation_service" else price_service)
    monkeypatch.setattr(ch, 'independent_read_session', lambda: nullcontext(db_session))
    monkeypatch.setattr(settings, 'API_KEY', 'isolated-real-flow-signing-fixture')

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
            if stale_state is not None:  # a creation conversation left in some earlier state in this process
                conv = next(h for h in app.handlers[0] if getattr(h, "name", None) == "recommendation_creation")
                conv._conversations[(555, 555)] = stale_state
            if via_editor:
                old_token = preview["pid"]
                await app.process_update(cb(app, 20, f"txtrec:ed:values:{old_token}"))
                chat = Chat(id=555, type="private")
                prompt = Message(message_id=99, date=now, chat=chat, from_user=User(id=1, first_name="b", is_bot=True))
                reply = Message(message_id=100, date=now, chat=chat,
                                from_user=User(id=555, first_name="T", is_bot=False), reply_to_message=prompt,
                                text="market=Futures\norder_type=MARKET\ntargets=48000@100")
                reply.set_bot(app.bot)
                await app.process_update(Update(update_id=21, message=reply))
                assert preview["pid"] != old_token and preview["market"] == "Futures" and preview["order_type"] == "MARKET"
                assert [endpoint for endpoint, _ in calls].count("editMessageText") == 1
                assert "rec_creation_draft" not in app.user_data[555]
            await app.process_update(cb(app, 2, f"txtrec:ok:{preview['pid']}"))
            if via_editor:
                # The editor chooses a type; it must not silently grant entry bounds. Use the
                # real market-prices conversation message to approve both explicit decimals.
                assert 'token' not in app.user_data[555][ch.DRAFT_KEY]
                band_terms = Message(message_id=101, date=now, chat=Chat(id=555, type='private'),
                                     from_user=User(id=555, first_name='T', is_bot=False),
                                     text='46000 46990 47010 48000@100')
                band_terms.set_bot(app.bot)
                await app.process_update(Update(update_id=22, message=band_terms))
                signed = app.user_data[555][ch.DRAFT_KEY][ch._MARKET_REVIEW_KEY]
                assert signed['preview']['entry'] == '47000' and signed['preview']['market_entry_band'] == {'min':'46990','max':'47010'}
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
    alerts = [d for e, d in calls if e == "sendMessage" and "تعذّر تحديث البطاقة" in d]   # a new message: the callback is already answered
    assert alerts, calls


@pytest.mark.parametrize("action,expected", [("cancel", "إلغاء العملية"), ("add_notes", "أضف ملاحظاتك"), ("choose_channels", "اختر القنوات")])
def test_review_buttons_after_choosing_futures_and_market_on_the_preview(monkeypatch, db_session, action, expected):
    calls = _run(monkeypatch, db_session, True, action, via_editor=True)
    edits = [d for e, d in calls if e == "editMessageText"]
    assert edits and expected in edits[0], calls


@pytest.mark.parametrize("state", [ch.SELECT_METHOD, ch.AWAIT_TEXT_INPUT, ch.AWAITING_ASSET, ch.AWAITING_SIDE, ch.AWAITING_TYPE,
                                   ch.AWAITING_PRICES, ch.AWAIT_SIGNAL_TEXT, ch.AWAITING_REVIEW, ch.AWAITING_NOTES, ch.AWAITING_CHANNELS])
def test_review_buttons_work_whatever_creation_state_was_left_in_the_process(monkeypatch, db_session, state):
    calls = _run(monkeypatch, db_session, True, "cancel", via_editor=True, stale_state=state)
    edits = [d for e, d in calls if e == "editMessageText"]
    assert edits and "إلغاء العملية" in edits[0], (state, calls)



# ---- the no-draft and token-mismatch branches, and the helper itself, through the same review_handler ----
def _unwrap_fn(fn):
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _direct(user_data, data, edit_fails=False):
    from types import SimpleNamespace
    q = SimpleNamespace(id="q1", data=data, answer=AsyncMock(), message=SimpleNamespace(reply_text=AsyncMock()),
                        edit_message_text=AsyncMock(side_effect=RuntimeError("edit failed") if edit_fails else None))
    upd = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=1), message=None)
    ctx = SimpleNamespace(user_data=user_data, bot=None)
    ch.update_creation_activity(ctx)                                 # a live session: the timeout branch must not answer first
    r = asyncio.run(_unwrap_fn(ch.review_handler)(upd, ctx, None, SimpleNamespace(id=1)))
    return q, r


def test_no_draft_says_the_session_ended_and_never_reads_a_token():
    q, r = _direct({}, "rec:cancel:abc", edit_fails=False)
    assert "انتهت الجلسة" in q.edit_message_text.await_args.kwargs["text"] and r == ch.ConversationHandler.END
    assert q.edit_message_text.await_count == 1                     # forcing _draft_present True would fall through to the token read / generic error


def test_a_draft_without_a_token_counts_as_no_draft():
    q, _ = _direct({ch.DRAFT_KEY: {"asset": "X"}}, "rec:cancel:abc")
    assert "انتهت الجلسة" in q.edit_message_text.await_args.kwargs["text"]


@pytest.mark.parametrize("data,draft", [("rec:cancel:abc", {}), ("rec:cancel:WRONGTOKEN12", {"token": "RIGHTTOKEN123456"})])
def test_failed_edit_in_the_no_draft_and_token_mismatch_branches_alerts(data, draft):
    q, _ = _direct({ch.DRAFT_KEY: draft} if draft else {}, data, edit_fails=True)
    q.message.reply_text.assert_awaited_once()
    assert "تعذّر تحديث البطاقة" in q.message.reply_text.await_args.args[0]


class _Q:
    def __init__(self, exc):
        self._exc = exc
        self.message = type("M", (), {"reply_text": AsyncMock()})()

    async def edit_message_text(self, **kw):
        if self._exc is not None:
            raise self._exc


def _run_safe_edit(exc):
    q = _Q(exc)
    ok = asyncio.run(ch.safe_edit_message(q, text="x"))
    return ok, q.message.reply_text


def test_message_is_not_modified_is_success_and_sends_no_alert():
    from telegram.error import BadRequest
    ok, reply = _run_safe_edit(BadRequest("Message is not modified: specified new message content is exactly the same"))
    assert ok is True
    reply.assert_not_called()


def test_other_bad_request_and_other_errors_return_false_and_alert_once():
    from telegram.error import BadRequest
    for exc in (BadRequest("Message to edit not found"), RuntimeError("boom")):
        ok, reply = _run_safe_edit(exc)
        assert ok is False
        assert reply.await_count == 1


def test_a_successful_edit_sends_no_alert():
    ok, reply = _run_safe_edit(None)
    assert ok is True
    reply.assert_not_called()
