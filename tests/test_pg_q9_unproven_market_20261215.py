"""An unset market with assumption disabled cannot reach the Spot-default HTTP adapter."""
import pytest

from capitalguard.application.services.simulation_completion_service import SimulationCompletionService
from capitalguard.config import settings
from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt
from capitalguard.infrastructure.market import binance_client
from tests.test_pg_q9_simulation_completion_20261215 import (
    M, PUB, _events, _signal, engine, factory, pytestmark, s,  # noqa: F401
)
from tests.test_q9_provider_request_budget_20261215 import _FakeStore, _Harness, _Response, _page


@pytest.mark.parametrize('mode', ['scheduled', 'manual'])
def test_absent_market_does_not_default_to_spot_when_assumption_off(s, monkeypatch, mode):
    known = _signal(s, 405, market='Futures') if mode == 'scheduled' else None
    pending = _signal(s, 404, market=None)
    pending_id = pending.id
    known_id = known.id if known is not None else None
    s.commit()
    monkeypatch.setattr(settings, 'HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED', False)
    monkeypatch.setattr(binance_client, '_throttle_store', lambda: _FakeStore())
    h = _Harness(monkeypatch, [_Response(200, _page(PUB, 2))])
    service = SimulationCompletionService()
    now = PUB + M
    blocked = {'signal_id': pending_id, 'status': 'MARKET_UNPROVEN', 'new_events': 0}
    if mode == 'scheduled':
        results = service.sweep(s, now=now, cap=1)
        assert [c['url'] for c in h.calls] == [binance_client.FUTURES_KLINES]
        assert blocked in results and any(r['signal_id'] == known_id and r['status'] == 'OPEN' for r in results)
    else:
        assert service.complete_one(s, signal_id=pending_id, now=now) == blocked
        assert h.calls == []
    assert _events(s, pending_id) == []
    assert s.query(HistoricalCompletionAttempt).filter_by(signal_id=pending_id).count() == 0


@pytest.mark.parametrize('explicit,assumed,market_enabled,endpoint', [
    ('Spot', 'FUTURES', False, binance_client.SPOT_KLINES),
    ('Futures', 'SPOT', False, binance_client.FUTURES_KLINES),
    (None, 'SPOT', True, binance_client.SPOT_KLINES),
])
def test_approved_series_still_reaches_same_provider(s, monkeypatch, explicit, assumed, market_enabled, endpoint):
    signal = _signal(s, 406, market=explicit)
    signal_id = signal.id
    s.commit()
    monkeypatch.setattr(settings, 'HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED', market_enabled)
    monkeypatch.setattr(settings, 'HISTORICAL_ASSUMED_MARKET', assumed)
    monkeypatch.setattr(binance_client, '_throttle_store', lambda: _FakeStore())
    h = _Harness(monkeypatch, [_Response(200, _page(PUB, 2))])
    result = SimulationCompletionService().complete_one(s, signal_id=signal_id, now=PUB + M)
    assert result['status'] == 'OPEN' and [c['url'] for c in h.calls] == [endpoint]
    assert s.get(type(signal), signal_id).market == explicit


def test_locked_completion_rechecks_current_market_not_stale_identity_map(s, factory, monkeypatch):
    signal = _signal(s, 407, market='Futures')
    signal_id = signal.id
    s.commit()
    with factory.begin() as other:
        other.get(type(signal), signal_id).market = None
    assert signal.market == 'Futures'
    monkeypatch.setattr(settings, 'HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED', False)
    h = _Harness(monkeypatch, [])
    monkeypatch.setattr(binance_client, '_throttle_store', lambda: _FakeStore())
    result = SimulationCompletionService().complete_one(s, signal_id=signal_id, now=PUB + M, candles=[])
    assert result == {'signal_id': signal_id, 'status': 'MARKET_UNPROVEN', 'new_events': 0}
    assert h.calls == [] and _events(s, signal_id) == []
