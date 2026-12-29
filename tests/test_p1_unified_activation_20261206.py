"""P1: one activation path for every creation entry point.

Defect (audit H1/M3/M4/M5): creation saves a shadow row. Only the bot scheduled the activation (flip is_shadow,
trigger index, symbol feed), and it scheduled it BEFORE the handler's commit. The web confirm path never scheduled it,
so web recommendations stayed shadow and never reached the trigger index. TradingView used a second copy that
published directly (no outbox) and skipped the symbol feed.

Each entry point below runs its REAL code against the SQLite test DB and the REAL task-scoped session registry.
A recommendation must be live (is_shadow False, in the trigger index, symbol announced) only AFTER the commit, and
never after a rollback."""
from tests.reviewed_creation_fixture import persist_reviewed_fixture
import asyncio
import inspect
import types
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from tests.venue_symbol_fixture import fixture_venue_catalog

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
        RecommendationRepository(), notifier, fixture_venue_catalog(),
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
    from capitalguard.config import settings as _settings
    monkeypatch.setattr(_settings, "API_KEY", "test-preview-binding-key")
    from tests.test_webapp_preview_binding_20261217 import issue_bound_token
    recommendation = dict(PAYLOAD, target_channel_ids={channel.telegram_channel_id})
    out = await WebCommandService().confirm_analyst_recommendation(
        s, actor_telegram_id=analyst.telegram_user_id, idempotency_key="p1-web-confirm-0001",
        creation_service=svc, recommendation=recommendation,
        preview_token=issue_bound_token(analyst.telegram_user_id, recommendation),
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
    await persist_reviewed_fixture(svc,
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
    draft = dict(PAYLOAD, target_channel_ids={channel.telegram_channel_id})
    ch._stage_fixed_preview(draft, analyst.telegram_user_id, {'order_type': 'LIMIT', 'entry': str(draft['entry'])})
    token = draft['token']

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


async def test_tradingview_stages_only_then_human_review_activates_once(registry, monkeypatch):
    import capitalguard.interfaces.webhook.tradingview as tv
    from capitalguard.application.services.tradingview_intake import list_pending_drafts
    from capitalguard.interfaces.telegram import conversation_handlers as ch

    s = registry()
    svc, announced = _service(monkeypatch)
    analyst, channel = _analyst(s, 880004)
    registry.remove()
    monkeypatch.setattr(tv, 'TRADINGVIEW_ANALYST_TELEGRAM_ID', analyst.telegram_user_id)
    monkeypatch.setattr(tv.settings, 'TV_WEBHOOK_SECRET', 'isolated-test-key')
    payload = tv.TVSignal(symbol='BTCUSDT', side='LONG', entry=Decimal('100'), sl=Decimal('95'),
                          targets=[Decimal('110')], event_id='native-fixture-event-1')
    request = types.SimpleNamespace(headers={'X-TV-Secret': 'isolated-test-key'})
    receipt = await tv.tradingview_webhook(payload, request)
    assert receipt['status'] == 'PENDING_ANALYST_REVIEW'
    assert await tv.tradingview_webhook(payload, request) == receipt
    s2 = registry()
    row, = list_pending_drafts(s2, analyst.id)
    assert row.idempotency_key == receipt['draft_ref']
    assert s2.query(Recommendation).count() == s2.query(PublicationDelivery).count() == 0
    assert await _drain(svc) == 0
    from contextlib import nullcontext

    monkeypatch.setattr(ch, 'independent_read_session', lambda: nullcontext(s2))
    monkeypatch.setattr(ch, 'get_service', lambda _, name, _type: svc if name == 'creation_service' else svc.price_service)
    monkeypatch.setattr(ch, 'handle_timeout', AsyncMock(return_value=False))
    actor = types.SimpleNamespace(id=analyst.telegram_user_id, is_bot=False)
    message = types.SimpleNamespace(reply_text=AsyncMock(), reply_html=AsyncMock())
    update = types.SimpleNamespace(effective_user=actor, effective_chat=types.SimpleNamespace(type='private'),
                                   effective_message=message, callback_query=None)
    context = types.SimpleNamespace(args=[], user_data={})
    open_draft = inspect.unwrap(ch.tradingview_drafts_entry)
    other, _ = _analyst(s2, 880005)
    await open_draft(update, context, db_session=s2, db_user=other)
    assert 'لا مسودات TradingView بانتظار مراجعتك' in message.reply_text.await_args.args[0]
    await open_draft(update, context, db_session=s2, db_user=analyst)
    assert 'مسودات TradingView بانتظار مراجعتك' in message.reply_html.await_args.args[0] and f'tvdraft:{row.id}' in str(message.reply_html.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data)
    context.args = [str(row.id)]
    update.effective_chat.type = 'group'
    assert await open_draft(update, context, db_session=s2, db_user=analyst) == ch.ConversationHandler.END
    assert not context.user_data
    update.effective_chat.type = 'private'
    assert await open_draft(update, context, db_session=s2, db_user=analyst) == ch.AWAITING_REVIEW
    draft = context.user_data[ch.DRAFT_KEY]
    assert draft['source_draft_ref'] == receipt['draft_ref']
    card = message.reply_html.await_args
    assert 'BTCUSDT' in card.args[0] and channel.title in card.args[0]
    assert s2.query(Recommendation).count() == s2.query(PublicationDelivery).count() == 0
    callback_data = next(button.callback_data for buttons in card.kwargs['reply_markup'].inline_keyboard
                         for button in buttons if 'publish' in (button.callback_data or ''))
    update.callback_query = types.SimpleNamespace(id='tv-review', data=callback_data, from_user=actor,
                                                 message=message, answer=AsyncMock(), edit_message_text=AsyncMock())
    await inspect.unwrap(ch.review_handler)(update, context, db_session=s2, db_user=analyst)
    assert ch.DRAFT_KEY not in context.user_data
    rec_id = s2.query(Recommendation).one().id
    rec, recorded = await ch._save_reviewed_draft(svc, str(analyst.telegram_user_id), s2, draft)
    assert rec.id == rec_id
    assert await _drain(svc) == 0
    s2.commit()
    assert await _drain(svc) == 1
    _assert_live(svc, announced, s2, rec_id)
    assert s2.query(PublicationDelivery).filter_by(recommendation_id=rec_id).count() == 1
    again, same = await ch._save_reviewed_draft(svc, str(analyst.telegram_user_id), s2, draft)
    assert again.id == rec_id and same == recorded
    ch._stage_fixed_preview(draft, analyst.telegram_user_id, {'order_type': 'LIMIT', 'entry': '100'})
    with pytest.raises(cs.RecommendationValidationError):
        await ch._save_reviewed_draft(svc, str(analyst.telegram_user_id), s2, draft)
    assert s2.query(Recommendation).count() == 1
    assert not list_pending_drafts(s2, analyst.id)
    redelivery = await tv.tradingview_webhook(payload, request)
    assert redelivery == {**receipt, 'status': 'CONSUMED'}
    assert s2.query(Recommendation).count() == 1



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


async def test_bot_channel_picker_requires_new_final_review_then_activates_after_commit(registry, monkeypatch):
    from contextlib import nullcontext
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
    monkeypatch.setattr(ch, 'independent_read_session', lambda: nullcontext(s))
    price = types.SimpleNamespace(get_cached_price=AsyncMock(return_value=None))
    monkeypatch.setattr(ch, 'get_service', lambda ctx, name, cls: price if name == 'price_service' else svc)
    token = "u" * 20
    actor = types.SimpleNamespace(id=analyst.telegram_user_id)
    reply = AsyncMock()
    edit_card = AsyncMock()
    query = types.SimpleNamespace(
        data=CallbackBuilder.create(CallbackNamespace.PUBLICATION, CallbackAction.CONFIRM, token[:12]),
        answer=AsyncMock(), from_user=actor, message=types.SimpleNamespace(reply_html=reply),
        edit_message_text=edit_card,
    )
    app = types.SimpleNamespace(create_task=lambda *a, **k: pytest.fail("legacy pre-commit create_task used"))
    ctx = types.SimpleNamespace(
        user_data={ch.DRAFT_KEY: dict(PAYLOAD, token=token), ch.CHANNEL_PICKER_KEY: {channel.telegram_channel_id}},
        application=app,
    )
    fn = ch.channel_picker_handler
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    update = types.SimpleNamespace(callback_query=query, effective_user=actor)
    assert await fn(update, ctx, db_session=s, db_user=analyst) == ch.AWAITING_REVIEW
    assert s.query(Recommendation).count() == s.query(PublicationDelivery).count() == 0
    draft = ctx.user_data[ch.DRAFT_KEY]
    assert draft['token'] != token and draft['target_channel_ids'] == {channel.telegram_channel_id}
    # Item 17: the final review replaces the picker card in place by edit,
    # never a fresh reply that would leave the picker buttons live behind it.
    assert edit_card.await_count == 1 and reply.await_count == 0
    assert 'قنوات النشر المختارة' in edit_card.await_args.kwargs['text']
    query.data = CallbackBuilder.create(CallbackNamespace.RECOMMENDATION, 'publish', draft['token'][:12])
    await inspect.unwrap(ch.review_handler)(update, ctx, db_session=s, db_user=analyst)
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
    await persist_reviewed_fixture(svc,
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
    entity, _ = await persist_reviewed_fixture(svc, str(analyst.telegram_user_id), s, **PAYLOAD)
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
        entity, _ = await persist_reviewed_fixture(svc, str(analyst.telegram_user_id), s, **PAYLOAD)
        svc.schedule_activation_after_commit(s, entity.id, analyst.id)
    enclosing.rollback()
    s.commit()
    assert await _drain(svc) == 0
    svc.alert_service.add_trigger_data.assert_not_awaited()
    announced.assert_not_awaited()
    assert s.get(Recommendation, entity.id) is None


@pytest.mark.parametrize('preselected', [False, True])
@pytest.mark.parametrize('inline_text', [False, True])
async def test_paper_breakout_review_never_delivers_to_active_channels(registry, monkeypatch, preselected, inline_text):
    from capitalguard.interfaces.telegram import conversation_handlers as ch

    session = registry()
    service, _ = _service(monkeypatch)
    analyst, channel = _analyst(session, 880006)
    service.native_spot_sequence_only = True
    service.native_stage_b_acceptance_enabled = True
    service.native_spot_paper_analyst = analyst.telegram_user_id
    monkeypatch.setattr(ch, 'get_service', lambda *a: service)
    monkeypatch.setattr(ch, 'handle_timeout', AsyncMock(return_value=False))
    edit = AsyncMock()
    monkeypatch.setattr(ch, 'safe_edit_message', edit)
    token = 'p' * 20
    target = {'price': Decimal('110'), 'close_percent': 50}
    draft = dict(PAYLOAD, market='Spot', order_type='BREAKOUT', token=token,
                 input_mode='text_signal', targets=[target])
    if inline_text:
        from capitalguard.application.services import historical_single_truth as hs
        from capitalguard.interfaces.telegram import historical_forwarding_handler as hf
        from capitalguard.interfaces.telegram import text_signal_handler as tsh, unrecognized_text as ut

        reply = {
            'message_kind': 'SIGNAL', 'asset': {'value': 'BTCUSDT', 'evidence': 'BTCUSDT'},
            'side': {'value': 'LONG', 'source': 'STATED', 'evidence': 'LONG'},
            'entry_kind': 'SINGLE', 'entries': [{'price': '100', 'evidence': 'Entry: 100'}],
            'stop_loss': {'value': '90', 'evidence': 'Stop: 90'},
            'targets': [{'price': '110', 'pct': 50, 'evidence': 'TP1: 110@50%'},
                        {'price': '120', 'pct': 50, 'evidence': 'TP2: 120@50%'}],
            'market': {'value': 'SPOT', 'evidence': 'Spot'},
            'order_type': {'value': 'BREAKOUT', 'evidence': 'BREAKOUT'},
        }
        provider = AsyncMock(return_value=reply)
        monkeypatch.setenv('AI_SERVICE_URL', 'https://reader.example.invalid')
        monkeypatch.setenv('HISTORICAL_AI_ROUTING_MODE', 'SINGLE_TRUTH')
        monkeypatch.setattr(hs, 'make_reader_call', lambda *_: provider)
        monkeypatch.setattr(tsh, '_resolve_db_user', lambda *_: analyst)
        send_preview = AsyncMock()
        monkeypatch.setattr(tsh, 'send_creation_preview', send_preview)
        historical = AsyncMock()
        monkeypatch.setattr(hf, 'direct_historical_forward_handler', historical)
        monkeypatch.setattr(ut, '_RATE', {})
        raw_text = 'BTCUSDT LONG Spot BREAKOUT | Entry: 100 | Stop: 90 | TP1: 110@50% | TP2: 120@50%'
        message = types.SimpleNamespace(text=raw_text, message_id=1, date=None)
        update = types.SimpleNamespace(update_id=91, message=message,
                                       effective_user=types.SimpleNamespace(id=analyst.telegram_user_id))
        context = types.SimpleNamespace(chat_data={ut.SNAPSHOT_KEY: (91, False)})
        await ut.reply_if_unhandled(update, context)
        historical.assert_not_awaited()
        send_preview.assert_awaited_once()
        provider.assert_awaited_once()
        assert provider.await_args.args[0] == raw_text.replace(' | ', '\n')
        preview = send_preview.await_args.args[2]
        assert preview['raw_text'] == raw_text and not tsh.preview_blockers(preview)
        rendered = tsh.render_preview_card(preview)
        assert 'السوق: <b>Spot</b>' in rendered and 'نوع الطلب: <b>BREAKOUT</b>' in rendered
        draft = {**tsh.seed_draft_from_preview(preview), 'token': token}
    # Exact refusal when the old callback supplies its automatic channel selection.
    with pytest.raises(cs.RecommendationValidationError, match='cannot publish to channels'):
        await persist_reviewed_fixture(service, str(analyst.telegram_user_id), session,
            target_channel_ids={channel.telegram_channel_id}, **draft)
    draft['target_channel_ids'] = set()
    ch._stage_fixed_preview(draft, analyst.telegram_user_id, {'order_type': 'BREAKOUT', 'entry': str(draft['entry'])})
    token = draft['token']
    state = {ch.DRAFT_KEY: draft}
    if preselected:
        state[ch.CHANNEL_PICKER_KEY] = {channel.telegram_channel_id}
    query = types.SimpleNamespace(
        data=ch.CallbackBuilder.create(ch.CallbackNamespace.RECOMMENDATION, 'publish', token[:12]),
        answer=AsyncMock(), from_user=types.SimpleNamespace(id=analyst.telegram_user_id),
    )
    await inspect.unwrap(ch.review_handler)(types.SimpleNamespace(callback_query=query),
        types.SimpleNamespace(user_data=state), db_session=session, db_user=analyst)
    rec = session.query(Recommendation).one()
    assert rec.native_order_kind == 'BREAKOUT' and not rec.is_shadow and rec.status.name == 'PENDING'
    assert rec.targets[0]['close_percent'] == 50
    if inline_text:
        assert [t['close_percent'] for t in rec.targets] == [50, 50]
    assert session.query(PublicationDelivery).count() == 0
    arm = service.alert_service.native_stage_b_evidence_owner.arm_paper_acceptance
    arm.assert_not_called()
    edit.assert_not_awaited()
    rid, revision = rec.id, rec.native_acceptance_revision
    session.commit()
    callback, = session.info.pop('telegram_after_commit')
    await callback()
    arm.assert_called_once_with(rid, revision)
    assert 'دون نشر' in edit.await_args.kwargs['text']


async def test_paper_review_has_save_without_channel_picker():
    from capitalguard.interfaces.telegram.keyboards import review_final_keyboard

    paper = [b for row in review_final_keyboard('p' * 20, paper_only=True).inline_keyboard for b in row]
    ordinary = [b for row in review_final_keyboard('p' * 20).inline_keyboard for b in row]
    assert 'حفظ الحالة الورقية' in paper[0].text
    assert all('choose_channels' not in (b.callback_data or '') for b in paper)
    assert any('اختيار القنوات' in b.text and 'choose_channels' in (b.callback_data or '') for b in ordinary)
    assert paper[0].callback_data == ordinary[0].callback_data


@pytest.mark.parametrize('message, code, visible', [
    ('Native Spot is limited to its dedicated paper analyst.', 'PAPER_ANALYST_REQUIRED', 'حساب المحلل المخصص'),
    ('untrusted-credential-sentinel', 'UNMAPPED_VALIDATION', 'راجع السوق والنوع'),
])
async def test_publish_now_validation_maps_to_arabic_and_safe_log(monkeypatch, caplog, message, code, visible):
    from capitalguard.interfaces.telegram import conversation_handlers as ch

    draft = dict(PAYLOAD, order_type='BREAKOUT', target_channel_ids=set())
    ch._stage_fixed_preview(draft, 880006, {'order_type': 'BREAKOUT', 'entry': str(draft['entry'])})
    token = draft['token']
    query = types.SimpleNamespace(
        data=ch.CallbackBuilder.create(ch.CallbackNamespace.RECOMMENDATION, 'publish', token[:12]),
        answer=AsyncMock(), from_user=types.SimpleNamespace(id=880006),
    )
    svc = MagicMock(native_spot_sequence_only=True)
    monkeypatch.setattr(ch, '_save_reviewed_draft', AsyncMock(side_effect=cs.RecommendationValidationError(message)))
    edit = AsyncMock()
    monkeypatch.setattr(ch, 'get_service', lambda *a: svc)
    monkeypatch.setattr(ch, 'handle_timeout', AsyncMock(return_value=False))
    monkeypatch.setattr(ch, 'safe_edit_message', edit)
    state = {ch.DRAFT_KEY: draft}
    await inspect.unwrap(ch.review_handler)(types.SimpleNamespace(callback_query=query),
        types.SimpleNamespace(user_data=state), db_session=MagicMock(), db_user=types.SimpleNamespace(id=1))
    shown = edit.await_args.kwargs['text']
    assert visible in shown and 'خطأ غير متوقع' not in shown
    assert f'route=publish_now code={code}' in caplog.text
    assert message not in shown and message not in caplog.text
    svc.schedule_activation_after_commit.assert_not_called()


async def test_paper_commit_and_arm_never_wait_on_a_hung_notification(registry, monkeypatch):
    """A blocked Telegram 'saved' edit cannot delay the commit or the fence arming."""
    from capitalguard.interfaces.telegram import conversation_handlers as ch

    session = registry()
    service, _ = _service(monkeypatch)
    analyst, _ = _analyst(session, 880010)
    service.native_spot_sequence_only = True
    service.native_stage_b_acceptance_enabled = True
    service.native_spot_paper_analyst = analyst.telegram_user_id
    monkeypatch.setattr(ch, 'get_service', lambda *a: service)
    monkeypatch.setattr(ch, 'handle_timeout', AsyncMock(return_value=False))
    edit_started = asyncio.Event()
    edit_release = asyncio.Event()

    async def hanging_edit(query, text=None, **kwargs):
        edit_started.set()
        await edit_release.wait()
        return True

    monkeypatch.setattr(ch, 'safe_edit_message', hanging_edit)
    draft = dict(PAYLOAD, market='Spot', order_type='BREAKOUT',
                 input_mode='text_signal', targets=[{'price': Decimal('110'), 'close_percent': 50}])
    draft['target_channel_ids'] = set()
    ch._stage_fixed_preview(draft, analyst.telegram_user_id, {'order_type': 'BREAKOUT', 'entry': str(draft['entry'])})
    token = draft['token']
    query = types.SimpleNamespace(
        data=ch.CallbackBuilder.create(ch.CallbackNamespace.RECOMMENDATION, 'publish', token[:12]),
        answer=AsyncMock(), from_user=types.SimpleNamespace(id=analyst.telegram_user_id),
    )
    await inspect.unwrap(ch.review_handler)(types.SimpleNamespace(callback_query=query),
        types.SimpleNamespace(user_data={ch.DRAFT_KEY: draft}), db_session=session, db_user=analyst)
    rec = session.query(Recommendation).one()
    assert not edit_started.is_set()  # presentation is queued, not sent
    callback, = session.info.pop('telegram_after_commit')
    session.commit()  # the UoW wrapper commits before draining post-commit callbacks
    pending = asyncio.create_task(callback())
    await asyncio.wait_for(edit_started.wait(), 2)
    arm = service.alert_service.native_stage_b_evidence_owner.arm_paper_acceptance
    arm.assert_called_once_with(rec.id, rec.native_acceptance_revision)
    # The row is durable and armed while the notification is still hung.
    assert session.get(Recommendation, rec.id) is not None
    edit_release.set()
    await asyncio.wait_for(pending, 2)


async def test_tradingview_numeric_market_is_explicitly_rejected_before_any_effect(registry, monkeypatch):
    from fastapi import HTTPException
    from capitalguard.infrastructure.db.models import RecommendationEvent
    import capitalguard.interfaces.webhook.tradingview as tv

    s = registry()
    svc, announced = _service(monkeypatch)
    analyst, _ = _analyst(s, 880107)
    registry.remove()
    monkeypatch.setattr(tv, 'TRADINGVIEW_ANALYST_TELEGRAM_ID', analyst.telegram_user_id)
    monkeypatch.setattr(tv.settings, 'TV_WEBHOOK_SECRET', 'isolated-webhook-fixture', raising=False)
    svc.price_service.get_cached_price.return_value = None
    svc.schedule_activation_after_commit = MagicMock()
    payload = tv.TVSignal(symbol='BTCUSDT', side='LONG', entry=Decimal('100'), sl=Decimal('95'),
                          targets=[Decimal('110')], order_type='MARKET')
    request = types.SimpleNamespace(headers={'X-TV-Secret':'isolated-webhook-fixture'})
    with pytest.raises(HTTPException, match='TradingView drafts require') as exc:
        await tv.tradingview_webhook(payload, request)
    assert exc.value.status_code == 400
    s = registry()
    assert not s.query(Recommendation).count()
    assert not s.query(RecommendationEvent).count()
    assert not s.query(PublicationDelivery).count()
    svc.schedule_activation_after_commit.assert_not_called()
    announced.assert_not_awaited()


@pytest.mark.parametrize(('field','value','message'), [
    ('symbol', '   ', 'symbol'),
    ('targets', [], 'At least one target'),
])
async def test_tradingview_requires_symbol_and_targets_before_any_draft(registry, monkeypatch, field, value, message):
    from fastapi import HTTPException
    from capitalguard.infrastructure.db.models import WebCommandAudit
    import capitalguard.interfaces.webhook.tradingview as tv

    s = registry()
    analyst, _ = _analyst(s, 880109)
    monkeypatch.setattr(tv, 'TRADINGVIEW_ANALYST_TELEGRAM_ID', analyst.telegram_user_id)
    monkeypatch.setattr(tv.settings, 'TV_WEBHOOK_SECRET', 'isolated-test-key')
    fields = dict(symbol='BTCUSDT', side='LONG', entry=Decimal('100'), sl=Decimal('95'), targets=[Decimal('110')])
    fields[field] = value
    request = types.SimpleNamespace(headers={'X-TV-Secret': 'isolated-test-key'})
    with pytest.raises(HTTPException) as denied:
        await tv.tradingview_webhook(tv.TVSignal(**fields), request)
    assert denied.value.status_code == 400 and message in denied.value.detail
    assert not s.query(WebCommandAudit).count()
    assert not s.query(Recommendation).count() and not s.query(PublicationDelivery).count()


async def test_tradingview_wire_size_limit_preserves_exact_accepted_notes(registry, monkeypatch):
    import json
    import httpx
    from fastapi import FastAPI
    from capitalguard.infrastructure.db.models import WebCommandAudit
    from capitalguard.application.services.tradingview_intake import list_pending_drafts
    import capitalguard.interfaces.webhook.tradingview as tv

    s = registry()
    analyst, _ = _analyst(s, 880110)
    analyst_id = analyst.id
    registry.remove()
    monkeypatch.setattr(tv, 'TRADINGVIEW_ANALYST_TELEGRAM_ID', analyst.telegram_user_id)
    monkeypatch.setattr(tv.settings, 'TV_WEBHOOK_SECRET', 'isolated-test-key')
    app = FastAPI()
    app.include_router(tv.router)
    fields = dict(symbol='BTCUSDT', side='LONG', entry=100, sl=95, targets=[110], notes='')

    def encode(data):
        return json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode('utf-8')

    remaining = tv.TV_MAX_BODY_BYTES - len(encode(fields)) - 2
    notes = ' ' + '📝' * (remaining // 4) + 'x' * (remaining % 4) + ' '
    exact = encode({**fields, 'notes': notes})
    assert len(exact) == 40_960 and len(exact.decode('utf-8')) < len(exact)

    async def chunks(data):
        for offset in range(0, len(data), 3_000):
            yield data[offset:offset + 3_000]

    headers = {'X-TV-Secret': 'isolated-test-key', 'Content-Type': 'application/json'}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://synthetic.invalid') as client:
        out = await client.post('/webhook/tradingview', content=chunks(exact + b' '), headers=headers)
        assert out.status_code == 413 and '40960 bytes' in out.json()['detail']
        assert registry().query(WebCommandAudit).count() == 0
        out = await client.post('/webhook/tradingview', content=chunks(exact), headers=headers)
        assert out.status_code == 200 and out.json()['status'] == 'PENDING_ANALYST_REVIEW'
    checked = registry()
    row, = list_pending_drafts(checked, analyst_id)
    assert row.response_json['terms']['notes'] == notes
    assert checked.query(Recommendation).count() == checked.query(PublicationDelivery).count() == 0
