"""Symbol-update delivery between creation and PriceStreamer.

Creation and PriceStreamer run in the same Core process (creation on the
FastAPI loop, the streamer on the AlertService background loop), so the
primary transport is an in-process bus: a thread-safe hand-off into the
streamer's own event loop queue. Redis Pub/Sub remains the fallback for
a listener in another process and is used only when no in-process
listener is registered, which also prevents duplicate delivery.

2026-12-24: the external Redis stopped answering and the required native
handoff (creation_service, required=True) could no longer prove a
listener, so native recommendations stayed unmonitored. With the
in-process bus the required handoff no longer depends on Redis while
the streamer is alive in this process; if neither transport proves a
listener, required delivery still raises exactly as before.
"""

import asyncio
import json
import logging
import os
import threading

log = logging.getLogger(__name__)

SYMBOL_UPDATE_CHANNEL = "cg:symbol_update"

_lock = threading.Lock()
_listeners: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = {}


def register_symbol_listener(queue: asyncio.Queue) -> int:
    """Register the streamer's queue; returns an opaque listener id."""
    loop = asyncio.get_running_loop()
    with _lock:
        listener_id = id(queue)
        _listeners[listener_id] = (loop, queue)
    log.info("symbol_events: in-process listener registered (%d total).", len(_listeners))
    return listener_id


def unregister_symbol_listener(listener_id: int | None) -> None:
    if listener_id is None:
        return
    with _lock:
        _listeners.pop(listener_id, None)


def _deliver_in_process(event: dict) -> int:
    """Hand the event to every live in-process listener; returns deliveries."""
    delivered = 0
    with _lock:
        listeners = list(_listeners.values())
    for loop, queue in listeners:
        if not loop.is_running():
            continue
        if queue.maxsize and queue.qsize() >= queue.maxsize:
            log.error("symbol_events: in-process queue full; event not delivered.")
            continue
        try:
            loop.call_soon_threadsafe(queue.put_nowait, event)
            delivered += 1
        except RuntimeError:
            continue
    return delivered


async def publish_symbol_event(
    asset: str, market: str, action: str = "ADD", *, required: bool = False
) -> None:
    """Deliver a symbol event; raise when required and no listener proves receipt."""
    event = {
        "action": action,
        "symbol": (asset or "").upper(),
        "market": market or "Futures",
    }
    if _deliver_in_process(event):
        return
    url = os.getenv("REDIS_URL")
    if not url:
        if required:
            raise RuntimeError("Native follow-up requires symbol notification transport")
        log.warning("symbol_events: no listener and no REDIS_URL; event not delivered.")
        return
    try:
        import redis.asyncio as aioredis

        client = aioredis.from_url(
            url, decode_responses=True,
            socket_connect_timeout=2, socket_timeout=2,
        )
        try:
            subscribers = await client.publish(SYMBOL_UPDATE_CHANNEL, json.dumps(event))
        finally:
            await client.aclose()
    except Exception:
        if required:
            raise
        log.warning("symbol_events: Redis publish failed and no in-process listener.")
        return
    if required and not subscribers:
        raise RuntimeError("No listener for native symbol follow-up")
    if not subscribers:
        log.warning("symbol_events: Redis publish reached no subscriber.")
