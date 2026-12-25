"""Existing private draft, signed Telegram auth, one card edit; no publication or record creation."""
import asyncio
import hashlib
import hmac
import json
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import httpx
import pytest
from fastapi import FastAPI

from capitalguard.infrastructure.db.models import UserType
from capitalguard.interfaces.api.routers import preview_values as api
from capitalguard.interfaces.telegram import text_signal_handler as tsh

TOKEN = "123456:test-only"
PID = 'abcd1234ff22'
ACTOR = 213


def signature(user=ACTOR, when=None, token=TOKEN):
    args = {'auth_date': str(int(time.time()) if when is None else when), 'user': json.dumps({'id': user})}
    hmac_key = hmac.new(b'WebAppData', token.encode(), hashlib.sha256).digest()
    args['hash'] = hmac.new(hmac_key, '\n'.join(f'{key}={val}' for key, val in sorted(args.items())).encode(), hashlib.sha256).hexdigest()
    return urlencode(args)


@pytest.fixture
def bot_preview(monkeypatch):
    monkeypatch.setattr(api.settings, 'TELEGRAM_BOT_TOKEN', TOKEN)
    monkeypatch.setattr(api.settings, 'TELEGRAM_WEBHOOK_URL', 'https://synthetic.example/telegram')
    preview = tsh.new_preview_state('', dict(asset='BTCUSDT', side='LONG', market='Spot', entry=100, stop_loss=80,
        targets=[{'price': '120', 'close_percent': 100}]), 12, datetime.now(timezone.utc))
    preview.update(pid=PID, card_message_id=901, order_type='LIMIT', form_actor=ACTOR)
    user_data = {tsh.PREVIEW_KEY: preview}
    bot = AsyncMock()
    ptb = NS(user_data={ACTOR: user_data}, bot=bot)
    app = FastAPI()
    app.include_router(api.router)
    app.state.ready = True
    app.state.ptb_app = ptb
    reads = []

    def existing_user(_session):
        def by_telegram(actor):
            reads.append(actor)
            return NS(is_active=True, user_type=UserType.ANALYST)
        return NS(find_by_telegram_id=by_telegram)

    monkeypatch.setattr(api, 'UserRepository', existing_user)
    monkeypatch.setattr(api, 'session_scope', lambda: nullcontext(object()))
    return app, user_data, bot, preview, reads


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test')


@pytest.mark.asyncio
async def test_signed_owner_gets_prefill_and_only_one_same_card_save(bot_preview):
    app, state, bot, preview, reads = bot_preview
    url = '/api/webapp/preview-values'
    auth = {'initData': signature(), 'draft': PID}
    async with client(app) as cx:
        loaded = await cx.post(url, json=auth)
        assert loaded.status_code == 200 and loaded.headers['Cache-Control'] == 'no-store'
        assert loaded.json()['entry'] == {'mode': 'single', 'price': '100'}
        assert loaded.json()['targets'] == [{'price': '120', 'share': '100'}]
        assert not {'actor', 'chatId', 'message_id', 'raw_text'} & set(loaded.json())
        bot.edit_message_text.assert_not_awaited()
        submitted = await cx.put(url, json=auth | {'fields': {'stop': '85', 'notes': 'تجربة مؤقتة'}})
        assert submitted.status_code == 200 and submitted.json() == {'ok': True}
        assert (await cx.put(url, json=auth | {'fields': {'stop': '84'}})).status_code == 404
    assert state[tsh.PREVIEW_KEY] is preview and preview['pid'] != PID and preview['card_message_id'] == 901
    assert preview['stop_loss'] == 85 and preview['notes'] == 'تجربة مؤقتة'
    bot.edit_message_text.assert_awaited_once()
    call = bot.edit_message_text.await_args.kwargs
    assert call['chat_id'] == ACTOR and call['message_id'] == 901 and '85' in call['text']
    assert call['reply_markup'].inline_keyboard[0][0].web_app.url.endswith(preview['pid'])
    bot.send_message.assert_not_awaited()
    assert reads == [ACTOR, ACTOR]


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['unsigned', 'wrong_signer', 'wrong_actor', 'expired_auth', 'expired_preview', 'no_local_owner', 'forward', 'wrong_role', 'chart_receipt'])
async def test_unentitled_or_stale_cannot_read_or_write(bot_preview, case, monkeypatch):
    app, _, bot, preview, reads = bot_preview
    auth = {'initData': signature(), 'draft': PID}
    if case == 'unsigned': auth['initData'] = ''
    if case == 'wrong_signer': auth['initData'] = signature(token='different')
    if case == 'wrong_actor': auth['initData'] = signature(ACTOR+1)
    if case == 'expired_auth': auth['initData'] = signature(when=int(time.time())-86_401)
    if case == 'expired_preview': preview['issued_at'] = (datetime.now(timezone.utc)-timedelta(minutes=31)).isoformat()
    if case == 'no_local_owner': app.state.ptb_app.user_data = {}
    if case == 'forward': preview['source'] = 'forward'
    if case == 'chart_receipt': preview['review_only'] = True
    if case == 'wrong_role': monkeypatch.setattr(api,'UserRepository',lambda _: NS(find_by_telegram_id=lambda _: NS(is_active=False, user_type=UserType.ANALYST)))
    async with client(app) as cx:
        assert (await cx.post('/api/webapp/preview-values', json=auth)).status_code in (403, 404)
        assert (await cx.put('/api/webapp/preview-values', json=auth | {'fields': {'stop': '85'}})).status_code in (403, 404)
    assert not reads
    bot.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_shares_order_and_forged_transport_never_save(bot_preview):
    app, _, bot, preview, _ = bot_preview
    url = '/api/webapp/preview-values'; auth = {'initData': signature(), 'draft': PID}
    async with client(app) as cx:
        for fields in [
            {'entry': {'mode':'weighted','rows':[{'price':'95','share':'60'},{'price':'100','share':'40'}]}},
            {'targets': [{'price':'120','share':'60'},{'price':'130','share':'50'}]}, {'stop':'105'}, {'market':'Spot','side':'SHORT'},
            {'order_type':'FAKE'}, {'entry': {'mode':'weighted','rows':[{'price':'100','share':'0'},{'price':'95','share':'100'}]}},
            {'entry': {'mode':'range','price':'100','other':'100'}}, {'chat_id':123},
        ]:
            assert (await cx.put(url,json=auth|{'fields':fields})).status_code == 422
        assert (await cx.put(url,json=auth|{'fields':{'stop':'85'},'chat_id':123})).status_code == 422
        assert (await cx.put(url,json=auth|{'fields':{'stop':'85'},'fallback':'stop=86'})).status_code == 422
    bot.edit_message_text.assert_not_awaited()
    assert preview['stop_loss'] == 80


@pytest.mark.asyncio
async def test_parallel_save_and_telegram_callback_share_guard_and_edit_failure_never_replaces_card(bot_preview):
    app, _, bot, preview, _ = bot_preview
    url = '/api/webapp/preview-values'; body = {'initData': signature(), 'draft': PID, 'fields':{'stop':'83'}}
    started, resume = asyncio.Event(), asyncio.Event()

    async def fail(**_):
        started.set(); await resume.wait(); raise RuntimeError('synthetic Telegram failure')

    bot.edit_message_text.side_effect = fail
    async with client(app) as cx:
        first = asyncio.create_task(cx.put(url,json=body))
        await asyncio.wait_for(started.wait(), 2)
        assert tsh.preview_edit_in_progress(PID)
        assert (await cx.put(url,json=body)).status_code == 409
        resume.set()
        assert (await first).status_code == 502
    assert not tsh.preview_edit_in_progress(PID)
    assert preview['pid'] == PID and preview['stop_loss'] == 80
    bot.send_message.assert_not_called()
    bot.edit_message_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_text_fallback_goes_through_same_draft_owner(bot_preview):
    app, _, bot, preview, _ = bot_preview
    async with client(app) as cx:
        reply = await cx.put('/api/webapp/preview-values',json={'initData':signature(),'draft':PID,'fallback':'stop=85'})
    assert reply.status_code == 200 and preview['stop_loss'] == 85
    bot.edit_message_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_private_launch_is_registered_by_real_card_response_and_not_shared_to_another_process(bot_preview):
    _, _, bot, preview, _ = bot_preview
    from capitalguard.interfaces.api.main import RedisPersistence, _dump_persistence, _load_persistence

    message = NS(chat=NS(type='private'), chat_id=ACTOR, from_user=NS(id=ACTOR), reply_html=AsyncMock(return_value=NS(message_id=903)))
    context = NS(user_data={})
    draft = dict(preview)
    draft.pop('form_actor')
    await tsh.send_creation_preview(message, context, draft)
    assert draft['form_actor'] == ACTOR and draft['card_message_id'] == 903
    assert message.reply_html.await_args.kwargs['reply_markup'].inline_keyboard[0][0].web_app.url == f'https://synthetic.example/preview/values?draft={PID}'
    redis = NS(hset=lambda *args: setattr(redis,'stored', args[-1]), hget=lambda *_: redis.remote)
    persist = RedisPersistence(redis)
    await persist.update_user_data(ACTOR, context.user_data | {'other':'unchanged'})
    assert _load_persistence(redis.stored) == {'other':'unchanged'}
    redis.remote = _dump_persistence({tsh.PREVIEW_KEY: {'pid':'old'}, 'other':'remote'})
    await persist.refresh_user_data(ACTOR, context.user_data)
    assert context.user_data[tsh.PREVIEW_KEY] is draft and context.user_data['other']=='remote'
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_signed_editor_rechecks_same_private_draft_after_off_loop_role_read(bot_preview, monkeypatch):
    from threading import Event, Timer, get_ident

    app, _, bot, preview, _ = bot_preview
    event_loop_thread = get_ident()
    started, release = Event(), Event()
    threads = []

    def lookup(_):
        threads.append(get_ident())
        started.set()
        release.wait(10)
        return NS(is_active=True, user_type=UserType.ANALYST)

    def replace_repository(_session):
        return NS(find_by_telegram_id=lookup)

    monkeypatch.setattr(api, "UserRepository", replace_repository)
    timer = Timer(10, release.set)
    async with client(app) as cx:
        timer.start()
        pending = asyncio.create_task(cx.post('/api/webapp/preview-values', json={'initData': signature(), 'draft': PID}))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            preview['pid'] = '123456abcdef'
        finally:
            release.set()
            timer.cancel()
        result = await pending
    assert threads and threads[0] != event_loop_thread
    assert result.status_code == 404
    bot.edit_message_text.assert_not_awaited()
