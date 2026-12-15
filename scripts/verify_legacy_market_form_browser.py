#!/usr/bin/env python3
"""Run the actual legacy form in local Chrome; all requests are synthetic loopback fixtures."""
import argparse
import asyncio
import base64
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Thread
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

import websockets

PAGE = Path('src/capitalguard/interfaces/api/static/create_trade.html')
SDK = '''window.fixtureAlerts=[]; window.Telegram={WebApp:{expand(){},ready(){},initData:'browser-fixture',
  close(){},showAlert(s){window.fixtureAlerts.push(s);},HapticFeedback:{selectionChanged(){},impactOccurred(){},
  notificationOccurred(){}}}};'''


class Fixture(BaseHTTPRequestHandler):
    quotes = deque()
    requests = []
    posts = []

    def log_message(self, *_):
        return

    def respond(self, response, mime='application/json', status=200):
        body = response.encode()
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path)
        if path.path == '/new':
            local_page = PAGE.read_text().replace('https://telegram.org/js/telegram-web-app.js', '/fixture-sdk.js')
            self.respond(local_page, 'text/html; charset=utf-8')
        elif path.path == '/fixture-sdk.js':
            self.respond(SDK, 'text/javascript')
        elif path.path == '/api/webapp/channels':
            self.respond('{"ok":true,"channels":[]}')
        elif path.path == '/api/webapp/price':
            query = parse_qs(path.query)
            self.requests.append(query)
            self.respond(json.dumps(self.quotes.popleft()) if self.quotes else '{}')
        else:
            self.respond('{}', status=404)

    def do_POST(self):
        if self.path != '/api/webapp/create':
            return self.respond('{}', status=404)
        self.posts.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
        self.respond('{"ok":true}')


class CDP:
    def __init__(self, socket):
        self.socket = socket
        self.id = 0

    async def call(self, method, **params):
        self.id += 1
        await self.socket.send(json.dumps({'id': self.id, 'method': method, 'params': params}))
        while True:
            frame = json.loads(await asyncio.wait_for(self.socket.recv(), 5))
            if frame.get('id') == self.id:
                assert 'error' not in frame, frame
                return frame.get('result', {})

    async def js(self, expression):
        result = await self.call('Runtime.evaluate', expression=expression, returnByValue=True)
        assert 'exceptionDetails' not in result, result
        return result['result'].get('value')

    async def until(self, expression):
        for _ in range(50):
            if await self.js(expression):
                return
            await asyncio.sleep(.1)
        raise AssertionError(expression)

    async def screenshot(self, path):
        if path:
            result = await self.call('Page.captureScreenshot', format='png', captureBeyondViewport=False)
            path.write_bytes(base64.b64decode(result['data']))


def quote(symbol, market, value, scope='venue_only'):
    return dict(symbol=symbol, market=market, price=value, source=scope,
                status='available' if value is not None else 'unavailable')


async def run(chrome, capture):
    Fixture.quotes.clear()
    Fixture.requests.clear()
    Fixture.posts.clear()
    Fixture.quotes.extend([quote('BTCUSDT', 'Futures', 88, 'aggregate'), quote('BTCUSDT', 'Spot', 104),
                           quote('ETHUSDT', 'Spot', 108), quote('SOLUSDT', 'Spot', None)])
    origin = ThreadingHTTPServer(('127.0.0.1', 0), Fixture)
    server = Thread(target=origin.serve_forever, daemon=True)
    server.start()
    with tempfile.TemporaryDirectory(prefix='cg-market-form-browser-') as directory:
        data = Path(directory)
        args = [chrome, '--headless', '--no-sandbox', '--disable-dev-shm-usage', '--disable-background-networking',
                '--no-first-run', '--no-default-browser-check', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
                '--remote-debugging-port=0', f'--user-data-dir={data}', '--window-size=1050,1320', 'about:blank']
        with (data / 'chrome.log').open('w') as log:
            browser = subprocess.Popen(args, stdout=log, stderr=log)
        try:
            portfile = data / 'DevToolsActivePort'
            for _ in range(50):
                if portfile.is_file():
                    break
                await asyncio.sleep(.1)
            port = int(portfile.read_text().splitlines()[0])
            with urlopen(f'http://127.0.0.1:{port}/json/list', timeout=5) as handles:
                tab = next(target for target in json.load(handles) if target['type'] == 'page')
            async with websockets.connect(tab['webSocketDebuggerUrl'], max_size=8_000_000) as ws:
                cdp = CDP(ws)
                await cdp.call('Page.navigate', url=f'http://127.0.0.1:{origin.server_port}/new')
                await cdp.until("document.querySelector('#livePrice')?.innerText === 'N/A' && typeof calcRR === 'function'")
                await cdp.js("document.querySelector('#btnMarket').click(); document.querySelector('#sl').value='80';")
                await cdp.until("document.querySelector('#submitBtn').disabled && document.querySelector('#submitBtn').innerText.includes('Market price unavailable')")
                await cdp.js("[...document.querySelectorAll('.chip')].find(x=>x.textContent==='R:R 1:2').click(); document.querySelector('#submitBtn').click();")
                assert await cdp.js("document.querySelectorAll('.target-row').length") == 1
                assert not Fixture.posts and len(Fixture.requests) == 1
                assert await cdp.js("document.querySelector('#riskLabel').textContent") == 'Risk unavailable'
                await asyncio.sleep(.4)
                await cdp.screenshot(capture / 'legacy-market-unavailable.png' if capture else None)

                await cdp.js("document.querySelector('#optSpot').click()")
                await cdp.until("document.querySelector('#livePrice').innerText === '104'")
                await cdp.js("[...document.querySelectorAll('.chip')].find(x=>x.textContent==='R:R 1:2').click()")
                assert await cdp.js("document.querySelectorAll('.tp-price')[1].value") == '152.00'
                await cdp.until("!document.querySelector('#submitBtn').disabled")
                await asyncio.sleep(.4)
                await cdp.screenshot(capture / 'legacy-market-spot-fixture.png' if capture else None)
                await cdp.js("document.querySelector('#submitBtn').click()")
                for _ in range(20):
                    if Fixture.posts:
                        break
                    await asyncio.sleep(.1)
                assert len(Fixture.posts) == 1 and Fixture.posts[0]['entry'] == 0
                assert Fixture.posts[0]['targets_raw'] == '152.00@100'

                await cdp.js("document.querySelector('#asset').value='ETHUSDT'; document.querySelector('#asset').dispatchEvent(new Event('input'))")
                await cdp.until("document.querySelector('#livePrice').innerText === '108'")
                assert await cdp.js("document.querySelectorAll('.tp-price')[1].value") == '152.00'
                assert await cdp.js("document.querySelector('#submitBtn').disabled") and len(Fixture.posts) == 1
                await cdp.js("document.querySelector('#asset').value='SOLUSDT'; document.querySelector('#asset').dispatchEvent(new Event('input'))")
                for _ in range(25):
                    if len(Fixture.requests) == 4:
                        break
                    await asyncio.sleep(.1)
                await cdp.until("document.querySelector('#livePrice').innerText === 'N/A'")
                assert await cdp.js("document.querySelector('#submitBtn').disabled") and len(Fixture.posts) == 1
                assert Fixture.requests == [
                    {'symbol':[symbol], 'market':[market], 'quote_scope':['venue']}
                    for symbol, market in [('BTCUSDT','Futures'),('BTCUSDT','Spot'),('ETHUSDT','Spot'),('SOLUSDT','Spot')]
                ]
                print('Local Chrome: aggregate and missing quotes block calculation and submission, Spot quote works, stale targets do not cross scope, original create payload unchanged.')
        finally:
            browser.terminate()
            browser.wait(timeout=10)
            origin.shutdown()
            origin.server_close()
            server.join(timeout=5)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chrome', default=shutil.which('google-chrome'))
    parser.add_argument('--capture', type=Path)
    opts = parser.parse_args()
    if not opts.chrome:
        parser.error('Chrome is required')
    if opts.capture:
        opts.capture.mkdir(exist_ok=True, parents=True)
    asyncio.run(run(opts.chrome, opts.capture))
