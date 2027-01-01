"""Diagnostic only: illustrative fresh synthetic text, not a replay of any user's ENA source."""
from copy import deepcopy
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from capitalguard.application.services import historical_ai_first_adapter as adapter
from capitalguard.application.services import historical_ai_routing as route
from capitalguard.application.services.historical_ai_shadow import gate_ai_decision, live_record
from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
from capitalguard.infrastructure.db.models import HistoricalSignal, Recommendation
from capitalguard.interfaces.telegram import historical_forwarding_handler as handler
from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
from tests.test_historical_forwarding_auto_progression import FakeProvider, HistoricalForwardingService, SOURCE_TIME, _auto_batch

TEXT = ("#LINKUSDT LONG\nEntry 1 - 8.1 CMP (50%)\nEntry 2 - 7.7 (50%)\n"
        "TP1 8.9\nTP2 9.4\nTP3 9.8\nTP4 10.2\n25% لكل هدف\n"
        "Stop loss: إغلاق ساعة تحت 7.2\nLeverage 5x")
REPLY = {'status':'success', 'data':{'asset':'LINKUSDT', 'side':'LONG', 'entry':'8.1', 'entry_kind':'LADDER',
         'stop_loss':'7.2', 'targets':[{'price':p} for p in ('8.9','9.4','9.8','10.2')], 'leverage': '5'}}


async def read(text, data=None):
    reply = deepcopy(data or REPLY)
    decision, unread = await route.route_text_ai_first_verified(route.NO_LOCAL, text, AsyncMock(return_value=reply))
    decision, contract = gate_ai_decision(decision, text, route.NO_LOCAL)
    record = live_record(decision, text, route.NO_LOCAL, None, contract)
    record['unread_numbers'] = unread
    return decision, record


@pytest.mark.asyncio
async def test_baseline_flattening_and_distinct_label_boundaries(db_session):
    decision, record = await read(TEXT)
    assert '7.7' in record['unread_numbers']
    # The reading itself declares entry_kind LADDER but carries no levels, so
    # its own contract blocks (MULTI_ENTRY); raw text never supplies a level.
    assert ('MULTI_ENTRY','entry') in adapter.blockers(record,TEXT)
    from capitalguard.application.services.historical_structured_review import source_review as _sr
    review = _sr(record, TEXT)
    assert review['entry_levels'] == [] and review['entry_levels_all'] == []
    assert review['entry_legs'] == [] and review['entry_evidence_unread'] is True
    assert [t['pct_observed'] for t in decision.data['targets']] == [False]*4
    assert 'stop_close' not in decision.data
    marked = handler._json_safe_reading(decision.data)
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text=TEXT)
    receipt.metadata_json = {**receipt.metadata_json,'ai_routing':record,'decision_reading':marked}
    db_session.flush()
    projection = HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id)
    provider = FakeProvider()
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=1, provider=provider)
    assert set(projection['conflicting_fields']) == {'entry','stop_close'}  # unread level + stop-close block
    assert projection['market_resolution']['source'] == 'INFERRED_FROM_LEVERAGE'
    assert result['items'][0]['reason'] == 'AUTO_PROGRESS_BLOCKED:SEMANTIC_REVIEW_REQUIRED'
    assert provider.calls == 0 and db_session.execute(select(HistoricalSignal)).scalars().all() == []
    assert db_session.execute(select(Recommendation)).scalars().all() == []
    card = build_single_result_card(handler._mark_market_assumption(handler._card_data_with_reading({},
        projection.get('canonical'), marked, projection.get('status')), projection), substatus=projection.get('status'),
        needs_review=True, review_reasons=tuple(adapter.review_reason_lines(record, TEXT)),
        allowed_actions=['EDIT', 'DISMISS'], callback_data_factory=lambda a: 'fixture:' + a,
        provenance={key:projection[key] for key in ('structured_review','missing_fields','conflicting_fields')},
        replay_result={'replay_status':'BLOCKED','reason':'SEMANTIC_REVIEW_REQUIRED'})
    # The unread second level is flagged as multiple orders, never shown as
    # a locally extracted weighted plan or as the scalar first price alone.
    assert 'أوامر متعددة' in card.text
    assert 'الدخول: <code>8.1</code>' not in card.text
    assert 'وقف الخسارة: إغلاق شمعة 1H تحت 7.2' in card.text
    assert 'حقول ناقصة: سعر الوقف' not in card.text and 'حقول تحتاج تصحيحًا:' in card.text
    assert 'المحاكاة التاريخية مؤجلة' in card.text and 'نتيجة المحاكاة أدناه مؤقتة' not in card.text


@pytest.mark.asyncio
async def test_fully_read_ladder_levels_carried_weights_never_locally_filled():
    supplied = deepcopy(REPLY)
    supplied['data']['entry_high'] = '7.7'
    supplied['data']['stop_close'] = '1h'
    for target in supplied['data']['targets']:
        target['close_percent'] = 25
    decision, record = await read(TEXT,supplied)
    assert record['unread_numbers'] == []
    assert record['final_reading']['entry_kind'] == 'LADDER'
    assert [t['pct_observed'] for t in decision.data['targets']] == [True]*4
    # The AI reading carries both levels (entry + entry_high, LADDER) and the
    # shares, but no weights: levels travel with weight None (return
    # unresolved, money-only) — raw 50/50 weights are never copied in.
    assert adapter.blockers(record, TEXT) == []
    adapted = adapter.adapt(record,TEXT)
    assert adapted is not None and adapted['provisional'] is True
    assert adapted['reading']['entry_levels'] == [
        {'price': '8.1', 'weight_pct': None}, {'price': '7.7', 'weight_pct': None}]
    from capitalguard.application.services.historical_structured_review import source_review
    info = source_review(record, TEXT)
    assert info['entry_legs'] == [] and info['entry_levels'] == []
    assert info['target_share_each'] == '25' and info['stop_close_frames'] == ['1h']


@pytest.mark.asyncio
async def test_explicit_hour_close_and_explicit_shares_cannot_be_dropped():
    text = TEXT.replace('Entry 2 - 7.7 (50%)\n','')
    supplied = deepcopy(REPLY)
    supplied['data']['entry_kind'] = 'LIMIT'
    decision, record = await read(text,supplied)
    adapted = adapter.adapt(record,text)
    assert adapted is None  # stop-close unresolved still blocks the path
    assert ('STOP_CLOSE_UNRESOLVED','stop_close') in adapter.blockers(record, text)
    # 19:52: explicit shares the model dropped are flagged money-only, never filled locally.
    assert ('SHARES_NOT_CARRIED','targets') not in adapter.blockers(record, text)
    supplied['data']['stop_close'] = '1h'
    for target in supplied['data']['targets']:
        target['close_percent'] = 25
    decision, record = await read(text,supplied)
    correct = adapter.adapt(record,text)
    assert correct['reading']['stop_close'] == '1h'
    assert [t['pct'] for t in correct['reading']['target_levels']] == ['25']*4
    assert adapter.adapt((await read(text.replace('تحت', 'فوق'),supplied))[1],text.replace('تحت','فوق')) is None



def test_manual_incomplete_reading_opens_same_private_editor_without_receipt(monkeypatch):
    from tests.test_historical_handler_routing import Env, _no_origin
    from capitalguard.interfaces.telegram import text_signal_handler as tsh
    env = Env(monkeypatch, TEXT, ai=AsyncMock(return_value=REPLY))
    _no_origin(monkeypatch)
    msg = env.update.message
    msg.reply_html = AsyncMock()
    env.run()
    assert not env.staged and not env.discovered
    preview = tsh.get_preview(env.context)
    assert preview['review_only'] is True and preview['channel_info'] is None and preview['message_date'] is None
    assert preview['review_actor'] == msg.from_user.id and preview['review_chat'] == msg.chat_id
    assert 'قناة المصدر' in msg.reply_html.await_args.args[0]
    buttons = [b.callback_data for row in msg.reply_html.await_args.kwargs['reply_markup'].inline_keyboard for b in row]
    assert any(':ed:targets:' in b for b in buttons) and all(':rr:' not in b and ':fw:' not in b for b in buttons)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, 'foreign_owner', 'foreign_chat', 'no_receipt', 'foreign_batch', 'dismissed'])
async def test_semantic_review_edit_offer_and_owned_preview(failure):
    from types import SimpleNamespace as NS
    from unittest.mock import MagicMock
    from capitalguard.interfaces.telegram import text_signal_handler as tsh
    item = {'status': 'REVIEW_REQUIRED', 'reason': 'AUTO_PROGRESS_BLOCKED:SEMANTIC_REVIEW_REQUIRED'}
    assert handler._edit_allowed([item]) and not handler._edit_allowed([{**item, 'reason': 'UNKNOWN'}])
    receipt = NS(batch_id=11 if failure != 'foreign_batch' else 17, forwarding_user_id=4, receiver_chat_id=91,
                 source_chat_id=None, raw_text=TEXT)
    session = MagicMock()
    session.get.return_value = None if failure == 'no_receipt' else receipt
    reading = {'asset': 'LINKUSDT', 'side': 'LONG', 'entry': '8.1', 'stop_loss': '7.2',
               'targets': [{'price':'8.9','close_percent':100}], 'stop_close':'1h'}
    records = [(reading, {'metadata': {'forwarding_receipt_id':65, 'semantic_projection': {
        'missing_fields':['market'], 'conflicting_fields':['entry']}}}, 'CONFLICT')]
    assert handler._edit_offer_for_single_card(session, records, 'fixture') is None
    offer = handler._edit_offer_for_single_card(session, records, 'fixture', semantic_review=True)
    if failure == 'no_receipt':
        assert offer is None
        return
    assert offer['channel'] is None and offer['published_at'] is None and 'raw_text' not in offer
    batch = NS(requested_by_user_id=4, status='DISMISSED' if failure == 'dismissed' else 'REVIEW_REQUIRED',
               metadata_json={'edit_offer':offer})
    session.get.side_effect = [batch, receipt]
    actor = NS(id=44)
    chat_id = 99 if failure == 'foreign_chat' else 91
    message = NS(chat_id=chat_id, chat=NS(type='private'), message_id=7, reply_html=AsyncMock())
    query = NS(answer=AsyncMock(), message=message, from_user=actor)
    ctx = NS(user_data={})
    await handler._edit_press(query, ctx, session, NS(id=8 if failure == 'foreign_owner' else 4), 11)
    if failure:
        assert not message.reply_html.called and tsh.get_preview(ctx) is None
        return
    preview = tsh.get_preview(ctx)
    assert preview['stop_close'] == '1h' and preview['review_conflicts'] == ['entry']
    for action in ('rr','fw','hist'):
        query.data = f'txtrec:{action}:{preview["pid"]}'
        await tsh.text_signal_callback(NS(callback_query=query), ctx, session, NS(id=4))
    assert tsh.get_preview(ctx) is preview and not session.flush.called
    foreign = NS(callback_query=NS(from_user=NS(id=7), message=message, answer=AsyncMock(),
                                  data=f'txtrec:mk:Spot:{preview["pid"]}'))
    await tsh.text_signal_callback(foreign, ctx, session, NS(id=7))
    assert preview['market'] is None
    text = message.reply_html.await_args.args[0]
    assert 'تعذّر توثيق التعارض' in text and 'إغلاق شمعة 1h' in text


@pytest.mark.asyncio
async def test_older_successful_projection_cannot_bypass_g5_condition_guard(db_session):
    text = '#LINKUSDT LONG Entry 8.1\nStop 7.2 (1H)\nTP1 8.9\nFutures'
    model = deepcopy(REPLY)
    model['data'].update(targets=[{'price':'8.9'}], entry_kind='LIMIT', market='FUTURES')  # AI carries the market; no template fills it
    _, record = await read(text, model)
    # An older draft projection that was SUCCESS under a complete reading
    # (stop_close carried); the deficient record attached afterwards must
    # not ride on it past the G5 condition guard.
    complete = deepcopy(model)
    complete['data']['stop_close'] = '1h'
    _, complete_record = await read(text, complete)
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text=text)
    receipt.metadata_json = {**receipt.metadata_json, 'ai_routing': complete_record}
    db_session.flush()
    old_projection = HistoricalSemanticMaterializationService().materialize_revision(
        db_session, revision_id=revision.id)
    assert old_projection['status'] == 'SUCCESS', old_projection
    receipt.metadata_json = {**receipt.metadata_json, 'ai_routing':record}
    db_session.flush()
    provider = FakeProvider()
    outcome = HistoricalForwardingService().auto_progress_canonical_batch(db_session, batch_id=batch.id,
        replay_end=SOURCE_TIME+timedelta(minutes=10), limit=1, provider=provider)
    assert outcome['items'][0]['reason'] == 'MATERIALIZATION_BLOCKED:SEMANTIC_REVIEW_REQUIRED'
    assert provider.calls == 0 and db_session.execute(select(HistoricalSignal)).scalars().all() == []


@pytest.mark.asyncio
async def test_owner_field_correction_rerenders_existing_card_without_simulating():
    from types import SimpleNamespace as NS
    from capitalguard.interfaces.telegram import text_signal_handler as tsh
    actor, chat = NS(id=44), NS(type='private')
    preview = tsh.forward_preview_from_reading('', {}, 10, None, None)
    preview.update(review_only=True, review_actor=44, review_chat=91, card_message_id=12)
    tsh.record_displayed_version(preview, 12)  # as show_forward_draft does at send
    ctx = NS(user_data={tsh.PREVIEW_KEY: preview}, bot=NS(edit_message_text=AsyncMock(), delete_message=AsyncMock()))
    source = NS(chat_id=91, chat=chat, message_id=12, reply_html=AsyncMock(return_value=NS(message_id=13)))
    edit_press = NS(data=f'txtrec:ed:stop_close:{preview["pid"]}', answer=AsyncMock(), message=source, from_user=actor)
    await tsh.text_signal_callback(NS(callback_query=edit_press), ctx)
    for text in ('1h then touch', '1h'):
        update = NS(message=NS(chat_id=91, chat=chat, reply_to_message=NS(message_id=13), text=text,
                               reply_text=AsyncMock(), from_user=actor))
        await tsh.text_signal_correction(update, ctx)
        if text != '1h':
            assert preview.get('stop_close') is None and not ctx.bot.edit_message_text.called
    assert preview['stop_close'] == '1h' and ctx.bot.edit_message_text.await_count == 1
    rendered = ctx.bot.edit_message_text.await_args.kwargs
    assert 'إغلاق شمعة 1h' in rendered['text']
    assert all(':rr:' not in b.callback_data for row in rendered['reply_markup'].inline_keyboard for b in row)


@pytest.mark.parametrize('source_rows,carried,covered', [
    ('TP1 8.9 (30%)\nTP2 9.4 (70%)', [('8.9',30),('9.4',70)], True),
    ('TP1 8.9\nTP2 9.4\n50% each', [('8.9',50),('9.4',50)], True),
    ('TP1 8.9\nTP2 9.4\n50% لكل هدف', [('8.9',50),('9.4',50)], True),
    ('Targets - 8.9 - 9.4 (50% each)', [('8.9',50),('9.4',50)], True),
    ('Targets - 9.4 - 8.9 (50% each)', [('8.9',50),('9.4',50)], False),
    ('TP1 8.9 (30%)\nTP2 9.4 (70%)', [('8.9',70),('9.4',30)], False),
    ('TP1 8.9 (30%)\nTP2 9.4', [('8.9',30),('9.4',70)], False),
    ('TP1 8.9 (30%)\nTP2 9.4 (70%)', [('8.9',100)], False),
    ('TP1 8.9 (30%)\nTP1 9.4 (70%)', [('8.9',30),('9.4',70)], False),
    ('TP1 8.9 (30%)\nTP2 8.9 (70%)', [('8.9',30),('8.9',70)], False),
    ('TP2 9.4 (70%)\nTP1 8.9 (30%)', [('8.9',30),('9.4',70)], False),
    ('TP1 8.9 (30%)\nTP2 9.4 (70%)', [('9.4',70),('8.9',30)], False),
    ('TP1 8.9\nTP2 9.4\n25% each', [('8.9',50),('9.4',50)], False),
    ('TP1 8.9\nTP2 9.4\n50% each', [('8.9',50),('9.6',50)], False),
    ('TP1 8.9\nTP2 9.4\n50% each\n50% each', [('8.9',50),('9.4',50)], False),
    ('TP1 8.9 (50%)\nTP2 9.4\n50% each', [('8.9',50),('9.4',50)], False),
    ('TP1 8.9\nTP3 9.4\n50% each', [('8.9',50),('9.4',50)], False),
    ('TP1 8.9\nTP2 9.4\n50% each', [('8.9',None),('9.4',None)], False),  # absent from reading: flagged, never filled
])
def test_explicit_weights_require_exact_per_price_and_index_binding(source_rows, carried, covered):
    from capitalguard.application.services.historical_structured_review import source_review
    targets = [{'price': price, 'close_percent': pct, 'pct_observed': pct is not None} for price, pct in carried]
    review = source_review({'final_reading': {'targets': targets}}, source_rows)
    assert (('SHARES_NOT_CARRIED', 'targets') not in review['issues']) == covered


@pytest.mark.asyncio
async def test_model_supplied_equal_values_with_wrong_target_index_path_runs_money_blocked(db_session):
    text = ('#LINKUSDT LONG\nEntry 8.1\nStop 7.2\nTP1 8.9\nTP3 9.4\n50% each\nFutures')
    model = deepcopy(REPLY)
    model['data'].update(entry_kind='LIMIT', market='FUTURES', targets=[{'price':p,'close_percent':50} for p in ('8.9','9.4')])
    _, record = await read(text, model)
    assert record['allocation_provenance'] == ['SOURCE_MARKER']*2
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text=text)
    receipt.metadata_json = {**receipt.metadata_json,'ai_routing':record}
    db_session.flush()
    projection = HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id)
    assert projection['status'] == 'SUCCESS'  # conflicting shares block money only, not the path
    provider = FakeProvider()
    result = HistoricalForwardingService().auto_progress_canonical_batch(db_session,batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10),limit=1,provider=provider)
    assert provider.calls > 0 and db_session.execute(select(HistoricalSignal)).scalars().all()


@pytest.mark.asyncio
@pytest.mark.parametrize('variant, extra', [
    ('exact', set()),
    ('reversed', {('SHARES_NOT_CARRIED', 'targets')}),
    ('unbound', {('SHARES_NOT_CARRIED', 'targets')}),
    ('wrong_close', {('STOP_CLOSE_UNRESOLVED', 'stop_close')}),
    ('duplicate_clause', {('SHARES_NOT_CARRIED', 'targets')}),
])
async def test_spaced_slash_clauses_bind_evidence_without_changing_replay(variant, extra):
    from capitalguard.application.services.historical_structured_review import source_review
    from capitalguard.interfaces.telegram import text_signal_handler as tsh
    t = ('#LINK/USDT LONG / Lev - 7x / Entry 1 - 8.1 CMP (40%) / Entry 2 - 7.7 (60%) / '
         'Targets - 8.9 - 9.4 (50% Each) / Stoploss - H1 close below 7.2 / @test_evidence')
    data = deepcopy(REPLY)
    model = data['data']
    model.update(entry_high='7.7', stop_close='1h', targets=[
        {'price':'8.9','close_percent':50}, {'price':'9.4','close_percent':50}])
    if variant == 'reversed':
        t = t.replace('8.9 - 9.4', '9.4 - 8.9')
    if variant == 'unbound':
        t = t.replace('(50% Each) / Stoploss', '(50% Each) as an example / Stoploss')
    if variant == 'wrong_close':
        model.pop('stop_close')
    if variant == 'duplicate_clause':
        t = t.replace(' / Stoploss', ' / Targets - 8.9 - 9.4 (50% Each) / Stoploss')
    decision, record = await read(t, data)
    evidence = source_review(record, t)
    # The AI reading carries both levels (entry + entry_high) and shares but
    # no weights: raw 40/60 weights only flag unresolved return (money-only).
    # Share-binding defects are likewise money-only; the path adapts provisionally.
    assert set(adapter.blockers(record, t)) == {e for e in extra if e[0] != 'SHARES_NOT_CARRIED'}
    if extra and variant == 'wrong_close':
        assert adapter.adapt(record, t) is None
    elif extra:
        adapted = adapter.adapt(record, t)
        assert adapted is not None and adapted['provisional'] is True
    else:
        adapted = adapter.adapt(record, t)
        assert adapted is not None
        assert adapted['reading']['entry_levels'] == [
            {'price': '8.1', 'weight_pct': None}, {'price': '7.7', 'weight_pct': None}]
    assert evidence['entry_legs'] == [] and evidence['entry_levels'] == []
    assert evidence['source_leverage'] == '7'
    assert evidence['stop_close_predicate'] == {'level':'7.2','operator':'below'}
    assert evidence['stop_close_frames'] == ['1h']
    if variant == 'exact':
        preview = tsh.forward_preview_from_reading('', decision.data, 7, None, None)
        preview.update(review_only=True, review_structure=evidence, stop_close=decision.data['stop_close'])
        card = tsh.render_preview_card(preview)
        assert preview['leverage'] is None and preview['channel_info'] is None and preview['message_date'] is None
        for marker in ('إغلاق شمعة 1H دون 7.2', '7x', 'الحصة المكتوبة لكل هدف: 50%', 'قناة المصدر'):
            assert marker in card
        assert '@test_evidence' not in card
        buttons = [b.callback_data for row in tsh.preview_keyboard(preview).inline_keyboard for b in row]
        assert all(':rr:' not in b and ':fw:' not in b for b in buttons)


def test_spaced_slash_does_not_admit_a_single_entry_or_break_stop_frame():
    from capitalguard.application.services.historical_structured_review import source_review
    reading = {'side': 'LONG', 'entry_kind': 'LIMIT', 'stop_loss': '7.2', 'stop_close':'1h', 'targets': [
        {'price':'8.9','close_percent':50,'pct_observed':True}, {'price':'9.4','close_percent':50,'pct_observed':True}]}
    record = {'final_reading': reading}
    evidence = source_review(record, '#LINK LONG / Entry 1 - 8.1 / Targets - 8.9 - 9.4 (50% each) / SL 7.2 / 1H')
    assert evidence['entry_legs'] == []
    assert evidence['stop_close_frames'] == ['1h']
    assert ('SHARES_NOT_CARRIED', 'targets') not in evidence['issues']  # AI shares match slash evidence


@pytest.mark.parametrize('text,reading_patch,expected_issue,levels_resolved', [
    # weights sum to 90: partial declared allocation, resolved as written (Stage-1)
    (TEXT.replace('Entry 2 - 7.7 (50%)', 'Entry 2 - 7.7 (40%)'),
     {'entry_levels': [{'price': '8.1', 'weight_pct': '50'}, {'price': '7.7', 'weight_pct': '40'}]}, None, True),
    # a leg weight is missing: path runs, return unresolved (money-only)
    (TEXT.replace('Entry 2 - 7.7 (50%)', 'Entry 2 - 7.7'),
     {'entry_levels': [{'price': '8.1', 'weight_pct': '50'}, {'price': '7.7'}]}, 'ENTRY_WEIGHTS_UNRESOLVED', False),
    # leg 2 beyond the stop (LONG stop 7.2): inconsistent plan, path blocked
    (TEXT.replace('Entry 2 - 7.7 (50%)', 'Entry 2 - 7.0 (50%)'),
     {'entry_levels': [{'price': '8.1', 'weight_pct': '50'}, {'price': '7.0', 'weight_pct': '50'}]}, 'MULTI_ENTRY', False),
    # leg 2 on the wrong side of leg 1 for LONG
    (TEXT.replace('Entry 2 - 7.7 (50%)', 'Entry 2 - 8.5 (50%)'),
     {'entry_levels': [{'price': '8.1', 'weight_pct': '50'}, {'price': '8.5', 'weight_pct': '50'}]}, 'MULTI_ENTRY', False),
    # three legs with a zero weight: conflicting weights, money blocked
    (TEXT.replace('TP1 8.9', 'Entry 3 - 7.4 (0%)\nTP1 8.9'),
     {'entry_levels': [{'price': '8.1', 'weight_pct': '50'}, {'price': '7.7', 'weight_pct': '50'},
                       {'price': '7.4', 'weight_pct': '0'}]}, 'ENTRY_WEIGHTS_INVALID', False),
    # scalar reading entry is not leg 1
    (TEXT, {'entry': '7.7', 'entry_levels': [{'price': '8.1', 'weight_pct': '50'},
                                             {'price': '7.7', 'weight_pct': '50'}]}, 'MULTI_ENTRY', False),
    # a target inside the entry/stop band: inconsistent with LONG legs
    (TEXT, {'targets': [{'price': '8.0'}],
            'entry_levels': [{'price': '8.1', 'weight_pct': '50'},
                             {'price': '7.7', 'weight_pct': '50'}]}, 'MULTI_ENTRY', False),
])
def test_unresolved_or_inconsistent_multi_entry_semantics(text, reading_patch, expected_issue, levels_resolved):
    from capitalguard.application.services.historical_structured_review import source_review
    reading = {'asset': 'LINKUSDT', 'side': 'LONG', 'entry': '8.1', 'entry_kind': 'LADDER',
               'stop_loss': '7.2', 'stop_close': '1h',
               'targets': [{'price': p, 'close_percent': 25, 'pct_observed': True}
                           for p in ('8.9', '9.4', '9.8', '10.2')]}
    reading.update(reading_patch)
    review = source_review({'final_reading': reading}, text)
    assert bool(review['entry_levels']) is levels_resolved
    if expected_issue is None:
        assert review['path_issues'] == [] and review['money_issues'] == []
    else:
        assert (expected_issue, 'entry') in review['issues']
