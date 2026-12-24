"""In-process symbol-update bus: the same-process half of cg:symbol_update.

Creation and PriceStreamer run in the one Core process, so a symbol
event never needed a network hop; Redis Pub/Sub was only the transport.
When Redis answers it remains an additional transport (a second process
would still hear it), but delivery to the in-process PriceStreamer is
what the required native handoff actually proves. 2026-12-24 the
external Redis stopped: without this bus the required publish raised,
indexing reported failure and the native recommendation stayed shadow
even though the streamer was alive in the same process.

Listeners register (loop, async handler(action, symbol, market)).
publish() schedules the handler on each listener's loop from any
thread and returns how many listeners accepted it; a listener whose
loop is closed is dropped and not counted. Scheduling is not proof
the subscription executed, so a required handoff uses
publish_and_wait(): it awaits every handler's actual result (bounded
by a timeout) and surfaces a handler exception, an explicit False
result (Binance did not accept the subscription -- a socket send
alone is never acceptance; the PLAN-only bound is named in
price_streamer._spot_event), or a timeout as a failure instead of
reporting success on scheduling alone.
"""
import asyncio
import logging
import threading

log = logging.getLogger(__name__)

_lock = threading.Lock()
_listeners = []  # list[(loop, handler)]


def register(loop, handler) -> None:
    with _lock:
        if (loop, handler) not in _listeners:
            _listeners.append((loop, handler))


def unregister(handler) -> None:
    with _lock:
        # == not `is`: each attribute access makes a new bound-method object.
        _listeners[:] = [(loop, h) for loop, h in _listeners if h != handler]


def listener_count() -> int:
    # A listener whose loop is closed can never receive: prune it here too,
    # so the count never claims a dead streamer is still listening.
    with _lock:
        _listeners[:] = [(loop, h) for loop, h in _listeners if not loop.is_closed()]
        return len(_listeners)


def publish(action: str, symbol: str, market: str) -> int:
    """Schedule delivery to every live in-process listener; return count."""
    with _lock:
        listeners = list(_listeners)
    delivered = 0
    for loop, handler in listeners:
        if loop.is_closed():
            unregister(handler)
            continue
        try:
            asyncio.run_coroutine_threadsafe(handler(action, symbol, market), loop)
            delivered += 1
        except RuntimeError:
            unregister(handler)
    return delivered


async def publish_and_wait(action: str, symbol: str, market: str,
                           timeout: float = 10.0) -> int:
    """Deliver and await each handler's result; return listener count.

    Raises the handler's own exception, RuntimeError when a handler
    does not explicitly report the subscription accepted (only an
    exact True is an acknowledgement; False/None/anything else is
    not), or TimeoutError when a handler does not finish within
    ``timeout`` -- a required handoff must never call scheduling,
    or a silent handler, success.
    """
    with _lock:
        listeners = list(_listeners)
    futures = []
    for loop, handler in listeners:
        if loop.is_closed():
            unregister(handler)
            continue
        try:
            futures.append(asyncio.run_coroutine_threadsafe(
                handler(action, symbol, market), loop))
        except RuntimeError:
            unregister(handler)
    if not futures:
        return 0
    results = await asyncio.wait_for(
        asyncio.gather(*(asyncio.wrap_future(f) for f in futures),
                       return_exceptions=True),
        timeout=timeout)
    for result in results:
        if isinstance(result, BaseException):
            raise result
        if result is not True:
            raise RuntimeError(
                f"Symbol subscription not accepted for {symbol} ({market})")
    return len(futures)
