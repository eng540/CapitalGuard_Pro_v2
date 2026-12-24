"""Cancellation and shutdown signals must pass through the former `except BaseException` sites;
ordinary errors keep their old swallow-and-continue behavior."""
import asyncio
import types
from types import SimpleNamespace

import pytest

from capitalguard.application.services import creation_service as cs
from capitalguard.interfaces.telegram import management_handlers as mh
from capitalguard.interfaces.telegram import ui_texts


class _HostileEventType(str):
    """str whose iteration (used by the digit scan) raises the given BaseException."""
    exc = KeyboardInterrupt

    def __iter__(self):
        raise self.exc()


def _rec_with_event(event_type):
    ev = SimpleNamespace(event_type=event_type)
    return SimpleNamespace(targets=SimpleNamespace(values=[{"price": 110, "close_percent": 100}]), events=[ev], entry=100, stop_loss=95,
                           side="LONG", id=1)


@pytest.mark.parametrize("exc", [KeyboardInterrupt, SystemExit, asyncio.CancelledError])
def test_ui_texts_targets_block_propagates_baseexception(exc):
    et = type("E", (_HostileEventType,), {"exc": exc})("TP1_HIT")
    with pytest.raises(exc):
        ui_texts._build_targets_block(_rec_with_event(et))


def test_ui_texts_targets_block_keeps_ordinary_swallow():
    out = ui_texts._build_targets_block(_rec_with_event("TP_HIT"))  # no digits: int('') ValueError swallowed
    assert "الأهداف" in out


# ---- management_handlers ----
class _Q:
    async def answer(self, *a, **k):
        return None


def _upd():
    return SimpleNamespace(callback_query=SimpleNamespace(answer=_Q().answer, message=SimpleNamespace(chat_id=1, message_id=2)),
                           effective_chat=SimpleNamespace(type="private"), effective_message=SimpleNamespace(reply_text=None))


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [asyncio.CancelledError, KeyboardInterrupt])
async def test_show_hub_cache_read_propagates_baseexception(monkeypatch, exc):
    class Cache:
        async def get(self, k):
            raise exc()

    monkeypatch.setattr(mh, "core_cache", Cache())
    import inspect
    fn = inspect.unwrap(mh.PortfolioController.show_hub)
    ctx = SimpleNamespace(user_data={}, bot=SimpleNamespace(username="b"))
    monkeypatch.setattr(mh, "SessionContext", lambda c: SimpleNamespace(touch=lambda: None, get_input_state=lambda: None, set_input_state=lambda s: None, clear_input_state=lambda: None))
    with pytest.raises(exc):
        await fn(_upd(), ctx, None, SimpleNamespace(id=1, telegram_user_id=1, username="u", user_type=None))


@pytest.mark.asyncio
async def test_show_hub_cache_read_ordinary_error_falls_through_to_rebuild(monkeypatch):
    class Cache:
        async def get(self, k):
            raise RuntimeError("cache down")

        async def set(self, *a, **k):
            return None

    seen = []

    async def render_hub(update, **data):
        seen.append(data)

    monkeypatch.setattr(mh, "core_cache", Cache())
    monkeypatch.setattr(mh.PortfolioViews, "render_hub", staticmethod(render_hub))
    monkeypatch.setattr(mh, "SessionContext", lambda c: SimpleNamespace(touch=lambda: None, get_input_state=lambda: None, set_input_state=lambda s: None, clear_input_state=lambda: None))
    perf = SimpleNamespace(get_trader_performance_report=lambda s, i: {})
    trade = SimpleNamespace(get_open_positions_for_user=lambda s, t: [],
                            repo=SimpleNamespace(get_open_trades_for_trader=lambda s, i: []))
    monkeypatch.setattr(mh, "get_service", lambda c, name, *a, **k: perf if name == "performance_service" else trade)
    import inspect
    fn = inspect.unwrap(mh.PortfolioController.show_hub)
    await fn(_upd(), SimpleNamespace(user_data={}, bot=SimpleNamespace(username="b")), None,
             SimpleNamespace(id=1, telegram_user_id=1, username="u", first_name=None, user_type=None))
    assert seen and seen[0]["active_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [asyncio.CancelledError, KeyboardInterrupt])
async def test_show_position_observed_quote_propagates_baseexception_without_price_service(monkeypatch, exc):
    from capitalguard.infrastructure.notify.telegram import TelegramNotifier
    from capitalguard.interfaces.telegram.schemas import TypedCallback
    import inspect

    pos = SimpleNamespace(asset=SimpleNamespace(value="BTC"), market="Futures")
    trade = SimpleNamespace(get_position_details_for_user=lambda *a: pos)
    notifier = TelegramNotifier.__new__(TelegramNotifier)

    def interrupted_read(symbol, market):
        assert symbol == "BTC" and market == "Futures"
        raise exc()

    notifier.card_quote_reader = interrupted_read

    def service(context, name, *args):
        assert name == "trade_service", "The callback must not query a price provider"
        return trade

    monkeypatch.setattr(mh, "get_service", service)
    ctx = SimpleNamespace(user_data={}, bot=SimpleNamespace(username="b"), bot_data={"services": {"notifier": notifier}})
    fn = inspect.unwrap(mh.PortfolioController.show_position)
    with pytest.raises(exc):
        await fn(_upd(), ctx, None, SimpleNamespace(id=1, telegram_user_id=1), TypedCallback("pos", "sh", ["rec", "1"]))


# ---- creation_service ----
@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [asyncio.CancelledError, KeyboardInterrupt])
async def test_notify_user_trade_update_propagates_baseexception(monkeypatch, exc):
    svc = cs.CreationService.__new__(cs.CreationService)

    class Boom:
        def __enter__(self):
            raise exc()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(cs, "independent_read_session", lambda: Boom())
    with pytest.raises(exc):
        await svc._notify_user_trade_update(1, "x")


@pytest.mark.asyncio
async def test_notify_user_trade_update_ordinary_error_still_swallowed(monkeypatch):
    svc = cs.CreationService.__new__(cs.CreationService)

    class Boom:
        def __enter__(self):
            raise RuntimeError("db down")

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(cs, "independent_read_session", lambda: Boom())
    assert await svc._notify_user_trade_update(1, "x") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [asyncio.CancelledError, KeyboardInterrupt])
async def test_text_input_card_refresh_propagates_baseexception(monkeypatch, exc):
    import inspect

    async def ok(*a, **k):
        return None

    state = {"action": "edit_notes", "rec_id": 1, "chat_id": 1, "message_id": 2, "ts": __import__("time").time()}
    sess = SimpleNamespace(get_input_state=lambda: state, clear_input_state=lambda: None, set_input_state=lambda s: None)
    monkeypatch.setattr(mh, "SessionContext", lambda c: sess)
    life = SimpleNamespace(update_entry_and_notes_async=ok,
                           repo=SimpleNamespace(get=lambda s, i: object(), _to_entity=lambda r: object()))
    monkeypatch.setattr(mh, "get_service", lambda *a, **k: life)

    async def card(ent, uname, **k):
        raise exc()

    monkeypatch.setattr(mh, "build_trade_card_text", card)
    replies = []
    markups = []

    async def reply_text(t, **k):
        replies.append(t); markups.append(k.get("reply_markup"))

    upd = SimpleNamespace(message=SimpleNamespace(text="note", reply_text=reply_text))
    ctx = SimpleNamespace(user_data={}, bot=SimpleNamespace(username="b"))
    fn = inspect.unwrap(mh.PortfolioController.handle_text_input)
    await fn(upd, ctx, None, SimpleNamespace(id=1, telegram_user_id=1))
    assert "تأكيد تعديل" in replies[0]  # staged first
    # confirm press: card refresh raises BaseException, must propagate
    state.update(ctx.user_data["last_input_state"])
    data = markups[0].inline_keyboard[0][0].callback_data
    async def answer(t=None, **k): pass
    async def edit(t, **k): replies.append(t)
    q = SimpleNamespace(answer=answer, edit_message_text=edit, message=SimpleNamespace(chat_id=1, message_id=2))
    with pytest.raises(exc):
        await mh.PortfolioController.handle_edit_confirm(
            SimpleNamespace(callback_query=q), ctx, None,
            SimpleNamespace(id=1, telegram_user_id=1), mh.TypedCallback.parse(data))
