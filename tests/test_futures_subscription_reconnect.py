import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from capitalguard.infrastructure.market import ws_client


@pytest.mark.asyncio
async def test_futures_replays_desired_set_per_connection_and_only_sends_live_deltas(monkeypatch):
    client = ws_client.BinanceWSClient()
    sockets = []
    sleep = asyncio.sleep

    class Socket:
        def __init__(self):
            self.sent = []

        async def send(self, raw):
            self.sent.append(json.loads(raw))
            await sleep(0)

        async def recv(self):
            if self is sockets[0]:
                raise OSError('synthetic disconnect')
            await asyncio.gather(
                client.update_subscriptions(['ETHUSDT', 'BTCUSDT']),
                client.update_subscriptions(['BTCUSDT', 'ETHUSDT']),
            )
            await client.update_subscriptions(['ETHUSDT'])
            await client.update_subscriptions(['ethusdt'])
            client._running = False
            return '{"result":null,"id":2}'

    @asynccontextmanager
    async def connect(*args, **kwargs):
        sock = Socket()
        sockets.append(sock)
        yield sock

    async def no_delay(_seconds):
        await sleep(0)

    monkeypatch.setattr(ws_client.websockets, 'connect', connect)
    monkeypatch.setattr(ws_client.asyncio, 'sleep', no_delay)
    await client.update_subscriptions(['BTCUSDT'])
    client._running = True
    await asyncio.wait_for(client._listen_loop(), timeout=2)
    # Unique request ids bind Binance's result reply to each aggTrade
    # request (acceptance proof); ids never reuse 1/2 across requests.
    assert [s.sent for s in sockets] == [
        [{'method': 'SUBSCRIBE', 'params': ['btcusdt@aggTrade'], 'id': 1000001}],
        [{'method': 'SUBSCRIBE', 'params': ['btcusdt@aggTrade'], 'id': 1000002},
         {'method': 'SUBSCRIBE', 'params': ['ethusdt@aggTrade'], 'id': 1000003},
         {'method': 'UNSUBSCRIBE', 'params': ['btcusdt@aggTrade'], 'id': 1000004}],
    ]
    assert client.current_symbols == {'ethusdt'}
