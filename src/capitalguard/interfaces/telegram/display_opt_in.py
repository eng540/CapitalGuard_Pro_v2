"""Private display adapter contract. No environment lookup or runtime installation."""
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Callable

from .shared_display_lease import display_lease


class DisplayUnavailable(RuntimeError):
    """An enabled scope is held without any local-lock fallback."""


@dataclass(frozen=True)
class DisplayOptIn:
    enabled: bool = False
    engine: Any = None
    generation: int | None = None
    read_generation: Callable | None = None  # authoritative reader supplied by owner; no fixture default
    seconds: float = 3.0


def display_order_for(config, local_order):
    """Use one adapter for refresh, clear, text cancellation and private slash sync.

    Disabled preserves the current path. Enabled requires a generation source
    read on the pinned lease, and never falls back to unordered/local dispatch.
    """
    if config.enabled is False:
        return local_order

    @asynccontextmanager
    async def ordered(uid):
        if (config.enabled is not True or config.engine is None
                or type(config.generation) is not int or config.generation < 1
                or not callable(config.read_generation)):
            raise DisplayUnavailable('Display prerequisites missing')
        async with display_lease(config.engine, uid, seconds=config.seconds) as connection:
            if (await connection.get_isolation_level()).upper() != 'READ COMMITTED':
                raise DisplayUnavailable('Display isolation unsupported')
            admitted = await config.read_generation(connection, uid)
            if type(admitted) is not int or admitted != config.generation:
                raise DisplayUnavailable('Display generation unavailable or changed')
            yield connection

    return ordered
