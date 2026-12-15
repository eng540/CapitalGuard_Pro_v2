"""One reply uses the current in-memory preview, never the execution path."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from capitalguard.interfaces.telegram import text_signal_handler as tsh


def setup(monkeypatch, *, kind='private', owner=42):
    draft = tsh.new_preview_state('synthetic', dict(asset='LINKUSDT', side='LONG', market='Futures',
                    entry=10, stop_loss=7, targets=[{'price': 12, 'close_percent':100}]), 13, None)
    draft.update(order_type='LIMIT', card_message_id=12, entry_resolved_from_market=True)
    context = NS(user_data={tsh.PREVIEW_KEY:draft}, bot=NS(edit_message_text=AsyncMock(),delete_message=AsyncMock()))
    source = NS(chat_id=42, chat=NS(type=kind), message_id=12,
                reply_html=AsyncMock(return_value=NS(message_id=91)))
    query = NS(data=f'txtrec:ed:values:{draft["pid"]}', message=source, from_user=NS(id=owner), answer=AsyncMock())
    active=NS(is_active=True)
    monkeypatch.setattr(tsh,'_is_analyst_user',lambda *_:True)
    monkeypatch.setattr(tsh,'_resolve_db_user',lambda *_:active)
    tsh._EDIT_REGISTRY.clear()
    return draft, context, query, active


async def submit(context, raw, *, owner=42, chat='private'):
    msg=NS(chat_id=42, chat=NS(type=chat), from_user=NS(id=owner), text=raw, reply_to_message=NS(message_id=91),
           reply_text=AsyncMock(),reply_html=AsyncMock(return_value=NS(message_id=15)))
    await tsh.text_signal_correction(NS(message=msg),context)
    return msg


@pytest.mark.asyncio
async def test_single_prompt_validates_and_renders_all_fields_without_replay(monkeypatch):
    draft,ctx,q,user=setup(monkeypatch)
    keyboard=[b.callback_data for r in tsh.preview_keyboard(draft).inline_keyboard for b in r]
    assert sum(':ed:' in b for b in keyboard)==1 and any(':ed:values:' in b for b in keyboard)
    await tsh.text_signal_callback(NS(callback_query=q),ctx,db_user=user)
    assert q.message.reply_html.await_count==1 and 'stop_condition=' in q.message.reply_html.await_args.args[0]
    previous=draft['pid']
    raw='asset=AVAXUSDT\nside=LONG\nmarket=Futures\nentry=10@60 9@40\ntargets=12@33.33 14@66.67\nstop=8\nstop_condition=1h\nleverage=7\nnotes=<fixture>'
    msg=await submit(ctx,raw)
    assert not msg.reply_text.called and ctx.bot.edit_message_text.await_count==1
    assert draft['pid']!=previous and '_fixture' not in draft and draft['asset']=='AVAXUSDT'
    assert draft['edited_entry_legs']==[{'price':Decimal('10'),'weight':Decimal('60')},{'price':Decimal('9'),'weight':Decimal('40')}]
    assert draft['leverage']==7 and not draft.get('entry_resolved_from_market')
    card=ctx.bot.edit_message_text.await_args.kwargs['text']
    assert '10 (60%) | 9 (40%)' in card and 'إغلاق شمعة 1h دون' in card and '33.33%' in card and '&lt;fixture&gt;' in card
    assert any('للمراجعة فقط' in reason for reason in tsh.preview_blockers(draft))
    assert not any(':ok:' in b.callback_data for row in tsh.preview_keyboard(draft).inline_keyboard for b in row)
    await submit(ctx,raw)
    assert ctx.bot.edit_message_text.await_count==1


@pytest.mark.asyncio
@pytest.mark.parametrize('raw', ['entry=10@60 9@30', 'targets=12@20 14@70', 'targets=14@50 12@50',
                                   'entry=9@50 10@50', 'entry=10@50 9@50\nstop=9.5',
                                   'stop_condition=1h or touch', 'leverage=7\nmarket=spot',
                                   'asset=LINKUSDT\nasset=ETHUSDT', 'card_message_id=5'])
async def test_bad_edit_changes_nothing_and_may_be_retried(monkeypatch, raw):
    draft,ctx,q,user=setup(monkeypatch)
    await tsh.text_signal_callback(NS(callback_query=q),ctx,db_user=user)
    before=dict(draft)
    msg=await submit(ctx,raw)
    assert draft==before and msg.reply_text.await_count==1 and not ctx.bot.edit_message_text.called
    assert (42,91) in tsh._EDIT_REGISTRY


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['foreign', 'group', 'new_preview', 'expired', 'changed_market', 'revoked'])
async def test_only_current_owned_private_analyst_reply_can_edit(monkeypatch,failure):
    draft,ctx,q,user=setup(monkeypatch)
    await tsh.text_signal_callback(NS(callback_query=q),ctx,db_user=user)
    if failure=='new_preview':
        ctx.user_data[tsh.PREVIEW_KEY]=dict(draft,pid='another-preview')
    if failure=='expired':
        draft['issued_at']=(datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()
    if failure=='changed_market':
        draft['market']='Spot'
    if failure=='revoked':
        user.is_active=False
    await submit(ctx,'entry=8', owner=99 if failure=='foreign' else 42, chat='group' if failure=='group' else 'private')
    assert draft['entry']==10 and not ctx.bot.edit_message_text.called


@pytest.mark.asyncio
@pytest.mark.parametrize('where,owner,card', [('group',42,12),('private',9,12),('private',42,90)])
async def test_unbound_card_cannot_open_prompt(monkeypatch,where,owner,card):
    draft,ctx,q,user=setup(monkeypatch,kind=where,owner=owner)
    q.message.message_id=card
    await tsh.text_signal_callback(NS(callback_query=q),ctx,db_user=user)
    assert q.answer.await_args.kwargs['show_alert'] and not q.message.reply_html.called


@pytest.mark.asyncio
async def test_supported_edits_keep_existing_flow_and_render_fallback_once(monkeypatch):
    draft,ctx,q,user=setup(monkeypatch)
    await tsh.text_signal_callback(NS(callback_query=q),ctx,db_user=user)
    ctx.bot.edit_message_text.side_effect=RuntimeError('fixture')
    msg=await submit(ctx,'entry=9\ntargets=12@100')
    assert draft['entry']==9 and draft['card_message_id']==15 and not tsh.preview_blockers(draft)
    assert msg.reply_html.await_count==1


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['ed:entry', 'mk:Spot', 'ot:MARKET'])
async def test_old_card_controls_only_open_same_editor(monkeypatch, action):
    draft, ctx, query, user = setup(monkeypatch)
    query.data = f'txtrec:{action}:{draft["pid"]}'
    await tsh.text_signal_callback(NS(callback_query=query), ctx, db_user=user)
    assert not ctx.bot.edit_message_text.called
    assert query.message.reply_html.await_count == 1
    assert draft['entry'] == 10 and draft['market'] == 'Futures' and draft['order_type'] == 'LIMIT'
    submitter = await submit(ctx, 'market=Spot\norder_type=MARKET\nentry=9\ntargets=12')
    assert not submitter.reply_text.called and draft['market'] == 'Spot' and draft['order_type'] == 'MARKET'
    assert tsh.seed_draft_from_preview(draft)['entry'] == Decimal(9)


@pytest.mark.asyncio
async def test_neither_card_update_nor_replacement_means_no_save(monkeypatch):
    draft, ctx, query, user = setup(monkeypatch)
    await tsh.text_signal_callback(NS(callback_query=query), ctx, db_user=user)
    ctx.bot.edit_message_text.side_effect = RuntimeError('fixture')
    before = dict(draft)
    msg = NS(chat_id=42, chat=NS(type='private'), from_user=NS(id=42), text='entry=9',
             reply_to_message=NS(message_id=91), reply_text=AsyncMock(), reply_html=AsyncMock(side_effect=RuntimeError('fixture')))
    await tsh.text_signal_correction(NS(message=msg), ctx)
    assert draft == before and (42, 91) in tsh._EDIT_REGISTRY
    assert 'لم تُحفظ' in msg.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_advanced_plan_is_not_flattened_and_can_be_deliberately_replaced(monkeypatch):
    from capitalguard.interfaces.telegram import conversation_handlers as ch

    original = tsh.new_preview_state('synthetic', dict(asset='AVAXUSDT', side='LONG', market='Futures',
        entry=9, entry_high=10, entry_kind='ZONE', stop_loss=8, stop_close='1h',
        targets=[{'price': 12, 'close_percent':100}]), 13, None)
    original['order_type'] = 'LIMIT'
    assert '9 | 10' in tsh.render_preview_card(original) and 'إغلاق شمعة 1h' in tsh.render_preview_card(original)
    assert tsh.preview_blockers(original)
    edited = tsh._apply_values_text(original, 'notes=keep this as a range')
    assert edited['entry_high'] == 10 and edited['stop_close'] == '1h' and tsh.preview_blockers(edited)
    block_review = AsyncMock()
    monkeypatch.setattr(ch, 'show_review_card', block_review)
    approval = ch.text_signal_approve_entry
    while hasattr(approval, '__wrapped__'):
        approval = approval.__wrapped__
    trigger = NS(data=f'txtrec:ok:{edited["pid"]}', answer=AsyncMock(), edit_message_text=AsyncMock())
    ctx = NS(user_data={tsh.PREVIEW_KEY: edited})
    await approval(NS(callback_query=trigger), ctx, None, None)
    assert ch.DRAFT_KEY not in ctx.user_data and not block_review.called
    scalar = tsh._apply_values_text(edited, 'entry=9@100\nstop_condition=touch')
    assert 'entry_high' not in scalar and not scalar['stop_close'] and not tsh.preview_blockers(scalar)
    assert tsh.seed_draft_from_preview(scalar)['entry'] == Decimal(9)


@pytest.mark.asyncio
async def test_save_never_calls_ai_replay_or_creation_review(monkeypatch):
    from capitalguard.interfaces.telegram import conversation_handlers as ch

    draft, ctx, query, user = setup(monkeypatch)
    calls = [AsyncMock() for _ in range(3)]
    monkeypatch.setattr(tsh, 'read_signal_text', calls[0])
    monkeypatch.setattr(tsh, '_handoff_to_historical', calls[1])
    monkeypatch.setattr(ch, 'show_review_card', calls[2])
    await tsh.text_signal_callback(NS(callback_query=query), ctx, db_user=user)
    await submit(ctx, 'entry=9')
    assert draft['entry'] == Decimal(9) and len(ctx.user_data) == 1
    assert all(not action.called for action in calls)


def test_candle_price_not_carried_to_other_asset():
    p = dict(asset='BTCUSDT', entry=100, entry_resolved_from_market=True, market='Futures', order_type='MARKET')
    new = tsh._apply_values_text(p, 'asset=ETHUSDT')
    assert new['entry'] is None and not new.get('entry_resolved_from_market')
