"""P1: one activation path for every creation entry point.

Defect (audit H1/M3/M4/M5): creation saves a shadow row. Only the bot scheduled the activation (flip is_shadow,
trigger index, symbol feed), and it scheduled it BEFORE the handler's commit. The web confirm path never scheduled it,
so web recommendations stayed shadow and never reached the trigger index. TradingView used a second copy that
published directly (no outbox) and skipped the symbol feed.

Each entry point below runs its REAL code against the SQLite test DB and the REAL task-scoped session registry.
A recommendation must be live (is_shadow False, in the trigger index, symbol announced) only AFTER the commit, and
never after a rollback."""
import asyncio
import inspect
import types
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

import capitalguard.application.services.creation_service as cs
from capitalguard.application.services.creation_service import CreationService
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.application.services.web_command_service import WebCommandService
from capitalguard.domain.entities import UserType as UserTypeEntity
from capitalguard.infrastructure.db.models import Channel, PublicationDelivery, Recommendation
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from tests.test_reconcile_independent_session import registry  # noqa: F401

pytestmark = pytest.mark.asyncio


def _service(monkeypatch):
    notifier = MagicMock()
    svc = CreationService(
        RecommendationRepository(), notifier, MagicMock(),
        MagicMock(get_cached_price=AsyncMock(return_value=105.0)),
        outbox_service=PublicationOutboxService(RecommendationRepository(), notifier),
    )
    svc.alert_service = MagicMock()
    svc.alert_service.build_trigger_data_from_orm = MagicMock(
        side_effect=lambda rec: {"asset": rec.asset, "market": rec.market, "id": rec.id}
    )
    svc.alert_service.add_trigger_data = AsyncMock()
    svc._notify_user_trade_update = AsyncMock()
    svc.ACTIVATION_RETRY_DELAYS = (0, 0, 0)
    announced = AsyncMock()
    monkeypatch.setattr(cs, "_publish_symbol_event", announced)
    return svc, announced


def _analyst(s, tg=880001):
    analyst = UserRepository(s).find_or_create(
        telegram_id=tg, first_name="P1", user_type=UserTypeEntity.ANALYST, is_active=True
    )
    channel = Channel(analyst_id=analyst.id, telegram_channel_id=-1000000000000 - tg, title="P1", is_active=True)
    s.add(channel)
    s.commit()
    return analyst, channel


async def _drain(svc):
    tasks = list(svc.__dict__.get("_activation_tasks", ()))
    if tasks:
        await asyncio.gather(*tasks)
    return len(tasks)


def _rec_state(s, rec_id):
    s.expire_all()
    return s.get(Recommendation, rec_id).is_shadow


def _assert_live(svc, announced, s, rec_id):
    assert _rec_state(s, rec_id) is False
    svc.alert_service.add_trigger_data.assert_awaited_once()
    assert svc.alert_service.add_trigger_data.await_args.args[0]["id"] == rec_id
    announced.assert_awaited_once_with("BTCUSDT", "Futures")


PAYLOAD = {
    "asset": "BTCUSDT", "side": "LONG", "market": "Futures", "order_type": "LIMIT",
    "entry": Decimal("100"), "stop_loss": Decimal("95"),
    "targets": [{"price": Decimal("110"), "close_percent": 100}], "notes": "p1",
}


async def test_web_confirm_activates_only_after_commit(registry, monkeypatch):
    s = registry()
    svc, announced = _service(monkeypatch)
    analyst, channel = _analyst(s)
    out = await WebCommandService().confirm_analyst_recommendation(
        s, actor_telegram_id=analyst.telegram_user_id, idempotency_key="p1-web-confirm-0001",
        creation_service=svc, recommendation=dict(PAYLOAD, target_channel_ids={channel.telegram_channel_id}),
    )
    rec_id = s.query(Recommendation).one().id
    assert out["publication"]["state"] == "QUEUED"
    # not yet committed: nothing may have run
    assert await _drain(svc) == 0
    svc.alert_service.add_trigger_data.assert_not_awaited()
    s.commit()
    assert await _drain(svc) == 1
    _assert_live(svc, announced, s, rec_id)
    assert s.query(PublicationDelivery).filter_by(recommendation_id=rec_id).count() == 1


async def test_rollback_never_activates_and_removes_the_hook(registry, monkeypatch):
    s = registry()
    svc, announced = _service(monkeypatch)
    analyst, channel = _analyst(s, 880002)
    await svc.create_and_publish_recommendation_async(
        str(analyst.telegram_user_id), s, **dict(PAYLOAD, target_channel_ids={channel.telegram_channel_id})
    )
    svc.schedule_activation_after_commit(s, 1, analyst.id)
    s.rollback()
    s.commit()  # a later, unrelated commit on the same session must not fire the dropped hook
    assert await _drain(svc) == 0
    svc.alert_service.add_trigger_data.assert_not_awaited()
    announced.assert_not_awaited()


async def test_bot_publish_handler_activates_after_handler_commit(registry, monkeypatch):
    import capitalguard.interfaces.telegram.conversation_handlers as ch
    from capitalguard.interfaces.telegram.conversation_handlers import CallbackBuilder, CallbackNamespace

    s = registry()
    svc, announced = _service(monkeypatch)
    analyst, channel = _analyst(s, 880003)
    sent = []

    async def fake_edit(query, text=None, **k):
        sent.append(text)

    async def no_timeout(*a, **k):
        return False
    monkeypatch.setattr(ch, "safe_edit_message", fake_edit)
    monkeypatch.setattr(ch, "handle_timeout", no_timeout)
    monkeypatch.setattr(ch, "get_service", lambda ctx, name, cls: svc)
    token = "t" * 20
    draft = dict(PAYLOAD, token=token)

    async def _answer(*a, **k):
        return None
    query = types.SimpleNamespace(
        data=CallbackBuilder.create(CallbackNamespace.RECOMMENDATION, "publish", token[:12]),
        answer=_answer, from_user=types.SimpleNamespace(id=analyst.telegram_user_id),
    )
    app = types.SimpleNamespace(create_task=lambda *a, **k: pytest.fail("legacy pre-commit create_task used"))
    ctx = types.SimpleNamespace(user_data={ch.DRAFT_KEY: draft}, application=app)
    fn = ch.review_handler
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    await fn(types.SimpleNamespace(callback_query=query), ctx, db_session=s, db_user=analyst)
    rec_id = s.query(Recommendation).one().id
    assert await _drain(svc) == 0  # the handler has not committed yet
    svc.alert_service.add_trigger_data.assert_not_awaited()
    s.commit()  # what @uow_transaction does on return
    assert await _drain(svc) == 1
    _assert_live(svc, announced, s, rec_id)


async def test_tradingview_activates_after_commit_through_the_outbox(registry, monkeypatch):
    import capitalguard.interfaces.webhook.tradingview as tv
    from capitalguard.application.services.trade_service import TradeService

    s = registry()
    svc, announced = _service(monkeypatch)
    analyst, channel = _analyst(s, 880004)
    registry.remove()  # the webhook owns its own unit of work: a nested session_scope would not commit
    monkeypatch.setattr(tv, "TRADINGVIEW_ANALYST_TELEGRAM_ID", analyst.telegram_user_id)
    monkeypatch.setattr(tv.settings, "TV_WEBHOOK_SECRET", "s3cret", raising=False)
    ts = TradeService(repo=MagicMock(), notifier=MagicMock(), market_data_service=MagicMock(),
                      price_service=MagicMock(), creation_service=svc, lifecycle_service=MagicMock())
    payload = tv.TVSignal(symbol="BTCUSDT", side="LONG", entry=Decimal("100"), sl=Decimal("95"),
                          targets=[Decimal("110")])
    request = types.SimpleNamespace(headers={"X-TV-Secret": "s3cret"})
    out = await tv.tradingview_webhook(payload, request, trade_service=ts)
    rec_id = out["id"]
    # session_scope exited: the webhook transaction committed, so activation ran
    assert await _drain(svc) == 1
    s2 = registry()
    _assert_live(svc, announced, s2, rec_id)
    # outbox, not the legacy direct publish: one CREATE delivery row for the analyst's active channel
    assert s2.query(PublicationDelivery).filter_by(recommendation_id=rec_id).count() == 1
    svc.notifier.post_to_channel.assert_not_called()


async def test_trade_service_copy_delegates_and_crash_log_is_type_only(registry, monkeypatch, caplog):
    import logging
    svc, _ = _service(monkeypatch)

    class Boom:
        def __enter__(self):
            raise PermissionError("SECRET-bot-token-123")

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(cs, "session_scope", lambda: Boom())
    with caplog.at_level(logging.DEBUG, logger=cs.logger.name):
        await svc.background_publish_and_index(1, 2)
    assert "SECRET-bot-token-123" not in caplog.text
    assert "PermissionError" in caplog.text


async def test_bot_channel_picker_confirm_activates_after_handler_commit(registry, monkeypatch):
    import capitalguard.interfaces.telegram.conversation_handlers as ch
    from capitalguard.interfaces.telegram.conversation_handlers import CallbackAction, CallbackBuilder, CallbackNamespace

    s = registry()
    svc, announced = _service(monkeypatch)
    analyst, channel = _analyst(s, 880005)

    async def fake_edit(query, text=None, **k):
        return None

    async def no_timeout(*a, **k):
        return False
    monkeypatch.setattr(ch, "safe_edit_message", fake_edit)
    monkeypatch.setattr(ch, "handle_timeout", no_timeout)
    monkeypatch.setattr(ch, "get_service", lambda ctx, name, cls: svc)
    token = "u" * 20

    async def _answer(*a, **k):
        return None
    query = types.SimpleNamespace(
        data=CallbackBuilder.create(CallbackNamespace.RECOMMENDATION, CallbackAction.CONFIRM, token[:12]),
        answer=_answer, from_user=types.SimpleNamespace(id=analyst.telegram_user_id),
    )
    app = types.SimpleNamespace(create_task=lambda *a, **k: pytest.fail("legacy pre-commit create_task used"))
    ctx = types.SimpleNamespace(
        user_data={ch.DRAFT_KEY: dict(PAYLOAD, token=token), ch.CHANNEL_PICKER_KEY: {channel.telegram_channel_id}},
        application=app,
    )
    fn = ch.channel_picker_handler
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    await fn(types.SimpleNamespace(callback_query=query), ctx, db_session=s, db_user=analyst)
    rec_id = s.query(Recommendation).one().id
    assert await _drain(svc) == 0
    s.commit()
    assert await _drain(svc) == 1
    _assert_live(svc, announced, s, rec_id)


async def test_savepoint_rollback_does_not_cancel_the_activation(registry, monkeypatch):
    """after_rollback also fires for a SAVEPOINT rollback. A nested rollback after scheduling must not leave the
    recommendation a silent shadow: only an outermost rollback cancels the activation."""
    s = registry()
    svc, announced = _service(monkeypatch)
    analyst, channel = _analyst(s, 880007)
    await svc.create_and_publish_recommendation_async(
        str(analyst.telegram_user_id), s, **dict(PAYLOAD, target_channel_ids={channel.telegram_channel_id})
    )
    rec_id = s.query(Recommendation).one().id
    svc.schedule_activation_after_commit(s, rec_id, analyst.id)
    sp = s.begin_nested()
    sp.rollback()  # an unrelated nested unit fails and rolls back
    assert await _drain(svc) == 0
    s.commit()
    assert await _drain(svc) == 1
    _assert_live(svc, announced, s, rec_id)


async def test_savepoint_release_is_not_the_commit_for_handoff(registry, monkeypatch):
    s = registry()
    svc, announced = _service(monkeypatch)
    analyst, _ = _analyst(s, 880008)
    entity, _ = await svc.create_and_publish_recommendation_async(str(analyst.telegram_user_id), s, **PAYLOAD)
    svc.schedule_activation_after_commit(s, entity.id, analyst.id)
    with s.begin_nested():
        pass
    assert await _drain(svc) == 0
    s.commit()
    assert await _drain(svc) == 1
    _assert_live(svc, announced, s, entity.id)


async def test_rolled_back_enclosing_savepoint_discards_handoff(registry, monkeypatch):
    s = registry()
    svc, announced = _service(monkeypatch)
    analyst, _ = _analyst(s, 880009)
    s.connection().exec_driver_sql('BEGIN')  # pin SQLite's real outer transaction
    enclosing = s.begin_nested()
    with s.begin_nested():
        entity, _ = await svc.create_and_publish_recommendation_async(str(analyst.telegram_user_id), s, **PAYLOAD)
        svc.schedule_activation_after_commit(s, entity.id, analyst.id)
    enclosing.rollback()
    s.commit()
    assert await _drain(svc) == 0
    svc.alert_service.add_trigger_data.assert_not_awaited()
    announced.assert_not_awaited()
    assert s.get(Recommendation, entity.id) is None
