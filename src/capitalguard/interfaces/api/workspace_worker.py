"""Bounded worker lanes for synchronous Core workspace units of work."""
from functools import partial, wraps
from inspect import signature

from anyio import CapacityLimiter, to_thread


async def _run(http_request, callback, args, kwargs, lane, capacity):
    state = getattr(getattr(http_request, "app", None), "state", None)
    call = partial(callback, *args, **kwargs)
    if state is None:
        return await to_thread.run_sync(call)
    limiter = getattr(state, lane, None)
    if limiter is None:
        limiter = CapacityLimiter(capacity)
        setattr(state, lane, limiter)
    return await to_thread.run_sync(call, limiter=limiter)


async def run_workspace_db_read(http_request, read, /, *args, **kwargs):
    """Isolate a complete read from ASGI and the default health worker lane."""
    return await _run(http_request, read, args, kwargs, "workspace_db_read_limiter", 4)


async def _run_workspace_db_command(http_request, command, /, *args, **kwargs):
    # These previously ran serially on the loop (no await). Keep that sequence
    # while letting the loop serve other requests. Transactions never cross threads.
    return await _run(http_request, command, args, kwargs, "workspace_db_command_limiter", 1)


def _isolate(callback, runner):
    parameters = signature(callback)
    if "request" not in parameters.parameters:
        raise TypeError(f"{callback.__name__} must declare FastAPI Request for workspace isolation")

    @wraps(callback)
    async def isolated(*args, **kwargs):
        request = kwargs.get("request")
        if request is None:
            request = parameters.bind(*args, **kwargs).arguments["request"]
        return await runner(request, callback, *args, **kwargs)

    return isolated


def workspace_db_read(read):
    return _isolate(read, run_workspace_db_read)


def workspace_db_command(command):
    return _isolate(command, _run_workspace_db_command)
