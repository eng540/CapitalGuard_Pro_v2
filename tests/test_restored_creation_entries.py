from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.ext import ConversationHandler

from capitalguard.infrastructure.db.models import UserType
from capitalguard.interfaces.telegram import conversation_handlers as ch, text_signal_handler as tsh


@pytest.mark.asyncio
@pytest.mark.parametrize('role', ['owner', 'assigned', 'trader'])
@pytest.mark.parametrize('method', ['interactive','editor','quick'])
async def test_each_restored_menu_choice_routes_by_actor_role_and_does_not_write(monkeypatch, role, method):
    analyst = role != 'trader'
    actor = NS(id=101 if role == 'owner' else 202)
    user = NS(id=actor.id,is_active=True,user_type=UserType.ANALYST if analyst else UserType.TRADER)
    ctx=NS(user_data={}, bot_data={})
    query=NS(data=f'method_{method}',from_user=actor,answer=AsyncMock())
    update=NS(effective_user=actor,callback_query=query,message=None)
    edit=AsyncMock()
    monkeypatch.setattr(ch,'handle_timeout',AsyncMock(return_value=False))
    monkeypatch.setattr(ch,'safe_edit_message',edit)
    monkeypatch.setattr(ch,'get_service',Mock(return_value=NS(get_recent_assets_for_user=Mock(return_value=['BTCUSDT']))))
    # Skip only the outer DB transaction wrapper. Keep real active-user / analyst guards.
    auth = __import__('capitalguard.interfaces.telegram.auth',fromlist=['get_db_user'])
    monkeypatch.setattr(auth,'get_db_user',Mock(return_value=user))
    result=await ch.method_chosen.__wrapped__(update,ctx,db_session=Mock())
    if analyst:
        assert result == (ch.AWAITING_ASSET if method=='interactive' else ch.AWAIT_TEXT_INPUT)
        edit.assert_awaited_once()
    else:
        assert result is None and ctx.user_data=={}
        assert query.answer.await_args.kwargs['show_alert'] is True
        edit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('role',['owner','assigned','trader'])
@pytest.mark.parametrize('method,raw',[('rec','BTCUSDT LONG 100 95 110@100'),
    ('editor','Asset: BTCUSDT\nSide: LONG\nMarket: Spot\nEntry: 100\nSL: 95\nTPs: 110@100\nNotes: Example'),
    ('guided','100 95 110@100')])
async def test_restored_numeric_paths_open_same_editable_approval_preview(monkeypatch,role,method,raw):
    actor=NS(id=101 if role=='owner' else 202,is_bot=False)
    trader=role=='trader'
    user=NS(id=actor.id,is_active=True,user_type=UserType.TRADER if trader else UserType.ANALYST)
    message=NS(text=raw,message_id=7,chat_id=actor.id,chat=NS(type='private'),from_user=actor,
               date=datetime.now(timezone.utc),reply_text=AsyncMock(),reply_html=AsyncMock(return_value=NS(message_id=8)))
    update=NS(message=message,effective_message=message,effective_user=actor,callback_query=None,effective_chat=message.chat)
    ctx=NS(user_data={ch.DRAFT_KEY:({'asset':'BTCUSDT','market':'Futures','side':'LONG','order_type':'LIMIT'}
                                   if method=='guided' else {'input_mode':method})})
    monkeypatch.setattr(ch,'handle_timeout',AsyncMock(return_value=False))
    monkeypatch.setattr(tsh,'_resolve_db_user',Mock(return_value=user))
    svc=NS(_validate_recommendation_data=Mock(),create_and_publish_recommendation_async=AsyncMock())
    monkeypatch.setattr(ch,'get_service',lambda *_:svc)
    legacy=AsyncMock(return_value=ch.AWAITING_REVIEW)
    monkeypatch.setattr(ch,'show_review_card',legacy)
    outcome=await (ch.prices_handler if method=='guided' else ch.received_text_input)(update,ctx)
    assert outcome == ConversationHandler.END
    assert ch.DRAFT_KEY not in ctx.user_data
    legacy.assert_not_awaited()
    svc.create_and_publish_recommendation_async.assert_not_awaited()
    preview=tsh.get_preview(ctx)
    if trader:
        assert preview is None
        message.reply_html.assert_not_awaited()
        message.reply_text.assert_awaited_once()
    else:
        assert preview['asset']=='BTCUSDT' and preview['order_type']=='LIMIT'
        assert Decimal(str(preview['entry']))==Decimal('100') and Decimal(str(preview['stop_loss']))==Decimal('95')
        assert preview['targets']==[{'price':Decimal('110'),'close_percent':100.0}]
        assert not tsh.preview_blockers(preview)
        assert preview['notes']==('Example' if method=='editor' else None)
        markup=message.reply_html.await_args.kwargs['reply_markup']
        assert any('تعديل القيم' in b.text for row in markup.inline_keyboard for b in row)
        assert any((b.callback_data or '').startswith('txtrec:ok:') for row in markup.inline_keyboard for b in row)
