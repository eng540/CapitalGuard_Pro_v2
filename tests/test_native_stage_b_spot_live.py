import json
from contextlib import asynccontextmanager

import httpx
import pytest

from capitalguard.application.services import native_stage_b_spot_live as live
from capitalguard.boot import build_services, settings


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', [None, 'divergent', 'rolled', 'throttled', 'ban_no_retry', 'ws_throttled', 'ws_ban_no_retry', 'ws_duplicate', 'unit'])
async def test_public_spot_probe_has_no_execution_authority(monkeypatch, fault):
    epoch = 1797182130123000
    trades = [{'e': 'trade', 's': 'BTCUSDT', 't': i, 'T': epoch+i, 'p': '100.01'} for i in (10, 11)]

    class Socket:
        async def recv(self):
            return json.dumps(trades.pop(0))

    @asynccontextmanager
    async def connect(url, **options):
        assert url == live.WS and options['max_queue'] == 16
        if fault in ('ws_throttled', 'ws_ban_no_retry', 'ws_duplicate'):
            from websockets.datastructures import Headers
            headers = Headers([('Retry-After', '180')]) if fault == 'ws_throttled' else Headers()
            if fault == 'ws_duplicate':
                headers = Headers([('Retry-After', '180'), ('Retry-After', '60')])
            raise live.websockets.InvalidStatusCode(429 if fault == 'ws_throttled' else 418, headers)
        socket = Socket()
        socket.closed = False
        try:
            yield socket
        finally:
            socket.closed = True

    def response(request):
        assert request.method == 'GET' and str(request.url).startswith(live.REST + '?')
        assert request.url.params['limit'] == '500'
        assert request.headers['X-MBX-TIME-UNIT'] == 'MICROSECOND'
        assert 'authorization' not in request.headers and 'x-mbx-apikey' not in request.headers
        if fault == 'throttled':
            return httpx.Response(429, headers={'Retry-After': '180'})
        if fault == 'ban_no_retry':
            return httpx.Response(418)
        page = [{'id': i, 'time': epoch+i, 'price': '100.01'} for i in (10, 11, 12)]
        if fault == 'divergent':
            page[0]['price'] = '100.02'
        elif fault == 'rolled':
            page = page[1:]
        elif fault == 'unit':
            page[0]['time'] //= 1000
        return httpx.Response(200, json=page)

    monkeypatch.setattr(live.websockets, 'connect', connect)
    monkeypatch.setattr(settings, 'NATIVE_SPOT_SOURCE_PROBE_ENABLED', True)
    services = build_services()
    owner = services['native_spot_evidence_owner']
    assert services['alert_service'].native_stage_b_evidence_owner is owner
    assert services['alert_service'].lifecycle_service is services['lifecycle_service']
    assert not services['creation_service'].native_stage_b_acceptance_enabled
    class FixtureGate:
        def claim(self):
            return 'fixture-claim'

        def begin_observation(self, claim):
            return True

        def finish(self, claim, delay):
            assert claim == 'fixture-claim' and delay >= 60
            return True

    owner._gate = FixtureGate()
    async with httpx.AsyncClient(transport=httpx.MockTransport(response), trust_env=False) as client:
        assert await owner.probe_once(client) is (fault is None)
        if fault in ('throttled', 'ban_no_retry', 'ws_throttled', 'ws_ban_no_retry', 'ws_duplicate'):
            assert await owner.probe_once(client) is False
            assert owner.diagnostics()['native_spot_probe_attempts'] == 1
            assert owner._retry_not_before > live.time.monotonic() + 170
            assert (owner._retry_not_before == float('inf')) is (fault.endswith('ban_no_retry') or fault == 'ws_duplicate')
    assert owner.diagnostics()['native_spot_transport_verified'] is (fault is None)
    assert owner.diagnostics()['native_spot_acceptance_order_verified'] is False
    assert await owner.recover(1, 'new') is None


@pytest.mark.asyncio
@pytest.mark.parametrize('sequences,expected', [((12, 13), (10, 11, 12, 13)), ((13,), None), ((12, 14), None)])
async def test_same_socket_extension_never_jumps_a_sequence(sequences, expected):
    from capitalguard.application.services.native_stage_b_spot_source import BoundedSpotEvidenceSource
    from capitalguard.application.services.native_stage_b_spot_sequence import verified_sequence_points

    epoch = 1797182130123000
    source = BoundedSpotEvidenceSource('BTCUSDT', 1)
    rows = []
    for seq in (10, 11):
        assert source.observe_stream_trade({'e': 'trade', 's': 'BTCUSDT', 't': seq, 'T': epoch + seq, 'p': '100'},
                                          generation=1, time_unit='us')
        rows.append(source.freeze_horizon()[0])
    points = verified_sequence_points('BTCUSDT', (11, rows))
    captured = []

    class Socket:
        async def recv(self):
            try:
                seq = next(ids)
            except StopIteration:
                raise TimeoutError from None
            return json.dumps({'e': 'trade', 's': 'BTCUSDT', 't': seq, 'T': epoch + seq, 'p': '100'})

    class Dispatch:
        async def apply(self, eligible, verified):
            assert eligible == ((42, 'revision'),)
            captured.append(tuple(p.sequence for p in verified))

    ids = iter(sequences)
    owner = live.LiveSpotEvidenceOwner(None, Dispatch())
    owner._generation = 1
    await owner._continue_verified_stream(Socket(), source, ((42, 'revision'),), points)
    assert captured == ([expected, expected] if expected else [])


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['snapshot', 'network', 'snapshot_unconfirmed_finish'])
async def test_only_confirmed_pre_network_claim_can_finalize_on_db_failure(monkeypatch, stage):
    from sqlalchemy.exc import OperationalError

    finished, network = [], []

    class Gate:
        def claim(self):
            return 'owned-token'

        def begin_observation(self, claim):
            return True

        def finish(self, claim, delay):
            finished.append((claim, delay))
            return stage != 'snapshot_unconfirmed_finish'

    class Dispatch:
        def snapshot(self):
            if stage.startswith('snapshot'):
                raise OperationalError('read', {}, RuntimeError())
            return ((1, 'revision'),)

    async def observe(self, client, eligible=None):
        network.append(True)
        raise OperationalError('write', {}, RuntimeError())

    monkeypatch.setattr(live.LiveSpotEvidenceOwner, '_observe', observe)
    owner = live.LiveSpotEvidenceOwner(Gate(), Dispatch())
    assert await owner.probe_once(None) is False
    assert finished == ([] if stage == 'network' else [('owned-token', 60)])
    assert network == ([True] if stage == 'network' else [])
