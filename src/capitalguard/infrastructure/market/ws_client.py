# File: src/capitalguard/infrastructure/market/ws_client.py
# Version: v4.0.0-UM-AGGTRADE (feed provenance fix)
#
# Feed provenance fix (bounded union candidate):
#   - Venue: Binance USDⓈ-M Futures WebSocket (fstream.binance.com/market/stream).
#     The previous BASE pointed at the SPOT stream while consumers labelled the
#     data "Futures" - a venue mislabel, not a latency issue.
#   - Stream: aggTrade point ticks (low == high == close == trade price) instead
#     of 1s klines, so intra-second extrema are not hidden by coalescing and
#     tick order is explicit (aggregate trade id `a` is monotonic per symbol).
#   - Integrity: per-symbol dedupe by `a`, gap detection (a > last+1), REST
#     backfill from the verified fapi aggTrades endpoint (fromId inclusive,
#     verified empirically), replay flagging, degraded state that never
#     silently resumes over an unfilled gap.
#   - `st` is treated as an optional extension: observed in the live payload
#     but not part of a documented UM contract, so the parser never requires
#     or branches on it.

import asyncio
import json
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Set

import websockets

from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

log = logging.getLogger(__name__)


class BinanceWSClient:
    """
    Persistent WebSocket client for Binance USDⓈ-M Futures aggTrade streams.
    Live SUBSCRIBE/UNSUBSCRIBE without dropping the connection.
    Emits dict payloads through the handler:
      tick:    {"symbol", "price", "venue_ts", "agg_id", "replay"}
      control: {"control": "degraded"|"resync_done"|"unsubscribed", "symbol"}
    """

    BASE = "wss://fstream.binance.com/market/stream"
    AGGTRADES_REST = "https://fapi.binance.com/fapi/v1/aggTrades"
    _BACKFILL_PAGE_LIMIT = 1000          # request size; the loop follows actual rows returned
    _BACKFILL_MAX_PAGES = 50             # absurd-gap guard: stay degraded beyond this
    _BACKFILL_RETRY_SECONDS = 10.0       # min delay between failed backfill attempts per symbol
    _REQUEST_TIMEOUT = 8.0

    def __init__(self, rest_get: Optional[Callable] = None):
        self.ws = None
        self.current_symbols: Set[str] = set()
        self.handler: Callable = None
        self._listen_task: Optional[asyncio.Task] = None
        self._running = False
        self._connected: bool = False

        # Per-symbol stream integrity state.
        self._last_agg_id: Dict[str, int] = {}
        self._degraded: Set[str] = set()
        self._resync_buffers: Dict[str, List[dict]] = {}
        self._backfill_tasks: Set[asyncio.Task] = set()
        self._backfill_running: Set[str] = set()
        self._backfill_not_before: Dict[str, float] = {}
        self._rejects: Dict[str, int] = {}

        # Optional hook, sync, called on every disconnect before reconnect.
        self.on_disconnect: Optional[Callable[[], None]] = None

        # Test hook: injectable REST getter async (symbol, from_id, limit) -> list[dict]
        self._rest_get = rest_get or self._http_get_agg_trades

    # ─────────────────────────────────────────────────────────────
    # Lifecycle
    # ─────────────────────────────────────────────────────────────

    async def start(self, handler: Callable[[dict], Any]) -> None:
        """Start the persistent background listener."""
        self.handler = handler
        self._running = True
        self._listen_task = asyncio.create_task(self._listen_loop())
        log.info("BinanceWSClient: background listener started.")

    async def stop(self) -> None:
        """Stop the connection and cancel every task this client owns."""
        self._running = False
        self._connected = False
        tasks = [self._listen_task] if self._listen_task else []
        tasks.extend(self._backfill_tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError as _exc:
                _log_swallowed(log, "ws_client:stop", _exc, level=logging.DEBUG)
            except Exception as _exc:
                _log_swallowed(log, "ws_client:stop", _exc, level=logging.DEBUG)
        self._listen_task = None
        self._backfill_tasks.clear()
        self._resync_buffers.clear()
        if self.ws:
            try:
                await self.ws.close()
            except Exception as _exc:
                _log_swallowed(log, "ws_client:stop_close", _exc, level=logging.WARNING)
            self.ws = None
        log.info("BinanceWSClient: stopped.")

    def is_degraded(self, symbol: str) -> bool:
        return symbol.upper() in self._degraded

    # ─────────────────────────────────────────────────────────────
    # Subscriptions
    # ─────────────────────────────────────────────────────────────

    async def update_subscriptions(self, new_symbols_list: List[str]) -> None:
        """Diff and apply live SUBSCRIBE/UNSUBSCRIBE without reconnecting."""
        new_symbols = {s.lower() for s in new_symbols_list}

        removed = self.current_symbols - new_symbols
        for sym in removed:
            self._clear_symbol_state(sym)
            await self._emit({"control": "unsubscribed", "symbol": sym.upper()})

        if not self.ws or not self._connected:
            # Not connected yet: symbols are applied on connect.
            self.current_symbols = new_symbols
            log.debug(
                "BinanceWSClient: not connected yet — queued %d symbols.",
                len(self.current_symbols),
            )
            return

        to_add = new_symbols - self.current_symbols
        to_remove = self.current_symbols - new_symbols

        if to_add:
            try:
                await self.ws.send(json.dumps({
                    "method": "SUBSCRIBE",
                    "params": [f"{s}@aggTrade" for s in sorted(to_add)],
                    "id": 1,
                }))
            except Exception as e:
                log.warning("SUBSCRIBE send failed (%s)", type(e).__name__)

        if to_remove:
            try:
                await self.ws.send(json.dumps({
                    "method": "UNSUBSCRIBE",
                    "params": [f"{s}@aggTrade" for s in sorted(to_remove)],
                    "id": 2,
                }))
            except Exception as e:
                log.warning("UNSUBSCRIBE send failed (%s)", type(e).__name__)

        self.current_symbols = new_symbols

    def _clear_symbol_state(self, symbol_lower: str) -> None:
        key = symbol_lower.upper()
        self._last_agg_id.pop(key, None)
        self._degraded.discard(key)
        self._resync_buffers.pop(key, None)
        self._backfill_not_before.pop(key, None)
        self._rejects.pop(key, None)

    # ─────────────────────────────────────────────────────────────
    # Main loop
    # ─────────────────────────────────────────────────────────────

    async def _listen_loop(self) -> None:
        """Persistent listen loop with automatic reconnect and gap backfill."""
        while self._running:
            try:
                log.info("BinanceWSClient: connecting to Binance UM Futures WS...")
                async with websockets.connect(
                    self.BASE,
                    ping_interval=20,
                    ping_timeout=20,
                ) as ws:
                    self.ws = ws
                    self._connected = True
                    log.info("BinanceWSClient: connected (UM Futures aggTrade).")

                    if self.current_symbols:
                        await self.update_subscriptions(list(self.current_symbols))

                    # Reconnect: any symbol with a known last agg id has a gap
                    # window. Start a resync (backfill + buffered live replay).
                    for sym in list(self.current_symbols):
                        key = sym.upper()
                        if key in self._last_agg_id:
                            self._start_resync(key)

                    while self._running:
                        try:
                            message = await ws.recv()
                        except websockets.exceptions.ConnectionClosed:
                            raise  # handled by the outer except

                        try:
                            data = json.loads(message)
                        except (json.JSONDecodeError, TypeError) as _exc:
                            _log_swallowed(log, "ws_client:parse", _exc, level=logging.DEBUG)
                            continue

                        if "result" in data and "id" in data:
                            continue  # SUBSCRIBE/UNSUBSCRIBE confirmation

                        tick = self._parse_agg_trade(data.get("data", {}))
                        if tick is None:
                            continue
                        await self._route_tick(tick)

            except websockets.exceptions.ConnectionClosed as e:
                log.warning("BinanceWSClient: connection dropped (%s). Reconnecting in 5s...", type(e).__name__)
            except asyncio.CancelledError:
                log.info("BinanceWSClient: listen loop cancelled.")
                break
            except Exception as e:
                log.error("BinanceWSClient: unexpected error (%s). Restarting in 5s...", type(e).__name__)
            finally:
                self._connected = False
                self.ws = None
                if self.on_disconnect:
                    try:
                        self.on_disconnect()
                    except Exception as _exc:
                        _log_swallowed(log, "ws_client:on_disconnect", _exc, level=logging.WARNING)

            if self._running:
                await asyncio.sleep(5)

    # ─────────────────────────────────────────────────────────────
    # Parsing (aggTrade)
    # ─────────────────────────────────────────────────────────────

    def _parse_agg_trade(self, payload: dict) -> Optional[dict]:
        """
        Validate an aggTrade payload. Required: e == "aggTrade", s, p, T, a.
        `st` and other extension fields are tolerated but never required.
        Rejects are counted per symbol and logged once per symbol.
        Returns a normalized tick dict or None.
        """
        if not isinstance(payload, dict):
            return None
        symbol = str(payload.get("s") or "").upper()
        reason = None
        if payload.get("e") != "aggTrade":
            reason = "event_type"
        elif not symbol:
            reason = "symbol"
        elif payload.get("a") is None or payload.get("T") is None:
            reason = "id_or_time"
        else:
            try:
                price = float(payload.get("p"))
                if price <= 0:
                    reason = "price"
                else:
                    return {
                        "symbol": symbol,
                        "price": price,
                        "venue_ts": int(payload["T"]),
                        "agg_id": int(payload["a"]),
                    }
            except (TypeError, ValueError):
                reason = "price"
        count = self._rejects.get(symbol or "?", 0) + 1
        self._rejects[symbol or "?"] = count
        if count == 1:
            log.warning(
                "BinanceWSClient: rejecting malformed aggTrade payloads for %s (reason=%s). Further rejects counted silently.",
                symbol or "?", reason,
            )
        return None

    # ─────────────────────────────────────────────────────────────
    # Integrity routing: dedupe, gap detection, resync
    # ─────────────────────────────────────────────────────────────

    async def _route_tick(self, tick: dict) -> None:
        symbol = tick["symbol"]
        if symbol in self._resync_buffers:
            self._resync_buffers[symbol].append(tick)
            return
        last = self._last_agg_id.get(symbol)
        agg_id = tick["agg_id"]
        if last is not None:
            if agg_id <= last:
                return  # duplicate or out-of-order: dropped, never evaluated twice
            if agg_id > last + 1:
                # Live-stream gap: buffer this tick and resync from last+1.
                self._start_resync(symbol)
                self._resync_buffers[symbol].append(tick)
                return
        self._last_agg_id[symbol] = agg_id
        await self._emit({
            "symbol": symbol,
            "price": tick["price"],
            "venue_ts": tick["venue_ts"],
            "agg_id": agg_id,
            "replay": False,
        })

    def _start_resync(self, symbol: str) -> None:
        """Enter resync state for a symbol and launch a bounded backfill task."""
        self._resync_buffers.setdefault(symbol, [])
        if symbol in self._backfill_running:
            return  # a backfill task is already in flight for this symbol
        now = time.monotonic()
        delay = self._backfill_not_before.get(symbol, 0.0) - now
        if delay > 0:
            # Backoff after a failed attempt; ticks keep buffering until the retry.
            asyncio.get_running_loop().call_later(delay, self._start_resync, symbol)
            return
        if symbol not in self._degraded:
            self._degraded.add(symbol)
            log.warning("BinanceWSClient: %s degraded — gap detected, starting backfill.", symbol)
        task = asyncio.ensure_future(self._backfill_symbol(symbol))
        self._backfill_running.add(symbol)
        self._backfill_tasks.add(task)
        task.add_done_callback(self._backfill_tasks.discard)

    async def _backfill_symbol(self, symbol: str) -> None:
        """
        Fill the gap [last+1 .. head] via fapi aggTrades (fromId inclusive),
        then flush buffered live ticks in order and clear the degraded flag.
        On any failure the symbol stays degraded; a later gap detection
        retries after the backoff window.
        """
        try:
            # Degraded control first: it must reach the consumer ahead of the
            # replay ticks that follow (single queue, FIFO order).
            await self._emit({"control": "degraded", "symbol": symbol})
            pages = 0
            while True:
                last = self._last_agg_id.get(symbol)
                if last is None:
                    break  # state cleared (unsubscribed) — abort quietly
                rows = await self._rest_get(symbol, last + 1, self._BACKFILL_PAGE_LIMIT)
                pages += 1
                for row in rows:
                    last = self._last_agg_id.get(symbol)
                    if last is None:
                        break  # state cleared mid-backfill (unsubscribed)
                    agg_id = int(row["a"])
                    if agg_id <= last:
                        continue
                    self._last_agg_id[symbol] = agg_id
                    await self._emit({
                        "symbol": symbol,
                        "price": float(row["p"]),
                        "venue_ts": int(row["T"]),
                        "agg_id": agg_id,
                        "replay": True,
                    })
                if len(rows) < self._BACKFILL_PAGE_LIMIT:
                    break  # caught up to the head
                if pages >= self._BACKFILL_MAX_PAGES:
                    raise RuntimeError("backfill page guard exceeded")

            # Flush live ticks buffered during the backfill, in arrival order.
            buffered = self._resync_buffers.pop(symbol, [])
            for tick in buffered:
                last = self._last_agg_id.get(symbol)
                if last is None:
                    break  # state cleared mid-flush (unsubscribed)
                agg_id = tick["agg_id"]
                if agg_id <= last:
                    continue
                self._last_agg_id[symbol] = agg_id
                await self._emit({
                    "symbol": symbol,
                    "price": tick["price"],
                    "venue_ts": tick["venue_ts"],
                    "agg_id": agg_id,
                    "replay": True,  # streamed while degraded: snapshot-bounded
                })
            self._degraded.discard(symbol)
            await self._emit({"control": "resync_done", "symbol": symbol})
            log.info("BinanceWSClient: %s resync complete.", symbol)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._resync_buffers.pop(symbol, None)
            self._backfill_not_before[symbol] = time.monotonic() + self._BACKFILL_RETRY_SECONDS
            log.warning(
                "BinanceWSClient: backfill for %s failed (%s); symbol stays degraded.",
                symbol, type(e).__name__,
            )
        finally:
            self._backfill_running.discard(symbol)

    async def _emit(self, payload: dict) -> None:
        if self.handler:
            await self.handler(payload)

    # ─────────────────────────────────────────────────────────────
    # REST backfill transport (fapi aggTrades; public market data)
    # ─────────────────────────────────────────────────────────────

    async def _http_get_agg_trades(self, symbol: str, from_id: int, limit: int) -> List[dict]:
        import httpx  # local import: keeps the module importable without httpx in minimal envs

        url = (
            f"{self.AGGTRADES_REST}?symbol={symbol}"
            f"&fromId={from_id}&limit={limit}"
        )
        async with httpx.AsyncClient(timeout=self._REQUEST_TIMEOUT) as client:
            response = await client.get(url)
            response.raise_for_status()
            rows = response.json()
        if not isinstance(rows, list):
            raise RuntimeError("unexpected aggTrades response shape")
        return rows
