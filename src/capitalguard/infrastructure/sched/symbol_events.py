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
loop is closed is dropped and not counted.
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
    with _lock:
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
