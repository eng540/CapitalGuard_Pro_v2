from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
import json

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from telegram import MenuButtonCommands, MenuButtonWebApp, WebAppInfo

from capitalguard.application.services.web_command_service import WebCommandError, WebCommandService
from capitalguard.config import settings
from capitalguard.infrastructure.db.models import UserType
from capitalguard.interfaces.api.routers import webapp
from capitalguard.interfaces.telegram import owner_web_app_menu as menu
from tests.test_b4a_webapp_hash_compare import TOK, _fields, _sign

ORIGIN='https://capitalguard-web-production.up.railway.app'
OWNER=1001
ACTIVE={OWNER:UserType.ANALYST,1002:UserType.ANALYST,1003:UserType.TRADER}
ENTRY=MenuButtonWebApp('فتح CapitalGuard Web', WebAppInfo(ORIGIN))


class Provider:
    """Model Telegram's inherited default independently of per-chat overrides."""
    def __init__(self):
        self.default=MenuButtonCommands()
        self.overrides={OWNER:ENTRY}
        self.get_chat=AsyncMock(side_effect=lambda uid: SimpleNamespace(id=uid,type='private'))
        self.get_chat_menu_button=AsyncMock(side_effect=self.get_button)
        self.set_chat_menu_button=AsyncMock(side_effect=self.set_button)

    def get_button(self,chat_id=None):
        return self.overrides.get(chat_id,self.default)

    def set_button(self,*,menu_button,chat_id=None):
        if chat_id is None: self.default=menu_button
        else: self.overrides[chat_id]=menu_button
        return True


@pytest.mark.asyncio
async def test_default_one_provider_write_preserves_owner_override_and_no_role_is_granted():
    bot=Provider()
    assert await menu.configure_owner_web_app_menu(bot,ORIGIN,OWNER)
    assert await menu.configure_default_web_app_menu(bot,ORIGIN+'/')
    assert await menu.configure_default_web_app_menu(bot,ORIGIN)
    assert bot.get_chat_menu_button.await_args_list == [call(chat_id=OWNER),call(),call(),call()]
    bot.set_chat_menu_button.assert_awaited_once_with(menu_button=ENTRY)
    assert bot.overrides=={OWNER:ENTRY}
    assert all(bot.get_button(uid)==ENTRY for uid in (OWNER,1002,1003,1004))


@pytest.mark.asyncio
@pytest.mark.parametrize('raw', [None,'https://example.invalid/webhook','https://a.railway.internal','https://example.invalid/?secret=1'])
async def test_missing_or_unsafe_origin_never_mutates_provider(raw):
    bot=Provider()
    assert not await menu.configure_default_web_app_menu(bot,raw)
    bot.get_chat_menu_button.assert_not_awaited()
    bot.set_chat_menu_button.assert_not_awaited()


@pytest.mark.asyncio
async def test_readback_mismatch_is_not_success_and_logs_no_provider_payload(caplog):
    bot=Provider()
    bot.get_chat_menu_button.side_effect=[MenuButtonCommands(),MenuButtonWebApp('wrong',WebAppInfo('https://bad.invalid'))]
    assert not await menu.configure_default_web_app_menu(bot,ORIGIN)
    assert 'verification_failed' in caplog.text and 'https://' not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize('telegram_id,role,create,audit,ops', [
    (OWNER,'admin',True,True,True),(1002,'analyst',True,True,False),
    (1003,'trader',False,True,False)  # channel audit open to all; creation/ops stay role-bound,(1004,'user',False,False,False),
])
async def test_default_entry_and_actual_signed_core_session_return_role_with_separate_command_gates(monkeypatch,telegram_id,role,create,audit,ops):
    bot=Provider()
    assert await menu.configure_default_web_app_menu(bot,ORIGIN)
    assert bot.get_button(telegram_id).web_app.url==ORIGIN
    actors={uid:SimpleNamespace(telegram_user_id=uid,user_type=kind,is_active=True) for uid,kind in ACTIVE.items()}
    monkeypatch.setattr(settings,'API_KEY','synthetic-menu-auth-key')
    monkeypatch.setattr(settings,'TELEGRAM_BOT_TOKEN',TOK)
    monkeypatch.setattr(settings,'TELEGRAM_ADMIN_CHAT_ID',str(OWNER))
    policy=SimpleNamespace(get=lambda model,key,populate_existing=False: None)
    monkeypatch.setattr(webapp,'independent_read_session',lambda:nullcontext(policy))
    monkeypatch.setattr(webapp,'session_scope',lambda:nullcontext(policy))
    monkeypatch.setattr(webapp.UserRepository,'find_by_telegram_id',lambda _,uid:actors.get(uid))
    app=FastAPI(); app.include_router(webapp.router)
    headers={'Authorization':'Bearer synthetic-menu-auth-key'}
    signed=_sign({**_fields(),'user':json.dumps({'id':telegram_id,'first_name':'Synthetic'})})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://core.invalid',headers=headers) as client:
        response=await client.post('/api/webapp/telegram/verify',json={'init_data':signed})
        assert response.json()=={'ok':True,'telegram_id':telegram_id,'role':role}
        caps=await client.get('/api/webapp/identity/workspace-role',params={'actor_telegram_id':telegram_id})
        assert caps.json()=={'ok':True,'role':role,'can_create_recommendation':create}
        denied=await client.post('/api/webapp/telegram/verify',json={'init_data':signed.replace('hash=','hash=f')})
        assert denied.status_code==403
    commands=WebCommandService()
    if create: assert commands.require_analyst(None,telegram_id) is actors[telegram_id]
    else:
        with pytest.raises(WebCommandError): commands.require_analyst(None,telegram_id)
    if ops: assert commands.require_active_owner(None,telegram_id) is actors[telegram_id]
    else:
        with pytest.raises(WebCommandError): commands.require_active_owner(None,telegram_id)
    if role!='user': assert webapp._require_workspace_actor(policy,telegram_id) is actors[telegram_id]
    else:
        with pytest.raises(HTTPException): webapp._require_workspace_actor(policy,telegram_id)
    if audit: assert webapp._require_workspace_actor(policy,telegram_id,audit=True) is actors[telegram_id]
    else:
        with pytest.raises(HTTPException): webapp._require_workspace_actor(policy,telegram_id,audit=True)
