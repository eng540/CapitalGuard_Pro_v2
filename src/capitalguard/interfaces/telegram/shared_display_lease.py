"""Opt-in candidate for shared display dispatch. Not used by application wiring."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import Enum
import math

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError


# RMENU-01 reserves [-2**60 - (2**52 - 1), -2**60 - 1] in PostgreSQL's
# single-bigint advisory space. Identity uses sign-extended int32 hashtext;
# the entitlement meter uses PostgreSQL's separate two-int advisory space.
DISPLAY_LOCK_PREFIX = -(2**60)
DISPLAY_TARGET_LIMIT = 2**52


def display_lock_key(telegram_id):
    if type(telegram_id) is not int or not 0 < telegram_id < DISPLAY_TARGET_LIMIT:
        raise ValueError('Invalid display target')
    return DISPLAY_LOCK_PREFIX - telegram_id


class DisplayOutcome(str, Enum):
    CONFIRMED = 'CONFIRMED'
    NOT_STARTED = 'NOT_STARTED'
    UNKNOWN = 'UNKNOWN'


@dataclass(frozen=True)
class DisplayAttempt:
    outcome: DisplayOutcome


@asynccontextmanager
async def display_lease(engine, telegram_id, *, seconds):
    """Pin one backend and share a deadline across acquisition and work."""
    if (type(telegram_id) is not int or not 0 < telegram_id < DISPLAY_TARGET_LIMIT
            or type(seconds) not in (float, int) or not math.isfinite(seconds) or seconds <= 0
            or engine.dialect.name != 'postgresql'):
        raise ValueError('Valid PostgreSQL display lease parameters required')
    async with asyncio.timeout(seconds):
        async with engine.begin() as connection:
            # Negative bigint namespace, distinct from two-int advisory locks.
            await connection.execute(text('select pg_advisory_xact_lock(cast(:key as bigint))'),
                                     {'key': display_lock_key(telegram_id)})
            yield connection


async def dispatch_once(engine, telegram_id, send, *, seconds):
    """Bound acquisition and callback together. Never retry or turn UNKNOWN into success.

    `engine` is an explicitly supplied PostgreSQL AsyncEngine. Callback return
    True means confirmed, not merely attempted. No connection pool is created.
    """
    if (type(telegram_id) is not int or not 0 < telegram_id < DISPLAY_TARGET_LIMIT
            or type(seconds) not in (float, int) or not math.isfinite(seconds) or seconds <= 0
            or engine.dialect.name != 'postgresql'):
        return DisplayAttempt(DisplayOutcome.NOT_STARTED)
    started = False
    try:
        async with display_lease(engine, telegram_id, seconds=seconds) as connection:
            started = True
            confirmed = await send(connection)
    except (TimeoutError, SQLAlchemyError):
        return DisplayAttempt(DisplayOutcome.UNKNOWN if started else DisplayOutcome.NOT_STARTED)
    except Exception:
        if started:
            return DisplayAttempt(DisplayOutcome.UNKNOWN)
        raise
    return DisplayAttempt(DisplayOutcome.CONFIRMED if confirmed is True else DisplayOutcome.UNKNOWN)
