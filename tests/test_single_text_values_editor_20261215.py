"""One reply uses the current in-memory preview, never the execution path."""
import asyncio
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
    tsh.record_displayed_version(draft, 12)  # as send_creation_preview does at send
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
    assert draft['entry_terms']==[{'price':Decimal('10'),'weight':Decimal('60')},{'price':Decimal('9'),'weight':Decimal('40')}]
    assert draft['leverage']==7 and not draft.get('entry_resolved_from_market')
    card=ctx.bot.edit_message_text.await_args.kwargs['text']
    assert '10 (60%) | 9 (40%)' in card and 'إغلاق شمعة 1h دون' in card and '33.33%' in card and '&lt;fixture&gt;' in card
    # Futures weighted plans are approvable now (ordered aggTrade evidence).
    assert tsh.preview_blockers(draft) == []
    assert any(':ok:' in b.callback_data for row in tsh.preview_keyboard(draft).inline_keyboard for b in row)
    await submit(ctx,raw)
    assert ctx.bot.edit_message_text.await_count==1


@pytest.mark.asyncio
@pytest.mark.parametrize('raw', ['entry=10@60 9@50', 'targets=12@60 14@50', 'targets=14@50 12@50',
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
    assert tsh.preview_blockers(original) == []
    edited = tsh._apply_values_text(original, 'notes=keep this as a range')
    assert edited['entry_high'] == 10 and edited['stop_close'] == '1h' and tsh.preview_blockers(edited) == []
    block_review = AsyncMock()
    monkeypatch.setattr(ch, 'show_review_card', block_review)
    approval = ch.text_signal_approve_entry
    while hasattr(approval, '__wrapped__'):
        approval = approval.__wrapped__
    trigger = NS(data=f'txtrec:ok:{edited["pid"]}', answer=AsyncMock(), edit_message_text=AsyncMock())
    ctx = NS(user_data={tsh.PREVIEW_KEY: edited})
    await approval(NS(callback_query=trigger), ctx, None, None)
    assert ch.DRAFT_KEY in ctx.user_data and block_review.called
    assert ctx.user_data[ch.DRAFT_KEY]['entry_plan_terms']['legs'][0]['price_to'] == '10'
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


@pytest.mark.asyncio
@pytest.mark.parametrize('replace_preview', [False, True])
async def test_overlapping_webhook_updates_cannot_save_twice_or_approve_old_values(monkeypatch, replace_preview):
    from capitalguard.interfaces.telegram import conversation_handlers as ch

    draft, ctx, query, user = setup(monkeypatch)
    await tsh.text_signal_callback(NS(callback_query=query), ctx, db_user=user)
    ready, resume = asyncio.Event(), asyncio.Event()

    async def edit(**kwargs):
        ready.set()
        await resume.wait()

    ctx.bot.edit_message_text.side_effect = edit
    saving = asyncio.create_task(submit(ctx, 'entry=9'))
    await ready.wait()
    try:
        await submit(ctx, 'entry=8')
        assert ctx.bot.edit_message_text.await_count == 1
        action = NS(data=f'txtrec:ok:{draft["pid"]}', answer=AsyncMock())
        approve = ch.text_signal_approve_entry
        while hasattr(approve, '__wrapped__'):
            approve = approve.__wrapped__
        await approve(NS(callback_query=action), ctx, None, None)
        assert 'انتظر' in action.answer.await_args.args[0] and ch.DRAFT_KEY not in ctx.user_data
        if replace_preview:
            ctx.user_data[tsh.PREVIEW_KEY] = dict(draft, pid='newer', entry=11)
    finally:
        resume.set()
        await saving
    if replace_preview:
        assert tsh.get_preview(ctx)['entry'] == 11 and draft['entry'] == 10
    else:
        assert draft['entry'] == 9 and (42, 91) not in tsh._EDIT_REGISTRY


@pytest.mark.asyncio
@pytest.mark.parametrize('shape', ['weighted', 'range', 'close', 'unread_close', 'plain'])
async def test_real_single_truth_reader_to_initial_preview_preserves_plan(monkeypatch, shape):
    from capitalguard.application.services import historical_single_truth as single

    entry_text = {'weighted': 'Entry 1: 100 (60%)\nEntry 2: 95 (40%)',
                  'range': 'Entry Zone: 100 - 95'}.get(shape, 'Entry: 100')
    stop_text = 'Stop 80 on 1h close' if shape in {'close', 'unread_close'} else 'Stop 80'
    text = f'#AVAX LONG Futures\n{entry_text}\n{stop_text}\nTarget: 120 (100%)'
    answer = {
        'message_kind': 'SIGNAL', 'asset': {'value':'AVAX', 'evidence':'#AVAX'},
        'side': {'value':'LONG', 'source':'STATED', 'evidence':'LONG'},
        'market': {'value':'FUTURES', 'evidence':'Futures'},
        'entry_kind': {'weighted':'LADDER', 'range':'ZONE'}.get(shape, 'SINGLE'),
        'entries': {
            'weighted': [{'price':100, 'pct':60, 'evidence':'100 (60%)'}, {'price':95, 'pct':40, 'evidence':'95 (40%)'}],
            'range': [{'price':100, 'price_to':95, 'evidence':'100 - 95'}],
        }.get(shape, [{'price':100, 'evidence':'100'}]),
        'stop_loss': {'value':80, 'evidence':'80'},
        'targets': [{'price':120, 'pct':100, 'evidence':'120 (100%)'}],
    }
    if shape == 'close':
        answer['stop_close'] = {'value':'1h', 'evidence':'1h close'}
    call = AsyncMock(return_value=answer)
    monkeypatch.setenv('AI_SERVICE_URL', 'https://synthetic.invalid')
    monkeypatch.setattr(single, 'single_truth_live', lambda: True)
    monkeypatch.setattr(single, 'make_reader_call', lambda _: call)
    draft = await tsh.build_preview_from_text(text, 3, 4, None)
    assert call.await_count == 1 and draft is not None
    body = tsh.render_preview_card(draft)
    if shape == 'weighted':
        assert '100 (60%) | 95 (40%)' in body and tsh._value_terms(draft)['entry'] == '100@60 95@40'
    if shape == 'range':
        assert '100–95' in body and draft['entry_high'] == '95'
    if shape == 'close':
        assert 'إغلاق شمعة 1h' in body and draft['stop_close'] == '1h'
    if shape == 'unread_close':
        assert 'شرط الوقف غير مقروء' in body and tsh._value_terms(draft)['stop_condition'] is None
    assert tsh._plan_needs_review(draft) is (shape != 'plain')
    # Weighted/zone/close Futures plans carry an approve button now;
    # only the unread stop condition still blocks approval.
    assert any(':ok:' in b.callback_data for row in tsh.preview_keyboard(draft).inline_keyboard for b in row) is (shape != 'unread_close')


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['zone', 'unread_entry', 'close', 'unread_zone'])
async def test_legacy_reader_adapter_retains_levels_and_flags_unrepresented_terms(monkeypatch, kind):
    from capitalguard.application.services import historical_ai_routing as routing
    from capitalguard.application.services import historical_ai_shadow as shadow
    from capitalguard.application.services import historical_single_truth as single

    raw = 'AVAX LONG Futures\nEntry: 100\nStop 80\nTarget 120'
    data = dict(asset='AVAXUSDT', market='Futures', side='LONG', entry=100, stop_loss=80,
                targets=[{'price':120, 'close_percent':100}])
    unread = []
    if kind == 'zone':
        raw = raw.replace('Entry: 100', 'Entry: 100 - 95')
        data.update(entry_high=95, entry_kind='ZONE')
    if kind == 'unread_entry':
        raw = raw.replace('Entry: 100', 'Entry: 100\nEntry 2: 95')
        unread = ['95']
    if kind == 'unread_zone':
        raw = raw.replace('Entry: 100', 'Entry: 100 - 95')
    if kind == 'close':
        raw = raw.replace('Stop 80', 'Stop 80 on 1h close')
        data['stop_close'] = '1h'
    reading = routing.RoutingDecision(routing.AI_PARSED, True, 'PARSED', 'fixture', data)
    monkeypatch.setenv('AI_SERVICE_URL', 'https://synthetic.invalid')
    monkeypatch.setattr(single, 'single_truth_live', lambda: False)
    monkeypatch.setattr(routing, 'make_http_ai_call', lambda *_a, **_kw: None)
    monkeypatch.setattr(shadow, 'make_ai_first_call', lambda _: (None, None))
    monkeypatch.setattr(routing, 'route_text_ai_first_verified', AsyncMock(return_value=(reading, unread)))
    draft = await tsh.build_preview_from_text(raw, 3, 4, None)
    assert tsh._plan_needs_review(draft)
    if kind.startswith('unread'):
        with pytest.raises(ValueError, match='ordered evidence source'):
            tsh.seed_draft_from_preview(draft)
    else:
        assert tsh.seed_draft_from_preview(draft)['entry_plan_terms']
    if kind == 'zone':
        assert draft['entry_high'] == 95
    if kind == 'close':
        assert draft['stop_close'] == '1h'
    if kind == 'unread_entry':
        # Named unread information, never promoted to an entry leg by template.
        assert draft['unread_numbers'] == ['95'] and not draft.get('entry_unread')
    if kind == 'unread_zone':
        assert draft['entry_unread']



def test_range_can_be_edited_in_same_preview_without_flattening(monkeypatch):
    draft, *rest = setup(monkeypatch)
    edited = tsh._apply_values_text(draft, 'entry=9..10')
    assert edited['entry_terms'] == [{'price':Decimal(9), 'price_to':Decimal(10)}]
    assert tsh._value_terms(edited)['entry'] == '9..10'
    assert '9–10' in tsh.render_preview_card(edited)
    assert tsh._plan_needs_review(edited)
    seeded = tsh.seed_draft_from_preview(edited)
    assert seeded['entry_plan_terms']['legs'] == [
        {'kind': 'LIMIT', 'price': '9', 'weight': '100', 'price_to': '10'}]
