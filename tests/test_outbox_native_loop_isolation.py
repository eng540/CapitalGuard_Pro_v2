"""A blocked publication scan/projection cannot park the API loop's native event writer."""
import asyncio
from threading import Event
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.models import Recommendation
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_pg_native_spot_sequence import _point
from tests.test_pg_stage_b_native_evaluator import _accept


@pytest.mark.asyncio
@pytest.mark.parametrize('blocked_phase', ['scan', 'projection'])
async def test_outbox_wait_does_not_block_native_commits(factory, monkeypatch, blocked_phase):
    rid = await asyncio.to_thread(_accept, factory, paper=True, targets=[
        {'price': '120', 'close_percent': 50}, {'price': '140', 'close_percent': 50},
    ])
    dispatch = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), None), factory,
                                          factory.begin, paper_analyst=3696045)
    initial = (_point(10, '95'), _point(11, '96'))
    await dispatch.apply(dispatch.snapshot(), initial)
    saved = asyncio.Event()
    delivered = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    outbox = PublicationOutboxService(MagicMock(), MagicMock())

    def hold(value):
        loop.call_soon_threadsafe(saved.set)
        assert release.wait(4), 'publication read parked the event loop'
        return value

    def collect(limit):
        work = [(1, rid)]
        return hold(work) if blocked_phase == 'scan' else work

    def project(_id):
        return hold(object()) if blocked_phase == 'projection' else object()

    async def delivery(*args):
        delivered.set()

    monkeypatch.setattr(outbox, '_collect_due_work', collect)
    monkeypatch.setattr(outbox, '_load_delivery_entity', project)
    monkeypatch.setattr(outbox, '_deliver_one', AsyncMock(side_effect=delivery))
    await outbox.start(interval_seconds=300)
    try:
        await asyncio.wait_for(saved.wait(), 1)
        assert not delivered.is_set()
        page = (*initial, _point(12, '99'), _point(13, '101'), _point(14, '120'))
        for _ in range(3):
            await dispatch.apply(dispatch.snapshot(), page)
        with factory() as s:
            row = s.get(Recommendation, rid)
            assert row.open_size_percent == 50
            assert [e.event_type for e in sorted(row.events, key=lambda e: e.id)] == [
                'CREATED_PENDING', 'ACTIVATED', 'TP1_HIT', 'PARTIAL',
            ]
        assert not delivered.is_set()
    finally:
        release.set()
        await outbox.stop()
