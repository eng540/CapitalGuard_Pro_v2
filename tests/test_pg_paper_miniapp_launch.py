"""The private bot launch reaches the existing Mini App and real paper guards."""
import json
from copy import copy
from unittest.mock import Mock

import httpx
import pytest
from starlette.datastructures import State

from capitalguard.application.services.creation_service import CreationService
from capitalguard.domain.entities import UserType
from capitalguard.domain.native_spot_paper import is_native_spot_paper_revision
from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage, Recommendation, UserTrade
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.interfaces.api.main import app
from capitalguard.interfaces.api.routers import webapp
from capitalguard.interfaces.telegram.commands import get_main_menu_keyboard
from capitalguard.interfaces.telegram.keyboards import VISUAL_CREATOR_ENTRY_TEXT, main_creation_keyboard
from tests.test_b4a_webapp_hash_compare import TOK, _fields, _sign
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401


@pytest.mark.asyncio
async def test_private_button_same_app_signed_preview_then_one_paper_save(factory, monkeypatch):
    notifier = Mock()
    service = CreationService(RecommendationRepository(), notifier, None, None)
    service.native_stage_b_acceptance_enabled = True
    service.native_spot_sequence_only = True
    service.native_spot_paper_analyst = 111
    # Keep venue dispatch and all post-commit tasks detached from this local test.
    monkeypatch.setattr(service, 'schedule_activation_after_commit', Mock())
    isolated_app = copy(app)
    isolated_app.state = State({'services': {'creation_service': service}})
    monkeypatch.setattr(webapp, 'session_scope', factory.begin)
    monkeypatch.setattr(webapp.settings, 'TELEGRAM_BOT_TOKEN', TOK)
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'disposable-key')
    monkeypatch.setattr(webapp.settings, 'TELEGRAM_WEBHOOK_URL', 'https://disposable.invalid/webhook')
    with factory.begin() as session:
        for telegram_id in (111, 222):
            user = UserRepository(session).find_or_create(telegram_id=telegram_id, first_name='Synthetic')
            user.user_type = UserType.ANALYST
            user.is_active = True

    keyboard = get_main_menu_keyboard(is_analyst=True, is_admin=True)
    assert keyboard.keyboard[0][0].text == VISUAL_CREATOR_ENTRY_TEXT
    assert keyboard.keyboard[0][0].web_app is None
    launch_url = main_creation_keyboard(private=True).inline_keyboard[0][0].web_app.url
    assert launch_url == 'https://disposable.invalid/new'
    assert not any(button.web_app for row in get_main_menu_keyboard().keyboard for button in row)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=isolated_app), base_url='https://disposable.invalid') as client:
        page = await client.get(launch_url)
        assert page.status_code == 200 and '/static/paper_breakout.js' in page.text
        assert 'id="paper-breakout" hidden' in page.text and 'telegram-web-app.js' in page.text
        assert (await client.get('/static/paper_breakout.js')).status_code == 200
        body = dict(initData=_sign(_fields()), actor_telegram_id=222, asset='BTCUSDT', market='Spot',
                    side='LONG', order_type='BREAKOUT', entry=100, stop_loss=90, targets_raw='120@100',
                    channel_ids=[], leverage=None)
        preview = '/api/webapp/recommendations/preview'
        confirm = '/api/webapp/recommendations/confirm'
        assert (await client.post(preview, json={**body, 'initData': ''})).status_code == 401
        wrong_actor = _sign({**_fields(), 'user': json.dumps({'id': 222})})
        assert not (await client.post(preview, json={**body, 'initData': wrong_actor})).json()['ok']
        assert not (await client.post(preview, json={**body, 'channel_ids': [-100123]})).json()['ok']
        with factory.begin() as session:
            UserRepository(session).find_by_telegram_id(111).is_active = False
        inactive = (await client.post(preview, json=body)).json()
        assert not inactive['ok'] and 'active paper analyst' in inactive['error']['message']
        with factory.begin() as session:
            UserRepository(session).find_by_telegram_id(111).is_active = True
        data = (await client.post(preview, json=body)).json()['preview']
        assert data['paper_only'] and data['order_type'] == 'BREAKOUT'
        assert data['publication'] == {'state': 'NOT_QUEUED', 'eligible_channel_count': 0}
        with factory() as session:
            assert session.query(Recommendation).count() == 0
        body['idempotency_key'] = 'synthetic-paper-confirm-0001'
        saved = (await client.post(confirm, json=body)).json()
        assert saved['ok'] and saved['publication']['state'] == 'SAVED'
        assert saved['publication']['queued_delivery_count'] == 0
        assert (await client.post(confirm, json=body)).json() == saved
        with factory() as session:
            rec = session.query(Recommendation).one()
            assert rec.native_order_kind == 'BREAKOUT' and is_native_spot_paper_revision(rec.native_acceptance_revision)
            assert all(session.query(model).count() == 0 for model in (PublicationDelivery, PublishedMessage, UserTrade))
    service.schedule_activation_after_commit.assert_called_once()
    assert not notifier.mock_calls
