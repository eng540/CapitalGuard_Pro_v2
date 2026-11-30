"""Outcome delivery of the immediate management actions.

CONTRACT under test (this is the code contract, confirmed by these tests): the handler answers the callback once with
"Processing..." and delivers the ACTION OUTCOME exactly once as a normal bot message (static text, no parse mode). The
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

BE_BEYOND = "❌ Error: Cannot move to BE: price is already beyond the breakeven level."


class _Query:
    """Records answer calls. strict_second=True MODELS the hypothesis that a second answer is rejected; it is a model."""
    def __init__(self, strict_second=False):
        self.calls = []
        self.strict_second = strict_second  # MODEL: a second answer raises
        self.message = types.SimpleNamespace(chat_id=1, message_id=1)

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


class _Bot:
    username = "b"

    def __init__(self, fail=False, fail_first_only=False):
        self.sent = []
        self.fail = fail
        self.fail_first_only = fail_first_only
        self.attempts = 0

    async def send_message(self, chat_id=None, text=None, **k):
        self.attempts += 1
        if self.fail or (self.fail_first_only and self.attempts == 1):
            raise RuntimeError(SECRET)
        self.sent.append((text, k))


async def _run(query, s, rec_id, bot, action=None):
    cb = TypedCallback.parse(f"mgmt:{(action or mh.ManagementAction.MOVE_TO_BE.value)}:{rec_id}")
    upd = types.SimpleNamespace(callback_query=query)
    ctx = types.SimpleNamespace(bot_data={}, user_data={}, bot=bot)
    user = types.SimpleNamespace(id=1, telegram_user_id=1)
    await mh.PortfolioController.handle_immediate_action(upd, ctx, s, user, cb)


async def test_refusal_is_delivered_once_as_a_message_and_writes_nothing(registry, monkeypatch):
    s, rec, shown = _wire(registry, monkeypatch, Decimal("60044"))
    before = _state(s, rec.id)
    q, bot = _Query(), _Bot()
    await _run(q, s, rec.id, bot)
    assert _state(s, rec.id) == before, "refusal: no event, no outbox row"
    s.expire_all()
    assert s.get(type(rec), rec.id).stop_loss == Decimal("59565")
    assert q.calls == [("Processing...", False)], "only the immediate acknowledgement; no second answer"
    assert [t for t, _ in bot.sent] == [BE_BEYOND]
    assert all("parse_mode" not in k for _, k in bot.sent)
    assert shown == []


async def test_outcome_does_not_depend_on_the_second_answer_model_rejects(registry, monkeypatch):
    s, rec, shown = _wire(registry, monkeypatch, Decimal("60044"))
    q, bot = _Query(strict_second=True), _Bot()
    await _run(q, s, rec.id, bot)  # must not raise
    assert [t for t, _ in bot.sent] == [BE_BEYOND]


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
    assert [t for t, _ in bot.sent] == ["❌ Unexpected error. Please try again."]
    assert SECRET not in caplog.text and all(SECRET not in str(c) for c in q.calls)


async def test_success_is_delivered_once_and_the_panel_is_refreshed(registry, monkeypatch):
    s, rec, shown = _wire(registry, monkeypatch, Decimal("60300"))
    q, bot = _Query(), _Bot()
    await _run(q, s, rec.id, bot)
    assert _state(s, rec.id)[0].count("SL_UPDATED") == 1
    assert q.calls == [("Processing...", False)]
    assert [t for t, _ in bot.sent] == ["🛡️ SL at Breakeven"]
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
    assert [t for t, _ in bot.sent] == ["🛡️ SL at Breakeven"], "success text only; no error text"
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


async def _partial(bot, q):
    upd = types.SimpleNamespace(callback_query=q)
    ctx = types.SimpleNamespace(bot_data={}, user_data={}, bot=bot)
    await mh.PortfolioController.handle_partial_close_fixed(upd, ctx, None, types.SimpleNamespace(id=1, telegram_user_id=1), TypedCallback("rec", "pc", ["1", "25"]))


async def test_partial_close_success_outcome_message_then_refresh(monkeypatch):
    calls, shown = _partial_env(monkeypatch, 60000)
    q, bot = _Query(), _Bot()
    await _partial(bot, q)
    assert calls == ["partial"] and q.calls == [("Processing...", False)]
    assert [t for t, _ in bot.sent] == ["✅ Closed 25%"] and shown == [1]


async def test_partial_close_success_survives_send_and_refresh_failures(monkeypatch, caplog):
    calls, shown = _partial_env(monkeypatch, 60000, bad_show=True)
    q, bot = _Query(), _Bot(fail=True)
    with caplog.at_level(logging.DEBUG):
        await _partial(bot, q)
    assert calls == ["partial"] and shown == [1] and bot.sent == []
    assert SECRET not in caplog.text


async def test_partial_close_refusal_without_a_price_is_a_message_and_does_not_close(monkeypatch):
    calls, shown = _partial_env(monkeypatch, None)
    q, bot = _Query(), _Bot()
    await _partial(bot, q)
    assert calls == [] and shown == []
    assert [t for t, _ in bot.sent] == ["❌ Error: Trusted market price is unavailable"] or "Trusted market price is unavailable" in bot.sent[0][0]


async def test_partial_close_unexpected_error_is_generic(monkeypatch, caplog):
    calls, shown = _partial_env(monkeypatch, 60000, fail_close=True)
    q, bot = _Query(), _Bot()
    with caplog.at_level(logging.DEBUG):
        await _partial(bot, q)
    assert [t for t, _ in bot.sent] == ["❌ Unexpected error. Please try again."] and shown == []
    assert SECRET not in caplog.text


async def test_success_send_failure_never_triggers_a_second_failure_message(registry, monkeypatch):
    """Only the FIRST send fails: if the handler tried to report a failure it would succeed and show up in bot.sent."""
    s, rec, shown = _wire(registry, monkeypatch, Decimal("60300"))
    q, bot = _Query(), _Bot(fail_first_only=True)
    await _run(q, s, rec.id, bot)
    assert bot.attempts == 1 and bot.sent == []
    assert _state(s, rec.id)[0].count("SL_UPDATED") == 1 and shown == [1]
