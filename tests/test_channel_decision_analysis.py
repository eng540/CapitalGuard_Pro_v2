"""Synthetic publication receipts and private Telegram reads; no real messages."""
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from capitalguard.domain.entry_plan import EntryPlan
from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX
from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage, Recommendation, RecommendationStatusEnum, User, UserTrade
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.infrastructure.notify.telegram import TelegramNotifier
from capitalguard.interfaces.telegram import commands
from capitalguard.interfaces.telegram.keyboards import public_channel_keyboard


@pytest.fixture
def publication(db_session, monkeypatch):
    users = UserRepository(db_session)
    publisher = users.find_or_create(telegram_id=881001, first_name='test publisher')
    subscriber = users.find_or_create(telegram_id=881002, first_name='test subscriber')
    subscriber.is_active = True
    def create(kind=None, *, posted=True, channel=-1000100):
        fields = {}
        if kind == 'PLAN':
            fields = dict(native_order_kind=kind, native_acceptance_revision='telegram-plan:reviewed-test',
                          entry_plan_terms=EntryPlan.from_terms([{'price': '100', 'weight': '100'}], 900000).as_terms())
        elif kind == 'LIMIT':
            fields = dict(native_order_kind=kind, native_acceptance_revision='native-test:reviewed')
        rec = Recommendation(analyst_id=publisher.id, asset='BTCUSDT', side='LONG', entry=100, stop_loss=95,
                             targets=[{'price': '108', 'close_percent': 37.5}, {'price': '113', 'close_percent': 62.5}],
                             status=RecommendationStatusEnum.ACTIVE, market='Spot', open_size_percent=62.5,
                             notes='ANALYST NOTE ON THE FACE', **fields)
        db_session.add(rec)
        db_session.flush()
        post = PublishedMessage(recommendation_id=rec.id, telegram_channel_id=channel, telegram_message_id=18)
        receipt = PublicationDelivery(recommendation_id=rec.id, telegram_channel_id=channel, telegram_message_id=18,
                                      operation='CREATE', status='SENT' if posted else 'PENDING',
                                      idempotency_key=f'fixture-channel-decision-{rec.id}')
        db_session.add_all([post, receipt]); db_session.flush()
        return rec, receipt
    monkeypatch.setattr(commands, 'independent_read_session', lambda: nullcontext(db_session))
    return subscriber, create


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', [None, 'PLAN', 'LIMIT'])
async def test_private_start_reads_published_source_for_a_verified_nonowner_without_mutation(db_session, publication, kind, monkeypatch):
    actor, create = publication
    rec, receipt = create(kind)
    assert rec.analyst_id != actor.id
    actor_id = actor.telegram_user_id
    reader = AsyncMock(return_value=NS(user=NS(id=actor_id), status='member'))
    keyboard = public_channel_keyboard(rec.id, 'FixtureBot', **({'plan_delivery_id': receipt.id} if kind == 'PLAN' else {'scalar_delivery_id': receipt.id}))
    action = [button for row in keyboard.inline_keyboard for button in row if button.text == '🛡️ سجل التوصية'][0]
    token = action.url.split('start=')[1]
    assert keyboard.inline_keyboard[0][0].url.split('start=')[1].startswith('track_')
    message = NS(reply_text=AsyncMock(), reply_html=AsyncMock())
    update = NS(effective_user=NS(id=actor_id), effective_chat=NS(id=actor_id,type='private'), effective_message=message)
    standard = AsyncMock(side_effect=AssertionError('must not dispatch registration or tracking'))
    monkeypatch.setattr(commands, '_standard_start_cmd', standard)
    commit = Mock(side_effect=AssertionError('analysis must never commit'))
    monkeypatch.setattr(db_session, 'commit', commit)
    before = tuple(db_session.query(m).count() for m in (User, UserTrade, PublishedMessage, PublicationDelivery))
    await commands.start_cmd(update, NS(args=[token], bot=NS(get_chat_member=reader)))
    reader.assert_awaited_once_with(chat_id=receipt.telegram_channel_id, user_id=actor_id)
    message.reply_html.assert_awaited_once()
    text = message.reply_html.await_args.args[0]
    assert 'تحليل التوصية المسجّلة' in text and 'BTCUSDT' in text and '62.5%' in text
    assert 'مخارج الأهداف' in text and 'النتيجة الكلية وأساسها' in text
    assert 'الحجم المتبقي' in text
    assert 'ANALYST NOTE' not in text and 'test publisher' not in text and str(actor_id) not in text
    assert not message.reply_html.await_args.kwargs and 'start=' not in text
    assert tuple(db_session.query(m).count() for m in (User, UserTrade, PublishedMessage, PublicationDelivery)) == before
    standard.assert_not_called(); commit.assert_not_called(); message.reply_text.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['no_identity', 'different_chat', 'inactive', 'no_membership', 'unsent', 'paper'])
async def test_private_analysis_denial_does_not_render_source_or_enter_regular_start(publication, state, monkeypatch):
    actor, create = publication
    rec, receipt = create(posted=state != 'unsent')
    if state == 'paper':
        rec.native_order_kind = 'LIMIT'
        rec.native_acceptance_revision = PAPER_REVISION_PREFIX + 'fixture'
    actor.is_active = state != 'inactive'
    actor_id = actor.telegram_user_id
    message = NS(reply_text=AsyncMock(), reply_html=AsyncMock())
    user = None if state == 'no_identity' else NS(id=actor_id)
    update = NS(effective_user=user, effective_chat=NS(type='private',id=actor_id+int(state=='different_chat')), effective_message=message)
    bot = NS(get_chat_member=AsyncMock(return_value=NS(user=NS(id=actor_id),status='left')))
    standard = AsyncMock()
    monkeypatch.setattr(commands, '_standard_start_cmd', standard)
    await commands.start_cmd(update, NS(args=[f'analysis_post_{receipt.id}'],bot=bot))
    message.reply_text.assert_awaited_once_with(commands._CHANNEL_ANALYSIS_DENIED)
    message.reply_html.assert_not_awaited(); standard.assert_not_awaited()
    assert bot.get_chat_member.await_count == int(state == 'no_membership')


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', [None, 'PLAN', 'LIMIT'])
async def test_bound_channel_publish_and_close_keep_analysis_separate_from_tracking(publication, kind):
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    _, create = publication
    row, receipt = create(kind)
    rec = RecommendationRepository._to_entity(row)
    notifier = TelegramNotifier.__new__(TelegramNotifier)
    notifier._bot_username = 'FixtureBot'
    notifier._send_text = AsyncMock(return_value=(receipt.telegram_channel_id, 18))
    notifier._edit_text = AsyncMock(return_value=True)
    scoped = {'plan_delivery_id':receipt.id} if kind == 'PLAN' else {'scalar_delivery_id':receipt.id}
    keyboard = public_channel_keyboard(rec.id, 'FixtureBot', **scoped)
    await notifier.post_to_channel(receipt.telegram_channel_id, rec, keyboard, **(scoped if kind == 'PLAN' else {}))
    public_text = notifier._send_text.await_args.args[1]
    assert 'TP1:' in public_text and 'TP2:' in public_text and '37.5%' in public_text and '62.5%' in public_text
    # Item 25: short analyst notes are part of the published face, exactly
    # as the creation preview promises (long notes stay in the record);
    # the analysis/result terms below still never reach the face.
    assert '📝 ANALYST NOTE ON THE FACE' in public_text
    assert not any(term in public_text for term in ('Risk', 'Diff', 'العائد', 'النتيجة', 'startapp='))
    assert '🛡️ سجل التوصية' in [item.text for line in notifier._send_text.await_args.args[2].inline_keyboard for item in line]
    row.status = RecommendationStatusEnum.CLOSED
    closed = RecommendationRepository._to_entity(row)
    assert await notifier.edit_recommendation_card_by_ids(receipt.telegram_channel_id, 18, closed, **scoped)
    assert [[item.text for item in line] for line in notifier._edit_text.await_args.args[3].inline_keyboard] == [['👁️ متابعة التوصية', '🛡️ سجل التوصية']]
