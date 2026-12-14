"""CI-only sitecustomize for the release-image startup proof. Never copied into the image."""
import json
from pathlib import Path
from urllib.parse import urlsplit

from telegram.request import HTTPXRequest


async def _telegram_response(self, url, method, *args, **kwargs):
    route = urlsplit(url)
    prefix = '/bot123456:ci_fixture_token/'
    op = route.path.removeprefix(prefix)
    if (route.hostname != 'api.telegram.org' or not route.path.startswith(prefix)
            or op not in {'getMe', 'setMyCommands'}):
        Path('/tmp/cg-unexpected-telegram').touch()
        raise AssertionError('unexpected Telegram call during isolated boot')
    Path(f'/tmp/cg-telegram-stub-{op}').touch()
    result = {'id': 123456, 'is_bot': True, 'first_name': 'Fixture', 'username': 'fixture_bot'} if op == 'getMe' else True
    return 200, json.dumps({'ok': True, 'result': result}).encode()


HTTPXRequest.do_request = _telegram_response
