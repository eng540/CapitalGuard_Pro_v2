"""Opt-in candidate for shared display dispatch. Not used by application wiring."""
import asyncio
from dataclasses import dataclass
from enum import Enum
import math

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError


class DisplayOutcome(str, Enum):
    CONFIRMED = 'CONFIRMED'
    NOT_STARTED = 'NOT_STARTED'
    UNKNOWN = 'UNKNOWN'


@dataclass(frozen=True)
class DisplayAttempt:
    outcome: DisplayOutcome


async def dispatch_once(engine, telegram_id, send, *, seconds):
    """Bound acquisition and callback together. Never retry or turn UNKNOWN into success.

    `engine` is an explicitly supplied PostgreSQL AsyncEngine. Callback return
    True means confirmed, not merely attempted. No connection pool is created.
    """
    if (type(telegram_id) is not int or not 0 < telegram_id < 2**62
            or type(seconds) not in (float, int) or not math.isfinite(seconds) or seconds <= 0
            or engine.dialect.name != 'postgresql'):
        return DisplayAttempt(DisplayOutcome.NOT_STARTED)
    started = False
    try:
        async with asyncio.timeout(seconds):
            async with engine.begin() as connection:
                # Negative bigint namespace for this candidate; distinct from the
                # application's existing two-int advisory namespace.
                await connection.execute(text('select pg_advisory_xact_lock(cast(:key as bigint))'),
                                         {'key': -telegram_id})
                started = True
                confirmed = await send(connection)
    except (TimeoutError, SQLAlchemyError):
        return DisplayAttempt(DisplayOutcome.UNKNOWN if started else DisplayOutcome.NOT_STARTED)
    except Exception:
        if started:
            return DisplayAttempt(DisplayOutcome.UNKNOWN)
        raise
    return DisplayAttempt(DisplayOutcome.CONFIRMED if confirmed is True else DisplayOutcome.UNKNOWN)
