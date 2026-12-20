"""Standalone AI text market contract with a synthetic model transport."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ai_service'))
import main
from schemas import ParseRequest
from services import llm_parser


@pytest.mark.asyncio
@pytest.mark.parametrize('value, expected', [('العقود الآجلة', 'FUTURES'), (' Spot ', 'SPOT'),
    ('FUTURES', 'FUTURES'), (None, None), ('', 'malformed_output'), ([], 'malformed_output'),
    ('   ', 'malformed_output'), ('margin', 'malformed_output'), ({}, 'malformed_output')])
async def test_model_market_through_service_endpoint(monkeypatch, value, expected):
    route = SimpleNamespace(route_name='fixture', api_url='https://fixture.invalid/model', model='fixture',
        provider='fixture', protocol='openai', headers=lambda: {}, timeout=5, extra_body={})
    router = SimpleNamespace(routes_for=lambda kind: [route], record_success=lambda r: None)
    monkeypatch.setattr(llm_parser, 'router_enabled', lambda: True)
    monkeypatch.setattr(llm_parser, 'get_provider_router', lambda: router)

    async def completion(url, headers, payload):
        assert '"market": "FUTURES"' in payload['messages'][0]['content']
        data = {'asset': 'SOLUSDT', 'side': 'LONG', 'entry': 123, 'stop_loss': 120, 'targets': [128], 'market': value}
        return True, {'choices': [{'message': {'content': json.dumps(data)}}]}, 200, '', None, None

    monkeypatch.setattr(llm_parser, '_post_with_retries', completion)
    result = await main.parse_trade_text(ParseRequest(text='Synthetic fixture market statement', user_id=239,
                                                       ai_only=True, direct_historical_text=True))
    if expected == 'malformed_output':
        assert result.status == 'error' and result.error_code == expected and result.data is None
    else:
        assert result.status == 'success' and result.data.market == expected
