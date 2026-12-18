"""No-network containment tests for account-scoped data and its legacy entry."""
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from capitalguard.config import Settings
from capitalguard.interfaces.api.routers import webapp


@pytest.mark.parametrize('path', [
    '/portfolio?initData=isolated-telegram-launch',
    '/read-models/trader/40001',
    '/read-models/trader/40001/recommendations',
    '/read-models/trader/40001/recommendations/TR-fixture',
    '/read-models/trader/40001/recommendations/REC-01234567890123456789012345?paper_proof=true',
    '/read-models/private-ledger-summary?actor_telegram_id=40001',
    '/channel-following?actor_telegram_id=40001',
])
def test_web_personal_reads_are_closed_before_account_lookup_when_held(monkeypatch, path):
    monkeypatch.setattr(webapp.settings, 'WEB_PERSONAL_READS_ENABLED', False)
    lookup = Mock(side_effect=AssertionError('personal read passed the hold'))
    monkeypatch.setattr(webapp, 'session_scope', lookup)
    monkeypatch.setattr(webapp, 'independent_read_session', lookup)
    monkeypatch.setattr(webapp, 'validate_telegram_data', lookup)
    app = FastAPI()
    app.include_router(webapp.router)
    with TestClient(app) as client:
        response = client.get('/api/webapp' + path)
    assert response.status_code == 503
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert response.json()['detail']['code'] == 'WEB_PERSONAL_READS_PAUSED'
    lookup.assert_not_called()


def test_personal_read_hold_is_default_and_does_not_disable_market_catalog(monkeypatch):
    monkeypatch.delenv('WEB_PERSONAL_READS_ENABLED', raising=False)
    assert Settings(_env_file=None).WEB_PERSONAL_READS_ENABLED is False
    monkeypatch.setattr(webapp.settings, 'WEB_PERSONAL_READS_ENABLED', False)
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'isolation-key')
    app = FastAPI()
    app.include_router(webapp.router)
    with TestClient(app) as client:
        response = client.get('/api/webapp/recommendations/assets?market=Spot', headers={'Authorization': 'Bearer isolation-key'})
    assert response.status_code == 200
    assert response.json()['ok'] is True
