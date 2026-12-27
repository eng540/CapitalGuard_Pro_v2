from tests.reviewed_creation_fixture import persist_reviewed_fixture
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from capitalguard.config import settings
from capitalguard.domain import preview_binding
from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent, WebCommandAudit
from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
from capitalguard.interfaces.api.routers import webapp
from tests.test_p1_unified_activation_20261206 import _service, _analyst, registry  # noqa


@pytest.mark.asyncio
@pytest.mark.parametrize('market,side,sl,targets', [('Spot','LONG',95,'110@40 115@60'),('Futures','SHORT',115,'95@40 90@60')])
@pytest.mark.parametrize('pct,current,accepted', [(None,'104.05', True),('0.25','104.22',True),
                                                  (None,'104.20',False),('0.25','103.70',False)])
async def test_signed_slippage_input_derives_band_and_persists_confirm_venue_price(registry, monkeypatch, market, side, sl, targets, pct, current, accepted):
    db = registry(); actor, channel = _analyst(db)
    service, announced = _service(monkeypatch)
    service.schedule_activation_after_commit = Mock()
    monkeypatch.setattr(settings,'API_KEY','unified-slippage-fixture-only')
    monkeypatch.setattr(webapp,'resolve_webapp_actor',lambda *_: actor.telegram_user_id)
    monkeypatch.setattr(webapp,'session_scope',lambda: nullcontext(db))
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(services={'creation_service':service})))
    now = datetime.now(timezone.utc)
    service.alert_service.observed_card_quote.return_value = CardObservedQuote('BTCUSDT',market,'BINANCE_WS',Decimal('104'),now)
    body = dict(asset='BTCUSDT', market=market, side=side, order_type='MARKET', entry=0, stop_loss=sl,
                targets_raw=targets, channel_ids=[channel.telegram_channel_id])
    if pct is not None: body['market_slippage_pct'] = pct
    view = await webapp.preview_recommendation_webapp(webapp.WebAppSignal(**body),req)
    assert view['ok'] is True, view
    assert view['preview']['market_slippage_pct'] == (pct or '0.10')
    lo,hi = ('103.7400','104.2600') if pct else ('103.896','104.104')
    assert tuple(Decimal(view['preview']['market_entry_band'][k]) for k in ('min','max')) == (Decimal(lo),Decimal(hi))
    assert view['preview']['initial_lifecycle_status'] == 'ACTIVE'
    assert view['preview']['market_review_observed_at'] == now.isoformat()
    assert Decimal(view['preview']['worst_case_reward_risk_ratio']) > 0
    assert db.query(Recommendation).count()==0
    current_at = datetime.now(timezone.utc)-timedelta(milliseconds=1)
    service.alert_service.observed_card_quote.return_value = CardObservedQuote('BTCUSDT',market,'BINANCE_WS',Decimal(current),current_at)
    result = await webapp.confirm_recommendation_webapp(webapp.AnalystRecommendationConfirm(**body,
        reviewed_market_entry='104',preview_token=view['preview_token']),req)
    assert result['ok'] is accepted,result
    if accepted:
        rec = db.query(Recommendation).one(); event=db.query(RecommendationEvent).one().event_data
        assert rec.entry==Decimal(current) and rec.status.value=='ACTIVE'
        assert event['venue_observed_at']==current_at.isoformat() and event['reviewed_venue_observed_at']==now.isoformat()
        assert event['execution_evidence'] is False and Decimal(result['market_confirmation']['venue_price'])==Decimal(current)
    else:
        assert result['error']['code']=='MARKET_REVIEW_CHANGED'
        assert current in result['error']['message'] and '104' in result['error']['message'] and (pct or '0.10') in result['error']['message']
        assert db.query(Recommendation).count()==db.query(WebCommandAudit).count()==0
        service.schedule_activation_after_commit.assert_not_called()
    announced.assert_not_awaited()


@pytest.mark.asyncio
async def test_spot_confirmation_reuses_only_genuine_cached_trade_timestamp():
    from capitalguard.application.services.web_venue_quote import resolve_web_venue_quote
    from capitalguard.infrastructure.pricing.binance import BinancePricing
    now=datetime.now(timezone.utc)
    stale=CardObservedQuote('BTCUSDT','Spot','BINANCE_SPOT_AGGTRADE',Decimal('123.4'),now-timedelta(seconds=11))
    new=CardObservedQuote('BTCUSDT','Spot','BINANCE_SPOT_AGGTRADE',Decimal('123.4'),now-timedelta(seconds=1))
    read=AsyncMock(side_effect=[new,stale])
    result=await resolve_web_venue_quote(SimpleNamespace(get_timed_spot_quote=read),None,'BTCUSDT','Spot',cached_only=True,clock=lambda:now)
    assert result==(new,9000)
    read.assert_awaited_once_with('BTCUSDT',cached_only=True)
    bad=await resolve_web_venue_quote(SimpleNamespace(get_timed_spot_quote=read),None,'BTCUSDT','Spot',cached_only=True,clock=lambda:now)
    assert bad==(None,0)
    assert hasattr(BinancePricing,'get_timed_spot_price')


@pytest.mark.parametrize('raw', ['0', '0.009999', '1.000001', '10', '99.9', '-0.1', '1e-2'])
def test_slippage_policy_rejects_outside_bounded_authoring_range(raw):
    with pytest.raises(preview_binding.PreviewBindingError):
        preview_binding.market_slippage_pct(raw)


@pytest.mark.parametrize('entry,accepted', [('99', True), ('101', True), ('98.999999', False), ('101.000001', False)])
def test_inclusive_exact_confirm_slippage_boundaries(entry, accepted):
    _, lo, hi, _ = preview_binding.market_review_terms('1.00', Decimal('100'), 'LONG', Decimal('95'), [Decimal('108')])
    assert preview_binding.price_in_market_review_band(Decimal(entry), lo, hi) is accepted


@pytest.mark.asyncio
@pytest.mark.parametrize('who,active,role,preview_expected', [
    ('owner', True, 'ANALYST', True), ('assigned', True, 'ANALYST', True),
    ('trader', True, 'TRADER', False), ('visitor', False, 'TRADER', False),
])
async def test_explicit_text_requires_active_analyst_and_only_stages_editable_preview(monkeypatch, who, active, role, preview_expected):
    from capitalguard.infrastructure.db.models import UserType
    from capitalguard.interfaces.telegram import auth, conversation_handlers as ch, text_signal_handler as tsh
    db_user = SimpleNamespace(id=7, is_active=active, user_type=UserType[role])
    monkeypatch.setattr(auth, 'get_db_user', lambda *_: db_user)
    monkeypatch.setattr(settings, 'TELEGRAM_ADMIN_CHAT_ID', '100')
    monkeypatch.setattr(ch, 'handle_timeout', AsyncMock(return_value=False))
    draft = {'source':'typed', 'asset':'BTCUSDT', 'order_type':'LIMIT'}
    build = AsyncMock(return_value=draft)
    monkeypatch.setattr(tsh, 'build_preview_from_text', build)
    stage = AsyncMock()
    monkeypatch.setattr(tsh,'send_creation_preview', stage)
    writer = AsyncMock()
    monkeypatch.setattr(ch, 'show_review_card', writer)
    actor = SimpleNamespace(id=100 if who == 'owner' else 105)
    message = SimpleNamespace(text='BTCUSDT LONG Entry 105', message_id=319, date=datetime.now(timezone.utc), reply_text=AsyncMock(), reply_html=AsyncMock())
    update=SimpleNamespace(effective_user=actor, effective_chat=SimpleNamespace(type='private',id=actor.id), message=message)
    ctx=SimpleNamespace(user_data={})
    # Exercise the actual account and role decorators; transaction is outside this fixture.
    await ch.received_signal_text.__wrapped__(update, ctx, db_session=object())
    if preview_expected:
        stage.assert_awaited_once_with(message,ctx,draft)
        assert build.await_args.args[0] == message.text
    else:
        stage.assert_not_awaited(); build.assert_not_awaited(); message.reply_html.assert_awaited_once()
    writer.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('who,active,role,audit,creates', [('owner',True,'ANALYST',False,True),
    ('assigned',True,'ANALYST',False,True), ('trader',True,'TRADER',False,False),
    ('visitor',False,'ANALYST',False,False), ('analyst_audit',True,'ANALYST',True,False)])
async def test_direct_paste_uses_shared_authoring_or_explicit_audit(monkeypatch, who, active, role, audit, creates):
    import time
    from capitalguard.infrastructure.db.models import UserType
    from capitalguard.interfaces.telegram import unrecognized_text as ut, text_signal_handler as tsh, historical_forwarding_handler as hf
    monkeypatch.setattr(tsh,'_resolve_db_user',lambda _: SimpleNamespace(id=7,is_active=active,user_type=UserType[role]))
    monkeypatch.setattr(ut,'typed_read_allowed',lambda _:True)
    draft={'asset':'BTCUSDT', 'order_type':'LIMIT'}
    stage=AsyncMock(); reader=AsyncMock(return_value=draft); history=AsyncMock()
    monkeypatch.setattr(tsh,'build_preview_from_text',reader)
    monkeypatch.setattr(tsh,'send_creation_preview',stage)
    monkeypatch.setattr(hf,'direct_historical_forward_handler',history)
    actor=100 if who=='owner' else 105
    message=SimpleNamespace(text='BTCUSDT LONG 100 95 110',message_id=1,date=datetime.now(timezone.utc))
    update=SimpleNamespace(effective_user=SimpleNamespace(id=actor),message=message,update_id=11)
    ctx=SimpleNamespace(chat_data={ut.SNAPSHOT_KEY:(11,False)},user_data={})
    if audit: ctx.chat_data[ut.AUDIT_TEXT_UNTIL]=time.monotonic()+10
    await ut.reply_if_unhandled(update,ctx)
    if creates: stage.assert_awaited_once_with(message,ctx,draft); history.assert_not_awaited()
    else: stage.assert_not_awaited(); reader.assert_not_awaited(); history.assert_awaited_once_with(update,ctx)


@pytest.mark.asyncio
async def test_number_only_entry_text_keeps_limit_through_staged_draft_and_core_preview(registry, monkeypatch):
    from capitalguard.interfaces.telegram import text_signal_handler as tsh
    db=registry(); actor,channel=_analyst(db); service,announced=_service(monkeypatch)
    service.price_service.get_cached_price=AsyncMock(return_value=Decimal('105'))
    monkeypatch.setattr(tsh,'read_signal_text',AsyncMock(return_value=SimpleNamespace(stage=True,data={
        'asset':'BTCUSDT','side':'LONG','entry':'104','stop_loss':'99','targets':[{'price':'110','close_percent':100}],
        # Owner correction 2026-12-27: the AI reading is the record for
        # market/order_type; a correct reading of this text is Futures with
        # the order type unstated, so the numeric entry is LIMIT by clue.
        'market':'FUTURES',
    })))
    view=await tsh.build_preview_from_text('BTCUSDT LONG\nMarket: Futures\nEntry: 104\nStop: 99\nTP1: 110@100', actor.id, 11, datetime.now(timezone.utc))
    assert view['order_type']=='LIMIT' and 'LIMIT' in tsh.render_preview_card(view) and 'اقتُرح' not in tsh.render_preview_card(view)
    draft=tsh.seed_draft_from_preview(view)
    card=await service.preview_recommendation_async(str(actor.telegram_user_id),db,explicit_channel_selection=True,
        asset=draft['asset'],market=draft['market'],side=draft['side'],order_type=draft['order_type'],entry=Decimal(draft['entry']),
        stop_loss=Decimal(draft['stop_loss']),targets=[{'price':Decimal('110'),'close_percent':Decimal('100')}],
        target_channel_ids={channel.telegram_channel_id})
    assert card['order_type']=='LIMIT' and Decimal(str(card['entry']))==Decimal('104')
    assert db.query(Recommendation).count()==0
    service.schedule_activation_after_commit = Mock()
    saved=await persist_reviewed_fixture(service, str(actor.telegram_user_id),db,
        asset=draft['asset'],market=draft['market'],side=draft['side'],order_type=draft['order_type'],entry=Decimal(draft['entry']),
        stop_loss=Decimal(draft['stop_loss']),targets=draft['targets'],
        target_channel_ids={channel.telegram_channel_id})
    assert saved and db.query(Recommendation).one().status.value=='PENDING'
    assert db.query(Recommendation).one().entry==Decimal('104')
    assert db.query(RecommendationEvent).one().event_type=='CREATED_PENDING'
    announced.assert_not_awaited()


def test_actor_bound_market_text_editor_preserves_levels_and_exposes_signed_review(monkeypatch):
    from capitalguard.interfaces.telegram import text_signal_handler as tsh
    from capitalguard.interfaces.api.routers import preview_values
    monkeypatch.setattr(settings,'TELEGRAM_WEB_APP_URL','https://composer.invalid')
    draft=tsh.new_preview_state('synthetic market recommendation',{
        'asset':'BTCUSDT','market':'Futures','side':'LONG','entry':'104','stop_loss':'95',
        'targets':[{'price':'110','close_percent':100}]},1,datetime.now(timezone.utc))
    draft.update(form_actor=1101,order_type='MARKET')
    buttons=[button for row in tsh.preview_keyboard(draft).inline_keyboard for button in row]
    assert any((b.callback_data or '').startswith('txtrec:ok:') for b in buttons)
    assert any(b.web_app and '/preview/values?' in b.web_app.url for b in buttons)
    assert preview_values.form_snapshot(draft)['market_slippage_pct']=='0.10'
    edited=tsh.apply_preview_value_fields(draft,preview_values._form_changes({'market_slippage_pct':'0.30'}))
    seeded=tsh.seed_draft_from_preview(edited)
    assert seeded['market_slippage_pct']=='0.3'
    assert seeded['stop_loss']==95 and seeded['targets'][0]['price']==110 and seeded['targets'][0]['close_percent']==100
    with pytest.raises(preview_binding.PreviewBindingError):
        tsh.apply_preview_value_fields(draft,{'market_slippage_pct':'1.01'})
    limit=tsh.apply_preview_value_fields(edited,{'order_type':'LIMIT'})
    assert 'market_slippage_pct' not in tsh.seed_draft_from_preview(limit)
