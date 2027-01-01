from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import pytest
from capitalguard.interfaces.telegram import text_signal_handler as tsh

def draft(**kw):
    p=tsh.forward_preview_from_reading('BTCUSDT بيع العقود الآجلة', {
        'asset':'BTCUSDT','side':'SHORT','entry':'46568','stop_loss':'46789.4835',
        'targets':[{'price':'46464.7842','close_percent':30},{'price':'46418.2263','close_percent':50},
                   {'price':'46371.6684','close_percent':20}]},
        451,datetime(2026,12,20,8,28,1,tzinfo=timezone.utc),{'id':-1009999999999,'title':'Synthetic Test Channel'})
    p.update(review_only=True,review_actor=44,review_chat=91,card_message_id=12)
    p.update(kw)
    tsh.record_displayed_version(p,12)  # as show_forward_draft does at send
    return p

def ctx(p): return NS(user_data={tsh.PREVIEW_KEY:p},bot=NS())
def press(p,action):
    q=NS(data=f'txtrec:{action}:{p["pid"]}',answer=AsyncMock(),edit_message_text=AsyncMock(),
         message=NS(chat_id=91,chat=NS(type='private'),message_id=12),from_user=NS(id=44))
    return NS(callback_query=q,effective_chat=NS(id=91),effective_user=NS(id=44)),q

def test_confirm_button_always_with_cancel():
    labels=[b.text for row in tsh.preview_keyboard(draft()).inline_keyboard for b in row]
    assert '✅ تأكيد القيم ومتابعة المحاكاة' in labels and '❌ إلغاء' in labels
    assert 'غير متاحتين' not in tsh.render_preview_card(draft())

@pytest.mark.asyncio
async def test_choose_futures_then_confirm_hands_off_with_shares(monkeypatch):
    p=draft(market=None,review_conflicts=['market'],
            review_structure={'issues':[['MARKET_NOT_CARRIED','market']]})
    c=ctx(p); update,q=press(p,'mk'); q.data=f'txtrec:mk:Futures:{p["pid"]}'
    await tsh.text_signal_callback(update,c)
    assert p['market']=='Futures' and p['review_conflicts']==[]
    handed=AsyncMock(); monkeypatch.setattr(tsh,'_handoff_to_historical',handed)
    update,q=press(p,'cf')
    await tsh.text_signal_callback(update,c,db_session=object(),db_user=object())
    handed.assert_awaited_once()
    text=tsh.render_forward_text(p)
    assert 'Market: Futures' in text and 'TP1: 46464.7842 (30%)' in text and 'TP3: 46371.6684 (20%)' in text

@pytest.mark.asyncio
@pytest.mark.parametrize('kw,needle',[
    ({'market':None},'السوق غير محدد'),
    # Stage 6: partial shares (30% stated) no longer block; see stage67 tests.
    ({'market':'Spot'},'يدعم شراء'),
    ({'market':'Futures','channel_info':None},'سياق المصدر')])
async def test_confirm_blocker_one_reason_draft_kept(kw,needle):
    p=draft(**kw); c=ctx(p); update,q=press(p,'cf')
    await tsh.text_signal_callback(update,c,db_session=object(),db_user=object())
    assert needle in q.answer.await_args.args[0]
    assert tsh.get_preview(c) is p
