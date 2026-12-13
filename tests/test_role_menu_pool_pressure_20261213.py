"""Test the connection budget and cancellation recovery, not a wiring change."""
import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from capitalguard.interfaces.telegram.shared_display_lease import DisplayOutcome as O, dispatch_once
from tests.test_pg_locking import engine, pytestmark  # noqa: F401


@pytest.mark.asyncio
async def test_pool_exhaustion_holds_without_bypass_and_recovers(engine):
    pg = create_async_engine(engine.url.set(drivername='postgresql+psycopg'),
                             pool_size=1, max_overflow=0, pool_timeout=2)
    fake = AsyncMock(return_value=True)
    try:
        async with pg.connect() as held:
            original = await held.scalar(text('select pg_backend_pid()'))
            loop = asyncio.get_running_loop()
            start = loop.time()
            outcome = await asyncio.wait_for(dispatch_once(pg,778,fake,seconds=.15),timeout=.85)
            assert outcome.outcome is O.NOT_STARTED and loop.time()-start < .85
            assert pg.pool.checkedout() == 1
            fake.assert_not_awaited()

        async def now(lease):
            assert await lease.scalar(text('select pg_backend_pid()')) == original
            assert pg.pool.checkedout() == 1
            return True
        assert (await dispatch_once(pg,778,now,seconds=.8)).outcome is O.CONFIRMED
        assert pg.pool.checkedout() == 0
    finally:
        await pg.dispose()


@pytest.mark.asyncio
async def test_two_slots_bound_contention_and_leave_capacity_for_other_target(engine):
    pg = create_async_engine(engine.url.set(drivername='postgresql+psycopg'),
                             pool_size=2, max_overflow=0, pool_timeout=2)
    held, release = asyncio.Event(), asyncio.Event()

    async def blocking_transport(lease):
        held.set()
        await release.wait()
        return True

    same, other = AsyncMock(return_value=True), AsyncMock(return_value=True)
    task = asyncio.create_task(dispatch_once(pg,777,blocking_transport,seconds=3))
    try:
        await asyncio.wait_for(held.wait(),timeout=1)
        assert (await dispatch_once(pg,778,other,seconds=.8)).outcome is O.CONFIRMED
        assert (await dispatch_once(pg,777,same,seconds=.15)).outcome is O.NOT_STARTED
        same.assert_not_awaited()
        assert pg.pool.checkedout() == 1
        release.set()
        assert (await task).outcome is O.CONFIRMED
        assert (await dispatch_once(pg,777,same,seconds=.8)).outcome is O.CONFIRMED
        same.assert_awaited_once()
        other.assert_awaited_once()
        assert pg.pool.checkedout() == 0
    finally:
        release.set()
        await asyncio.gather(task,return_exceptions=True)
        await pg.dispose()


@pytest.mark.asyncio
async def test_cancellation_after_fake_send_returns_capacity_without_retry(engine):
    pg = create_async_engine(engine.url.set(drivername='postgresql+psycopg'),
                             pool_size=1, max_overflow=0, pool_timeout=2)
    submitted = []

    async def slow(lease):
        submitted.append(await lease.scalar(text('select pg_backend_pid()')))
        await asyncio.Event().wait()

    try:
        assert (await dispatch_once(pg,777,slow,seconds=.2)).outcome is O.UNKNOWN
        assert len(submitted)==1 and pg.pool.checkedout()==0
        async def fresh(lease):
            assert await lease.scalar(text('select pg_backend_pid()')) == submitted[0]
            return True
        assert (await dispatch_once(pg,777,fresh,seconds=.8)).outcome is O.CONFIRMED
        assert len(submitted)==1 and pg.pool.checkedout()==0
    finally:
        await pg.dispose()
