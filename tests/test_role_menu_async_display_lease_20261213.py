"""Socket-only PG, real async driver, fake Telegram results and one total deadline."""
import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from capitalguard.interfaces.telegram.shared_display_lease import DisplayOutcome as Outcome, dispatch_once, display_lock_key
from tests.test_pg_locking import engine, pytestmark  # noqa: F401


@pytest.mark.asyncio
async def test_same_backend_owns_lock_through_dispatch_and_releases_after(engine):
    pg = create_async_engine(engine.url.set(drivername='postgresql+psycopg'))
    try:
        async def fake(lease):
            before = await lease.scalar(text('select pg_backend_pid()'))
            await asyncio.sleep(0)
            assert before == await lease.scalar(text('select pg_backend_pid()'))
            async with pg.begin() as challenger:
                assert before != await challenger.scalar(text('select pg_backend_pid()'))
                assert await challenger.scalar(text('select pg_try_advisory_xact_lock(cast(:key as bigint))'), {'key':display_lock_key(777)}) is False
            return True
        assert (await dispatch_once(pg,777,fake,seconds=1)).outcome is Outcome.CONFIRMED
        async with pg.begin() as access:
            assert await access.scalar(text('select pg_try_advisory_xact_lock(cast(:key as bigint))'), {'key':display_lock_key(777)}) is True
    finally:
        await pg.dispose()


@pytest.mark.asyncio
async def test_lock_wait_times_out_without_starving_loop_or_sending(engine):
    pg = create_async_engine(engine.url.set(drivername='postgresql+psycopg'))
    try:
        with engine.begin() as holder:
            holder.execute(text('select pg_advisory_xact_lock(cast(:key as bigint))'), {'key':display_lock_key(777)})
            fake = AsyncMock()
            task = asyncio.create_task(dispatch_once(pg,777,fake,seconds=.2))
            await asyncio.sleep(.03)
            assert not task.done()
            assert (await asyncio.wait_for(task, timeout=1)).outcome is Outcome.NOT_STARTED
            fake.assert_not_awaited()
    finally:
        await pg.dispose()


@pytest.mark.asyncio
async def test_budget_not_reset_after_wait_and_uncertain_transport_is_not_retried(engine):
    pg = create_async_engine(engine.url.set(drivername='postgresql+psycopg'))
    calls = []
    try:
        async def slow(lease):
            calls.append('submitted')
            await asyncio.Event().wait()

        async with pg.connect() as blocker:
            transaction = await blocker.begin()
            await blocker.execute(text('select pg_advisory_xact_lock(cast(:key as bigint))'), {'key':display_lock_key(777)})
            loop = asyncio.get_running_loop()
            start = loop.time()
            work = asyncio.create_task(dispatch_once(pg,777,slow,seconds=.50))
            await asyncio.sleep(.30)
            await transaction.commit()
            result = await asyncio.wait_for(work, timeout=1)
            duration = loop.time() - start
        assert result.outcome is Outcome.UNKNOWN and calls == ['submitted']
        assert .45 <= duration < .74  # fresh .50 deadline after .30 wait would exceed this
        async with pg.begin() as after:
            assert await after.scalar(text('select pg_try_advisory_xact_lock(cast(:key as bigint))'), {'key':display_lock_key(777)}) is True
    finally:
        await pg.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('response', [None,False,RuntimeError('unconfirmed')])
async def test_unconfirmed_sink_response_is_not_a_retry_signal(engine,response):
    pg = create_async_engine(engine.url.set(drivername='postgresql+psycopg'))
    try:
        fake = AsyncMock(side_effect=response if isinstance(response,Exception) else None,return_value=response)
        assert (await dispatch_once(pg,777,fake,seconds=1)).outcome is Outcome.UNKNOWN
        fake.assert_awaited_once()
    finally:
        await pg.dispose()


@pytest.mark.asyncio
async def test_display_namespace_is_distinct_from_identity_and_meter(engine):
    from capitalguard.application.services.entitlement_service import EntitlementService
    from capitalguard.interfaces.telegram.shared_display_lease import DISPLAY_TARGET_LIMIT

    pg = create_async_engine(engine.url.set(drivername='postgresql+psycopg'))
    try:
        deps = {'meter':EntitlementService.METER_LOCK_NAMESPACE, 'uid':777,'key':display_lock_key(777)}
        async with pg.begin() as existing:
            await existing.execute(text("select pg_advisory_xact_lock(hashtext('capitalguard:USER_CODE:777'))"))
            await existing.execute(text('select pg_advisory_xact_lock(:meter,:uid)'), deps)
            async def in_display(connection):
                async with pg.begin() as third:
                    assert await third.scalar(text('select pg_try_advisory_xact_lock(cast(:key as bigint))'),deps) is False
                return True
            assert (await dispatch_once(pg,777,in_display,seconds=1)).outcome is Outcome.CONFIRMED
        assert display_lock_key(1) < -(2**31)
        assert display_lock_key(DISPLAY_TARGET_LIMIT-1) > -(2**63)
        assert display_lock_key(777) != display_lock_key(778)
    finally:
        await pg.dispose()
