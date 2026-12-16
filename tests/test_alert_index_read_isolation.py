"""The trigger read can park without parking the shared loop or rolling back index state."""
import asyncio
from threading import Event
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services import alert_service as als
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
from capitalguard.infrastructure.db.models import Recommendation
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_pg_native_spot_sequence import _point
from tests.test_pg_stage_b_native_evaluator import _accept


@pytest.mark.asyncio
async def test_stalled_index_read_does_not_block_native_commit_or_overwrite_new_index(factory, monkeypatch):
    rec_id = await asyncio.to_thread(_accept, factory, paper=True, targets=[
        {'price': '120', 'close_percent': 50}, {'price': '140', 'close_percent': 50},
    ])
    dispatch = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), None), factory,
                                          factory.begin, paper_analyst=3696045)
    initial = (_point(10, '95'), _point(11, '96'))
    await dispatch.apply(dispatch.snapshot(), initial)

    svc = AlertService(MagicMock(), MagicMock(), MagicMock(), MagicMock())
    svc._triggers_lock = asyncio.Lock()
    started = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    old = {'asset': 'ETHUSDT', 'market': 'Futures', 'item_type': 'recommendation', 'id': 1}
    new = {**old, 'id': 2}
    monkeypatch.setattr(als, 'session_scope', factory)

    def index_query(_session):
        if not started.is_set():
            loop.call_soon_threadsafe(started.set)
            assert release.wait(4), 'synchronous index query parked the event loop'
            return [old]
        return [new]

    monkeypatch.setattr(svc.repo, 'list_all_active_triggers_data', index_query)
    refresh = asyncio.create_task(svc.build_triggers_index_preserving_state())
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert not refresh.done()
        page = (*initial, _point(12, '99'), _point(13, '101'), _point(14, '120'))
        for _ in range(3):
            await dispatch.apply(dispatch.snapshot(), page)
        with factory() as session:
            rec = session.get(Recommendation, rec_id)
            assert [e.event_type for e in sorted(rec.events, key=lambda e: e.id)] == [
                'CREATED_PENDING', 'ACTIVATED', 'TP1_HIT', 'PARTIAL',
            ]
            assert rec.open_size_percent == 50
        assert await svc.build_triggers_index()
        assert svc.active_triggers['ETHUSDT:Futures'] == [new]
        assert not refresh.done()
    finally:
        release.set()
        assert await asyncio.wait_for(refresh, 3)
    assert svc.active_triggers['ETHUSDT:Futures'] == [new]
    assert svc._inflight_reads == []
