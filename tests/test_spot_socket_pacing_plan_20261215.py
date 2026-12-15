"""No network: pressure and ordering over the existing Spot admission paths."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from capitalguard.infrastructure.market.ws_client import BinanceSpotWSClient, BinanceWSClient


class Socket:
    def __init__(self):
        self.sends = []

    async def send(self, raw):
        self.sends.append((time.monotonic(), json.loads(raw)))


@pytest.mark.asyncio
async def test_plan_and_scalar_controls_share_rolling_spot_budget_without_drops():
    client = BinanceSpotWSClient()
    client.ws = socket = Socket()
    client._connected = True
    client.current_symbols = {'btcusdt'}
    await asyncio.gather(client.update_plan_kline_scopes({('btcusdt', '1h')}), *(
        client.update_subscriptions(['BTCUSDT', token]) for token in ('ETHUSDT', 'BNBUSDT', 'SOLUSDT')
    ))
    assert [message['params'][0] for _, message in socket.sends] == [
        'btcusdt@kline_1h', 'ethusdt@aggTrade', 'bnbusdt@aggTrade',
        'ethusdt@aggTrade', 'solusdt@aggTrade', 'bnbusdt@aggTrade',
    ]
    times = [stamp for stamp, _ in socket.sends]
    assert max(sum(0 <= stamp - start < 1 for stamp in times) for start in times) == 3
    # Model one scheduled client ping and one server-triggered pong in the
    # busiest rolling window. Provider arrivals and abnormal bursts are not proved.
    assert max(sum(0 <= stamp - start < 1 for stamp in times) + 2 for start in times) == 5


@pytest.mark.asyncio
async def test_rest_admission_is_fifo_and_retry_after_is_rechecked_inside_wait():
    client = BinanceSpotWSClient()
    client._MIN_CALL_SPACING = 0.04
    outcomes = []

    async def admission(key):
        try:
            await client._rest_gate()
        except RuntimeError:
            outcomes.append((key, 'paused', time.monotonic()))
        else:
            outcomes.append((key, 'admitted', time.monotonic()))

    await asyncio.gather(*(admission(key) for key in range(4)))
    assert [row[:2] for row in outcomes] == [(k, 'admitted') for k in range(4)]
    assert all(b[2] - a[2] >= .039 for a, b in zip(outcomes, outcomes[1:]))
    pending = [asyncio.create_task(admission(key)) for key in range(4, 7)]
    await asyncio.sleep(0)
    response = SimpleNamespace(status_code=429, headers={'Retry-After': '5'})
    client._note_rest_response(response)
    old_deadline = client._rest_not_before
    client._note_rest_response(SimpleNamespace(status_code=418, headers={'Retry-After': '1'}))
    assert client._rest_not_before == old_deadline
    await asyncio.gather(*pending)
    assert [row[:2] for row in outcomes[4:]] == [(k, 'paused') for k in range(4, 7)]


@pytest.mark.asyncio
async def test_futures_existing_json_and_rest_admission_do_not_take_spot_locks():
    client = BinanceWSClient()
    client.ws = socket = Socket()
    client._connected = True
    await client.update_subscriptions(['BTCUSDT'])
    await client.update_subscriptions(['ETHUSDT'])
    await client._rest_gate()
    assert [message['method'] for _, message in socket.sends] == ['SUBSCRIBE', 'SUBSCRIBE', 'UNSUBSCRIBE']
    assert socket.sends[-1][0] - socket.sends[0][0] < .1
