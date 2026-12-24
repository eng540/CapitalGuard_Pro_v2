"""Outcome delivery of the immediate management actions.

CONTRACT under test (this is the code contract, confirmed by these tests): the handler answers the callback once with
"جارٍ التنفيذ…" and delivers the ACTION OUTCOME exactly once as a normal bot message (static text, no parse mode). The
outcome does not depend on a second answer of the same callback query. A failed outcome send or a failed panel refresh
is logged by exception type only and never turns a committed action into a reported failure; the refresh is still tried.

NOT asserted here: what Telegram does with a second answerCallbackQuery. The 'rejects' and 'ignores' queries below are
MODELS of the two possibilities, used only to show the outcome does not depend on either.

Real LifecycleService, repository, task registry and SQLite rows are used for BE; only the Binance price, the query and
the bot object are fakes."""
import logging
import types
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.models import PublicationDelivery, RecommendationEvent
from capitalguard.infrastructure.db.repository import RecommendationRepository
from capitalguard.interfaces.telegram import management_handlers as mh
from capitalguard.interfaces.telegram.schemas import TypedCallback

from tests.test_reconcile_independent_session import _make_rec, registry  # noqa: F401  (real registry fixture, DB cleanup)

pytestmark = pytest.mark.asyncio

BE_BEYOND = "❌ القيمة غير صالحة لهذا الحقل؛ راجع القيمة الحالية والمثال ثم أعد المحاولة. لم يتغيّر شيء."  # D Arabic private face


class _Query:
    """Records answer calls. strict_second=True MODELS the hypothesis that a second answer is rejected; it is a model."""
    def __init__(self, strict_second=False):
        self.calls = []
        self.strict_second = strict_second  # MODEL: a second answer raises
        self.message = types.SimpleNamespace(chat_id=424242, message_id=1)

    async def answer(self, text=None, show_alert=False, **k):
        self.calls.append((text, bool(show_alert)))
        if self.strict_second and len(self.calls) > 1:
            raise RuntimeError("model: second answer rejected")


def _wire(registry, monkeypatch, price):
    s = registry()
    repo = RecommendationRepository()
    rec = _make_rec(s, 7900)
    outbox = PublicationOutboxService(repo, MagicMock())
    alert = AlertService(MagicMock(), MagicMock(), repo, MagicMock())
    alert.schedule_rebuild_index = lambda: True

    async def live(asset, market):
        return price
    alert.price_service = types.SimpleNamespace(get_binance_live_price=live)
    life = LifecycleService(repo=repo, notifier=MagicMock(), outbox_service=outbox)
    life.alert_service = alert
    monkeypatch.setattr(mh, "get_service", lambda ctx, name, cls: life if name == "lifecycle_service" else object())
    shown = []

    async def show_position(*a, **k):
        shown.append(1)
    monkeypatch.setattr(mh.PortfolioController, "show_position", staticmethod(show_position))
    return s, rec, shown


def _state(s, rec_id):
    s.expire_all()
    events = [e.event_type for e in s.query(RecommendationEvent).filter_by(recommendation_id=rec_id)]
    rows = s.query(PublicationDelivery).filter_by(recommendation_id=rec_id).count()
    return events, rows



SECRET = "sk-test-SECRET-payload"
CHAT = 424242  # the callback message's chat; deliberately not 1 and not a round number


def _only_ack_then_one_message(q, bot, text):
    """Callback answers and bot messages are different streams: the query only ever got the ack, and the outcome went
    to the bot as ONE message addressed to the callback message's chat."""
    assert q.calls == [("جارٍ التنفيذ…", False)]
    assert [t for t, _ in bot.sent] == [text]
    assert bot.chat_ids == [CHAT]
    assert all(text not in (c[0] or "") for c in q.calls)


class _Bot:
    username = "b"

    def __init__(self, fail=False, fail_first_only=False):
        self.sent = []
        self.chat_ids = []  # chat_id of every ATTEMPTED send, in order
        self.fail = fail
        self.fail_first_only = fail_first_only
        self.attempts = 0

    async def send_message(self, chat_id=None, text=None, **k):
        self.attempts += 1
        self.chat_ids.append(chat_id)
        if self.fail or (self.fail_first_only and self.attempts == 1):
            raise RuntimeError(SECRET)
        self.sent.append((text, k))


async def _run(query, s, rec_id, bot, action=None):
    cb = TypedCallback.parse(f"mgmt:{(action or mh.ManagementAction.MOVE_TO_BE.value)}:{rec_id}")
    upd = types.SimpleNamespace(callback_query=query)
    ctx = types.SimpleNamespace(bot_data={}, user_data={}, bot=bot)
    user = types.SimpleNamespace(id=1, telegram_user_id=7900)
    await mh.PortfolioController.handle_immediate_action(upd, ctx, s, user, cb)


async def test_refusal_is_delivered_once_as_a_message_and_writes_nothing(registry, monkeypatch):
    s, rec, shown = _wire(registry, monkeypatch, Decimal("60044"))
    before = _state(s, rec.id)
    q, bot = _Query(), _Bot()
    await _run(q, s, rec.id, bot)
    assert _state(s, rec.id) == before, "refusal: no event, no outbox row"
    s.expire_all()
    assert s.get(type(rec), rec.id).stop_loss == Decimal("59565")
    _only_ack_then_one_message(q, bot, BE_BEYOND)
    assert all("parse_mode" not in k for _, k in bot.sent)
    assert shown == []


async def test_outcome_does_not_depend_on_the_second_answer_model_rejects(registry, monkeypatch):
    s, rec, shown = _wire(registry, monkeypatch, Decimal("60044"))
    q, bot = _Query(strict_second=True), _Bot()
    await _run(q, s, rec.id, bot)  # must not raise
    assert [t for t, _ in bot.sent] == [BE_BEYOND] and bot.chat_ids == [CHAT]


async def test_outcome_does_not_depend_on_the_second_answer_model_ignores(registry, monkeypatch):
    s, rec, shown = _wire(registry, monkeypatch, Decimal("60044"))
    q, bot = _Query(), _Bot()  # an ignoring transport: answers are accepted and never shown
    await _run(q, s, rec.id, bot)
    assert [t for t, _ in bot.sent] == [BE_BEYOND]


async def test_refusal_send_failure_is_typed_logged_and_does_not_escape(registry, monkeypatch, caplog):
    s, rec, shown = _wire(registry, monkeypatch, Decimal("60044"))
    q, bot = _Query(), _Bot(fail=True)
    with caplog.at_level(logging.DEBUG):
        await _run(q, s, rec.id, bot)
    assert SECRET not in caplog.text and "RuntimeError" in caplog.text
    assert _state(s, rec.id)[0].count("SL_UPDATED") == 0


async def test_unexpected_error_text_is_generic_and_never_leaks_the_payload(registry, monkeypatch, caplog):
    s, rec, shown = _wire(registry, monkeypatch, Decimal("60044"))

    async def boom(*a, **k):
        raise RuntimeError(SECRET)
    monkeypatch.setattr(LifecycleService, "move_sl_to_breakeven_async", boom)
    q, bot = _Query(), _Bot()
    with caplog.at_level(logging.DEBUG):
        await _run(q, s, rec.id, bot)
    _only_ack_then_one_message(q, bot, "❌ حدث خطأ غير متوقع؛ لم يُجزم بتطبيق التغيير. راجع القيمة الحالية قبل التكرار.")
    assert SECRET not in caplog.text and all(SECRET not in str(c) for c in q.calls)


async def test_success_is_delivered_once_and_the_panel_is_refreshed(registry, monkeypatch):
    s, rec, shown = _wire(registry, monkeypatch, Decimal("60300"))
    q, bot = _Query(), _Bot()
    await _run(q, s, rec.id, bot)
    assert _state(s, rec.id)[0].count("SL_UPDATED") == 1
    _only_ack_then_one_message(q, bot, "🛡️ نُقل الوقف إلى نقطة التعادل.")
    assert shown == [1]


async def test_success_send_failure_keeps_the_commit_is_not_reported_as_failure_and_still_refreshes(registry, monkeypatch, caplog):
    s, rec, shown = _wire(registry, monkeypatch, Decimal("60300"))
    q, bot = _Query(), _Bot(fail=True)
    with caplog.at_level(logging.DEBUG):
        await _run(q, s, rec.id, bot)
    assert _state(s, rec.id)[0].count("SL_UPDATED") == 1, "the committed stop move stays"
    assert bot.sent == [], "no failure message was sent in its place"
    assert shown == [1], "the refresh is still attempted"
    assert SECRET not in caplog.text and "RuntimeError" in caplog.text


async def test_success_refresh_failure_is_not_reported_as_a_failed_action(registry, monkeypatch, caplog):
    s, rec, shown = _wire(registry, monkeypatch, Decimal("60300"))

    async def bad_show(*a, **k):
        raise RuntimeError(SECRET)
    monkeypatch.setattr(mh.PortfolioController, "show_position", staticmethod(bad_show))
    q, bot = _Query(), _Bot()
    with caplog.at_level(logging.DEBUG):
        await _run(q, s, rec.id, bot)
    assert _state(s, rec.id)[0].count("SL_UPDATED") == 1
    assert [t for t, _ in bot.sent] == ["🛡️ نُقل الوقف إلى نقطة التعادل."], "success text only; no error text"
    assert SECRET not in caplog.text and "RuntimeError" in caplog.text


# ---- partial close (fake lifecycle: the service call itself is not under test) ----

def _partial_env(monkeypatch, price, fail_close=False, bad_show=False):
    rec = types.SimpleNamespace(asset="BTC", market="Futures")
    calls = []

    class Life:
        repo = types.SimpleNamespace(get=lambda s, i: rec)

        async def partial_close_async(self, *a, **k):
            calls.append("partial")
            if fail_close:
                raise RuntimeError(SECRET)

    class Price:
        async def get_cached_price(self, *a, **k):
            return price
    monkeypatch.setattr(mh, "get_service", lambda c, name, *a, **k: Life() if name == "lifecycle_service" else Price())
    shown = []

    async def show(*a, **k):
        shown.append(1)
        if bad_show:
            raise RuntimeError(SECRET)
    monkeypatch.setattr(mh.PortfolioController, "show_position", staticmethod(show))
    return calls, shown


async def _partial(bot, q, pct="25"):
    upd = types.SimpleNamespace(callback_query=q)
    ctx = types.SimpleNamespace(bot_data={}, user_data={}, bot=bot)
    await mh.PortfolioController.handle_partial_close_fixed(upd, ctx, None, types.SimpleNamespace(id=1, telegram_user_id=1), TypedCallback("rec", "pc", ["1", pct]))


@pytest.mark.parametrize("raw,shown_pct", [("50", "50"), ("100", "100"), ("12.5", "12.5"), ("12.50", "12.5"), ("025", "25"), ("1E+2", "100")])
async def test_partial_close_success_exact_percentage_text_and_recipient(monkeypatch, raw, shown_pct):
    calls, shown = _partial_env(monkeypatch, 60000)
    q, bot = _Query(), _Bot()
    await _partial(bot, q, raw)
    assert calls == ["partial"] and shown == [1]
    _only_ack_then_one_message(q, bot, f"✅ أُغلق {shown_pct}% من المركز بسعر السوق.")


async def test_partial_close_success_survives_send_and_refresh_failures(monkeypatch, caplog):
    calls, shown = _partial_env(monkeypatch, 60000, bad_show=True)
    q, bot = _Query(), _Bot(fail=True)
    with caplog.at_level(logging.DEBUG):
        await _partial(bot, q)
    assert calls == ["partial"] and shown == [1] and bot.sent == [] and bot.chat_ids == [CHAT]
    assert SECRET not in caplog.text


async def test_partial_close_refusal_without_a_price_is_a_message_and_does_not_close(monkeypatch):
    calls, shown = _partial_env(monkeypatch, None)
    q, bot = _Query(), _Bot()
    await _partial(bot, q)
    assert calls == [] and shown == []
    _only_ack_then_one_message(q, bot, "❌ السعر الحي الموثّق غير متاح الآن؛ لم يُنفَّذ الإجراء. لم يتغيّر شيء.")


async def test_partial_close_unexpected_error_is_generic(monkeypatch, caplog):
    calls, shown = _partial_env(monkeypatch, 60000, fail_close=True)
    q, bot = _Query(), _Bot()
    with caplog.at_level(logging.DEBUG):
        await _partial(bot, q)
    _only_ack_then_one_message(q, bot, "❌ حدث خطأ غير متوقع؛ لم يُجزم بتطبيق التغيير. راجع القيمة الحالية قبل التكرار.")
    assert shown == [] and SECRET not in caplog.text


# ---- close at market (fake lifecycle) ----

def _close_env(monkeypatch, price, fail_close=False):
    rec = types.SimpleNamespace(asset="BTC", market="Futures")
    calls = []

    class Life:
        repo = types.SimpleNamespace(get=lambda s, i: rec)

        async def close_recommendation_async(self, *a, **k):
            calls.append("close")
            if fail_close:
                raise RuntimeError(SECRET)

    class Price:
        async def get_cached_price(self, *a, **k):
            return price
    monkeypatch.setattr(mh, "get_service", lambda c, name, *a, **k: Life() if name == "lifecycle_service" else Price())
    shown = []

    async def show(*a, **k):
        shown.append(1)
    monkeypatch.setattr(mh.PortfolioController, "show_position", staticmethod(show))
    return calls, shown


async def test_close_market_success_message_recipient_then_refresh(monkeypatch):
    calls, shown = _close_env(monkeypatch, 60000)
    q, bot = _Query(), _Bot()
    await _run(q, None, 1, bot, action=mh.ManagementAction.CLOSE_MARKET.value)
    assert calls == ["close"] and shown == [1]
    _only_ack_then_one_message(q, bot, "✅ أُغلقت التوصية بسعر السوق.")


async def test_close_market_refusal_without_a_price_does_not_close_and_messages_the_chat(monkeypatch):
    calls, shown = _close_env(monkeypatch, None)
    q, bot = _Query(), _Bot()
    await _run(q, None, 1, bot, action=mh.ManagementAction.CLOSE_MARKET.value)
    assert calls == [] and shown == []
    _only_ack_then_one_message(q, bot, "❌ السعر الحي الموثّق غير متاح الآن؛ لم يُنفَّذ الإجراء. لم يتغيّر شيء.")


async def test_close_market_unexpected_error_is_generic_and_messages_the_chat(monkeypatch, caplog):
    calls, shown = _close_env(monkeypatch, 60000, fail_close=True)
    q, bot = _Query(), _Bot()
    with caplog.at_level(logging.DEBUG):
        await _run(q, None, 1, bot, action=mh.ManagementAction.CLOSE_MARKET.value)
    _only_ack_then_one_message(q, bot, "❌ حدث خطأ غير متوقع؛ لم يُجزم بتطبيق التغيير. راجع القيمة الحالية قبل التكرار.")
    assert shown == [] and SECRET not in caplog.text


async def test_success_send_failure_never_triggers_a_second_failure_message(registry, monkeypatch):
    """Only the FIRST send fails: if the handler tried to report a failure it would succeed and show up in bot.sent."""
    s, rec, shown = _wire(registry, monkeypatch, Decimal("60300"))
    q, bot = _Query(), _Bot(fail_first_only=True)
    await _run(q, s, rec.id, bot)
    assert bot.attempts == 1 and bot.sent == [] and bot.chat_ids == [CHAT]
    assert _state(s, rec.id)[0].count("SL_UPDATED") == 1 and shown == [1]


async def test_two_ordered_lifecycle_closes_do_not_wait_for_unused_outbox_card_quote(registry):
    import asyncio
    from unittest.mock import AsyncMock

    s = registry()
    first = _make_rec(s, 7901)
    second = _make_rec(s, 7902)
    rec_ids = [first.id, second.id]
    repo = RecommendationRepository()
    notifier = MagicMock()
    life = LifecycleService(repo, notifier, outbox_service=PublicationOutboxService(repo, notifier))
    gate = asyncio.Event()

    async def stalled_quote(*args, **kwargs):
        await gate.wait()
        return Decimal('123')

    price = AsyncMock(side_effect=stalled_quote)
    life.alert_service = types.SimpleNamespace(
        price_service=types.SimpleNamespace(get_cached_price=price),
        remove_single_trigger=AsyncMock(), note_committed_mutation=MagicMock(),
    )

    async def drive():
        for rec_id in rec_ids:
            await life.close_recommendation_async(
                rec_id, None, Decimal('59560'), s, reason='SL_HIT', rebuild_alerts=False,
            )

    await asyncio.wait_for(drive(), timeout=1)
    price.assert_not_awaited()
    with s.bind.connect() as conn:
        for rec_id, analyst_chat in zip(rec_ids, (7901, 7902)):
            assert conn.execute(RecommendationEvent.__table__.select().where(
                RecommendationEvent.recommendation_id == rec_id,
                RecommendationEvent.event_type == 'FINAL_CLOSE',
            )).one()
            operations = conn.execute(PublicationDelivery.__table__.select().where(
                PublicationDelivery.recommendation_id == rec_id,
            )).all()
            # Outputs-C: channel close + card update + the analyst's
            # durable private notice in the same box.
            assert {row.operation for row in operations} == {
                'CLOSE', 'UPDATE', 'FOLLOWER_NOTICE'}
            private = [row for row in operations if row.operation == 'FOLLOWER_NOTICE']
            assert len(private) == 1
            assert private[0].telegram_channel_id == analyst_chat
            assert 'توصيتك' in private[0].payload_json['text']
