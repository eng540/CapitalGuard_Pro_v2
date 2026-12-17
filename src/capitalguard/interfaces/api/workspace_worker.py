"""Bounded worker lanes for synchronous Core workspace units of work."""
from functools import partial, wraps
from inspect import signature

from anyio import CapacityLimiter, WouldBlock, move_on_after, to_thread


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


class WorkspaceReadBusy(RuntimeError):
    """The read could not start within the bounded admission policy."""


async def run_historical_outcome_db_read(http_request, read, /):
    """At most four admitted outcome calls and 250 ms waiting for a shared read slot."""
    state = http_request.app.state
    admission = getattr(state, "historical_outcome_db_admission", None)
    if admission is None:
        admission = CapacityLimiter(4)
        state.historical_outcome_db_admission = admission
    try:
        admission.acquire_nowait()
    except WouldBlock:
        raise WorkspaceReadBusy() from None
    try:
        # The common worker does not abandon an already running SQL thread on
        # cancellation. This budget applies only while waiting for a read slot.
        with move_on_after(0.25):
            return await run_workspace_db_read(http_request, read)
        raise WorkspaceReadBusy()
    finally:
        admission.release()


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
