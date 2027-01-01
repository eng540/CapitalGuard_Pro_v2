"""Credential-free native Spot transport. Receipt is not execution authority."""
import asyncio
from collections import deque
from contextvars import ContextVar
from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
import threading
from secrets import token_hex
import time

import httpx
import websockets
from sqlalchemy.exc import SQLAlchemyError

from capitalguard.application.services.native_stage_b_spot_source import BoundedSpotEvidenceSource
from capitalguard.application.services.native_stage_b_recovery import StageBSeries
from capitalguard.application.services.native_stage_b_spot_sequence import verified_sequence_points
from capitalguard.application.services.native_stage_b_spot_trace import _ACTIVE, Coverage, ProbeTrace, Receipt, effect_timing_ns, note
from capitalguard.infrastructure.market.card_quotes import CARD_QUOTE_MAX_AGE, CardObservedQuote
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed


WS = 'wss://data-stream.binance.vision/ws/btcusdt@trade?timeUnit=MICROSECOND'
REST = 'https://data-api.binance.vision/api/v3/trades'
_MAX_PAYLOAD = 262144
_OBSERVATION_SECONDS = 12
_EXTENSION_READ_SECONDS = 2
# Continuous reader: capture and the claim/writer are independent. The stream
# is never opened inside a gate claim, and no probe, reservation or writer
# state can pause it.
_STREAM_STALL_SECONDS = 30
_RECONNECT_SECONDS = 1.0
_WORKER_RESTART_MIN_SECONDS = 1.0
_WORKER_RESTART_MAX_SECONDS = 30.0
_WORKER_STABLE_SECONDS = 60.0
_VERIFY_INTERVAL_SECONDS = 10.0
_TRANSPORT_VERIFICATION_MAX_AGE_SECONDS = 180
# /ready must never wait on the acceptance-order DB aggregation: it is
# an informational diagnostic, refreshed in the background at most this
# often (live 2027-01-01: the uncached query made every /ready pay
# 100-750ms server-side, and under pool contention its wait reached the
# 10s pool timeout behind a 502). Failure still reads False, and so does
# an expired cached verdict: a stale True is never reported as verified
# while its refresh is pending or hung (reviewer 20288) -- the detailed
# face names the stale/unknown state and the verdict's age instead.
# A False verdict (including a read failure, named "read-error", never
# "fresh") is cached only briefly: it means "not yet", and caching it
# for the full window hid a marker committed seconds later for up to
# 30s (CI PostgreSQL Stage B, 2027-01-01). Only a confirmed
# acceptance-order marker commit through this owner expires a fresh
# False at once (reviewer 20335/20336): apply returns True solely for
# that settlement, so swallowed SQL errors, failed commits, no-op
# applies and fence-only binds never expire False/read-error and never
# re-run the aggregation under pressure. A fresh True is never expired
# by new evidence, so it cannot flicker fail-closed.
_ACCEPTANCE_ORDER_CACHE_SECONDS = 30.0
_ACCEPTANCE_ORDER_FALSE_CACHE_SECONDS = 5.0
_WRITER_RENEW_SECONDS = 5.0
_GATE_RETRY_SECONDS = 2.0
_ACCEPTANCE_DISCOVERY_SECONDS = 2.0
_MAX_ARMED_ACCEPTANCES = 128
_WRITER_IDLE_SECONDS = 5.0
_SPOOL_MAX_ROWS = 20000
_MAX_GAP_RECORDS = 64
# The venue's recent-trades page accepts at most 1000 rows and offers no
# from-id paging on this endpoint, so gap recovery uses the widest page the
# platform itself allows; corroboration keeps the bounded 500-row page.
_GAP_RECOVERY_PAGE_ROWS = 1000
# Reserve part of the existing observation deadline to hand a proven prefix
# to the bounded writer; this does not extend the probe or the provider hold.
_EXTENSION_WRITE_RESERVE_SECONDS = 2
_PROBE_CLAIM = ContextVar("native_spot_probe_claim", default=None)
_log = logging.getLogger("uvicorn.error.capitalguard.native_spot")


class _WriterSettlementUnconfirmed(RuntimeError):
    """The owner must wait out its token instead of restarting a writer blindly."""


class LiveSpotEvidenceOwner:
    """Observe native source coverage on BTCUSDT; do not release an unproved cut.

    Public connection only, with an optional adapter to the existing paper
    Lifecycle writer. A healthy probe alone never authorizes recovery, and this
    owner does not call order APIs or publish recommendations.
    """

    def __init__(self, gate, on_verified_page=None):
        self._gate = gate
        self._on_verified_page = on_verified_page
        self._generation = 0
        self._checks = (0, 0, False, None)
        self._retry_not_before = 0.0
        self._closing = False
        self._last_probe_log_outcome = None
        self._deferred_finish = None
        # Log correlation only: not a user, provider, persisted claim or record ID.
        try:
            self._probe_log_epoch = token_hex(8)
        except Exception:
            # Without an opaque epoch, omit the new logs rather than block the owner.
            self._probe_log_epoch = None
        self._probe_log_sequence = 0

        # Continuous reader state (capture task owns the spool on this loop).
        self._spool = deque()               # normalized rows in venue id order
        self._receipt_by_sequence = {}      # bounded with the spool and pending WS rows
        self._last_live_id = None           # highest venue id ever accepted
        self._card_live_tick = None         # only the current validated socket, never REST/replay
        self._card_verified_generation = None
        self._spool_gaps = deque(maxlen=_MAX_GAP_RECORDS)  # (after_id, before_id), ordered
        self._declared_gap_count = 0        # gaps actually rebased past, not held conflicts
        self._segment_floor_id = None       # first id of the current segment after a rebase
        self._verified_pending = None       # latest corroborated page, supersedes older ones
        self._page_event = asyncio.Event()
        self._writer_safe_to_finish = False
        self._capture_qualified = False
        self._continuous_live_rows = 0
        self._writer_trace = None
        self._writer_claim = None
        self._pending_live = {}
        self._gap_event = asyncio.Event()
        self._capture_overflow = False
        self._capture_hold_reason = None
        self._capture_rows_evicted = 0
        self._writer_status = "idle"
        self._writer_restarts = 0
        self._effect_timing_log_failures = 0
        self._acceptance_live_event = asyncio.Event()
        self._acceptance_live_row = None
        self._armed_acceptances = {}
        self._armed_horizons = {}           # highest sequence known at arm time, pending included
        self._acceptance_work = asyncio.Event()
        self._acceptance_executor = None
        self._observer_restarts = dict.fromkeys(('capture', 'audit', 'gap-recovery', 'acceptance-bind', 'acceptance-discovery'), 0)
        self._acceptance_order_cache = (False, None, 'unknown')
        self._acceptance_order_refreshing = False
        self._acceptance_order_lock = threading.Lock()
        self._stream_retry_not_before = 0.0

    def close_admission(self):
        self._closing = True
        if self._on_verified_page is not None:
            self._on_verified_page.close_admission()

    async def drain(self):
        if self._acceptance_executor is not None:
            await asyncio.wait((self._acceptance_executor,))
        if self._on_verified_page is not None:
            await self._on_verified_page.drain()
        # Graceful shutdown only: the writer loop is stopped and the dispatch
        # writer settled, so the held claim is no longer ambiguous. Releasing
        # it here keeps a routine redeploy from freezing admission for the full
        # observation hold; a crash still recovers through the short writer lease.
        claim = self._writer_claim
        dispatch = self._on_verified_page
        # If cancellation interrupted only the shielded await, drain has now
        # waited for the exact executor; examine its trace before any finish.
        settled = (self._writer_safe_to_finish or (
            self._writer_trace is not None and self._writer_trace.write_settled()
            and dispatch is not None and dispatch.writer_settled()))
        if claim is not None and settled:
            self._writer_claim = None
            try:
                await asyncio.to_thread(self._gate.release_writer, claim)
            except Exception as exc:
                _log_swallowed(_log, 'native_stage_b_spot_live:drain_finish', exc, level=logging.WARNING)

    async def recover(self, item_id, revision):
        # The provider contract has no ordering witness at the durable acceptance
        # boundary. Even a healthy probe cannot authorize a recommendation cut.
        return None

    def _ensure_acceptance_order_cache(self):
        if not hasattr(self, '_acceptance_order_lock'):
            self._acceptance_order_cache = (False, None, 'unknown')
            self._acceptance_order_refreshing = False
            self._acceptance_order_lock = threading.Lock()

    def _refresh_acceptance_order(self, reader):
        try:
            value, state = bool(reader()), 'fresh'
        except Exception:
            # Fail-closed False, but named for what it is: the read
            # failed, no verdict was verified (reviewer note on
            # dc787bc0 -- never label this "fresh").
            value, state = False, 'read-error'
        with self._acceptance_order_lock:
            self._acceptance_order_cache = (value, time.monotonic(), state)
            self._acceptance_order_refreshing = False

    def _note_acceptance_evidence_committed(self):
        """Expire a fresh False after a confirmed marker commit only.

        Callers invoke this solely when apply confirmed that a new or
        changed acceptance-order marker committed (its write scope
        exited normally) -- never after an unconditional apply, whose
        swallowed SQLAlchemyError, failed commit or no-op return would
        otherwise expire False/read-error and re-run the aggregation
        under pressure (reviewer 20335/20336). A False cached just
        before that marker must not hide it until its window ends. A
        fresh True is left alone (expiring it would flicker verified
        to fail-closed), and an unknown/stale cache is left to the
        refresh already due -- its landing False is bounded by the
        short False window.
        """
        self._ensure_acceptance_order_cache()
        with self._acceptance_order_lock:
            value, at, _state = self._acceptance_order_cache
            if not value and at is not None and \
                    time.monotonic() - at <= \
                    _ACCEPTANCE_ORDER_FALSE_CACHE_SECONDS:
                self._acceptance_order_cache = (False, None, 'unknown')

    def _acceptance_order_snapshot(self):
        """(verified, state, age_seconds); never blocks the caller.

        Fail-closed (reviewer 20288): only a fresh cached verdict may
        read verified. A stale (or never-filled) cache starts one
        background refresh and meanwhile reports False with its state
        named -- "stale" with the expired verdict's age, "unknown"
        before the first refresh lands, "unavailable" with no reader
        -- so a hung refresh or a DB that has since turned False can
        never keep displaying the old True as ready. A read failure
        lands as False named "read-error" (never "fresh"), and a
        False verdict expires after the short False window so a
        marker committed meanwhile is seen within seconds.
        """
        dispatch = getattr(self, '_on_verified_page', None)
        reader = getattr(dispatch, 'acceptance_order_verified_any', None)
        if reader is None:
            return False, 'unavailable', None
        self._ensure_acceptance_order_cache()
        with self._acceptance_order_lock:
            value, at, state = self._acceptance_order_cache
            now = time.monotonic()
            age = None if at is None else now - at
            window = _ACCEPTANCE_ORDER_CACHE_SECONDS if value else \
                _ACCEPTANCE_ORDER_FALSE_CACHE_SECONDS
            stale = age is None or age > window
            if stale and not self._acceptance_order_refreshing:
                self._acceptance_order_refreshing = True
                try:
                    threading.Thread(
                        target=self._refresh_acceptance_order,
                        args=(reader,),
                        name='acceptance-order-diagnostics',
                        daemon=True).start()
                except Exception:
                    # No refresh is running; the next call may retry.
                    # This call still reports fail-closed below.
                    self._acceptance_order_refreshing = False
            if age is None:
                return False, 'unknown', None
            if stale:
                return False, 'stale', round(age, 1)
            return bool(value), state, round(age, 1)

    def diagnostics(self):
        attempts, successes, ok, last_success = self._checks
        # Aggregated from durable per-case markers committed by the fenced recovery writer
        # (never a provider-witness claim and never a constant). Any read failure stays False,
        # and an expired verdict reports fail-closed with its state and age (reviewer 20288).
        (acceptance_order, acceptance_order_state,
         acceptance_order_age) = self._acceptance_order_snapshot()
        return {
            'native_spot_source': 'binance-spot-individual-trade',
            'native_spot_probe_attempts': attempts,
            'native_spot_probe_matches': successes,
            'native_spot_transport_verified': ok and last_success is not None and time.monotonic() - last_success < _TRANSPORT_VERIFICATION_MAX_AGE_SECONDS,
            'native_spot_acceptance_order_verified': acceptance_order,
            'native_spot_acceptance_order_state': acceptance_order_state,
            'native_spot_acceptance_order_age_seconds': acceptance_order_age,
            'native_spot_capture_rows_retained': len(self._spool),
            'native_spot_capture_unrecovered_gaps': int(bool(self._pending_live) or self._capture_overflow),
            'native_spot_capture_declared_gaps': self._declared_gap_count,
            'native_spot_capture_hold_reason': self._capture_hold_reason,
            'native_spot_capture_rows_waiting_for_gap': len(self._pending_live),
            'native_spot_capture_rows_evicted': self._capture_rows_evicted,
            'native_spot_capture_retention_floor': self._spool[0]['id'] if self._spool else None,
            'native_spot_writer_status': self._writer_status,
            'native_spot_writer_restarts': self._writer_restarts,
            'native_spot_observer_restarts': self._observer_restarts.copy(),
            'native_spot_capture_last_live_age_seconds': (
                round(time.monotonic() - self._last_live_at, 1)
                if getattr(self, '_last_live_at', None) is not None else None),
        }

    def live_card_quote(self, symbol):
        """Read one ephemeral display snapshot; never an activation or order input."""
        tick = self._card_live_tick
        _, _, verified, last_success = self._checks
        if (symbol != 'BTCUSDT' or tick is None or self._closing or self._pending_live
                or self._capture_overflow or not verified or last_success is None
                or time.monotonic() - last_success >= _TRANSPORT_VERIFICATION_MAX_AGE_SECONDS):
            return None
        generation, _, micros, raw_price = tick
        if generation != self._generation or generation != self._card_verified_generation:
            return None
        observed = datetime.fromtimestamp(micros / 1_000_000, timezone.utc)
        age = (datetime.now(timezone.utc) - observed).total_seconds()
        if not 0 <= age < CARD_QUOTE_MAX_AGE:
            return None
        return CardObservedQuote(symbol, 'Spot', 'BINANCE_WS', Decimal(raw_price), observed)

    def _back_off(self, headers, *, stream=False):
        # Duplicate, missing or invalid guidance is not permission to retry.
        try:
            retry = headers.get('Retry-After', '')
        except (LookupError, ValueError):
            retry = ''
        delay = int(retry) if retry.isascii() and retry.isdecimal() and len(retry) <= 10 else float('inf')
        field = "_stream_retry_not_before" if stream else "_retry_not_before"
        setattr(self, field, time.monotonic() + max(60, delay))
        return None if delay == float('inf') else max(60, delay)

    async def _observe(self, client, eligible=None):
        self._generation += 1
        source = BoundedSpotEvidenceSource('BTCUSDT', self._generation)
        async with websockets.connect(WS, open_timeout=5, close_timeout=1, max_size=4096, max_queue=16) as ws:
            for _ in range(2):
                payload = json.loads(await ws.recv())
                if not source.observe_stream_trade(payload, generation=self._generation, time_unit='us'):
                    note(Receipt.WS_REJECTED)
                    return False
            observed = source.freeze_horizon()
            if observed is None or len(observed[1]) < 2:
                note(Receipt.WS_ANCHOR_INCOMPLETE)
                return False
            async with client.stream('GET', REST, params={'symbol': 'BTCUSDT', 'limit': source.MAX_PAGE_ROWS},
                                     headers={'X-MBX-TIME-UNIT': 'MICROSECOND'}) as response:
                if response.status_code in (418, 429):
                    raise httpx.HTTPStatusError('Provider throttle', request=response.request, response=response)
                response.raise_for_status()
                raw = bytearray()
                async for chunk in response.aiter_bytes(8192):
                    if len(raw) + len(chunk) > _MAX_PAYLOAD:
                        note(Receipt.REST_REJECTED)
                        return False
                    raw.extend(chunk)
            checked = source.verify_frozen_page(observed, json.loads(raw))
            if checked is None or not all(checked[1][0]['id'] <= seq <= checked[0] for seq in observed[1]):
                note(Receipt.WS_REST_UNVERIFIED)
                return False
            note(Receipt.VERIFIED)
            trace = _ACTIVE.get()
            if trace is not None:
                trace.mark_verified_socket(ws)
            if eligible:
                points = verified_sequence_points('BTCUSDT', checked)
                if points:
                    await self._apply_verified(eligible, points)
                    await self._continue_verified_stream(ws, source, eligible, points)
                else:
                    note(Coverage.POINTS_UNAVAILABLE)
            return checked

    async def _apply_verified(self, eligible, points):
        claim = _PROBE_CLAIM.get()
        if claim is None:
            confirmed_marker = await self._on_verified_page.apply(eligible, points)
        else:
            confirmed_marker = await self._on_verified_page.apply(eligible, points, claim=claim)
        if confirmed_marker:
            self._note_acceptance_evidence_committed()

    async def _continue_verified_stream(self, ws, source, eligible, points):
        # Stay on the same WS already corroborated by REST. Never use the
        # discarded REST tail or turn an ID gap into a new acceptance cut.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _EXTENSION_READ_SECONDS
        trace = _ACTIVE.get()
        if trace is not None and trace.observation_deadline is not None:
            deadline = min(deadline, trace.observation_deadline - _EXTENSION_WRITE_RESERVE_SECONDS)
        rows = []
        for _ in range(source.MAX_PAGE_ROWS):
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                packet = await asyncio.wait_for(ws.recv(), timeout=remaining)
            except TimeoutError:
                break
            payload = json.loads(packet)
            expected = points[-1].sequence + len(rows) + 1
            if (not isinstance(payload, dict) or payload.get('t') != expected
                    or not source.observe_stream_trade(payload, generation=self._generation, time_unit='us')):
                note(Coverage.EXTENSION_REJECTED)
                return
            rows.append(source.freeze_horizon()[0])
        if rows:
            appended = verified_sequence_points('BTCUSDT', (rows[-1]['id'], rows))
            if appended:
                verified = points + appended
                await self._apply_verified(eligible, verified)
                # A newly bound no-effect prefix must be committed before the
                # same writer is allowed to consume it, even on this socket.
                await self._apply_verified(eligible, verified)

    def _report_probe(self, outcome):
        if outcome != self._last_probe_log_outcome:
            self._last_probe_log_outcome = outcome
            _log.info("native_spot probe outcome=%s", outcome)

    def _log_observation(self, message, *args):
        if self._probe_log_epoch is None:
            return False
        try:
            _log.info(message, self._probe_log_epoch, *args)
        except Exception:
            # A logging sink failure cannot affect gate/fence behavior or the result.
            # Do not attempt to report it recursively through the failing sink.
            return False
        return True

    async def _finish_settled_observation(self):
        deferred = self._deferred_finish
        if deferred is None:
            return False
        claim, writer, trace, sequence = deferred
        if not writer.done():
            return False
        # Consume once. An unconfirmed finish is still governed by the same
        # bounded DB hold, as for an ordinary finish with the original token.
        self._deferred_finish = None
        if (writer.cancelled() or writer.exception() is not None
                or not trace.write_settled() or not trace.verified_transport_settled()):
            self._log_observation("native_spot deferred finish epoch=%s seq=%d outcome=held_unconfirmed", sequence)
            return False
        confirmed = await asyncio.to_thread(self._gate.finish, claim, 60)
        self._log_observation("native_spot deferred finish epoch=%s seq=%d outcome=%s", sequence,
                              'confirmed' if confirmed else 'unconfirmed')
        # Do not issue a second provider observation in this scheduler tick.
        return True

    async def probe_once(self, client):
        if self._closing or time.monotonic() < self._retry_not_before:
            self._report_probe("admission_closed" if self._closing else "local_retry_wait")
            return False
        if await self._finish_settled_observation():
            return False
        claim = await asyncio.to_thread(self._gate.claim)
        if claim is None:
            self._report_probe("claim_not_confirmed")
            return False
        # A newly granted claim supersedes any in-memory witness from an expired hold.
        self._deferred_finish = None
        attempts, successes, _, last_success = self._checks
        delay = 60
        # Snapshot committed identities before opening the venue connection.
        # An acceptance that commits during sampling cannot use this horizon.
        eligible = None
        if self._on_verified_page is not None:
            try:
                eligible = await asyncio.wait_for(asyncio.to_thread(self._on_verified_page.snapshot), timeout=3)
            except (SQLAlchemyError, TimeoutError) as exc:
                self._report_probe("snapshot_deadline" if isinstance(exc, TimeoutError) else "snapshot_sql_failed")
                # This code has not entered either venue client. Only the
                # confirmed token can finalize the unused claim. A failed or
                # uncertain finalization leaves the persistent gate in charge.
                await asyncio.to_thread(self._gate.finish, claim, 60)
                return False
        # Transition from expiring preflight to a durable no-takeover hold before I/O.
        if not await asyncio.to_thread(self._gate.begin_observation, claim):
            self._report_probe("observation_start_not_confirmed")
            return False
        self._report_probe("venue_observation_entered")
        self._probe_log_sequence += 1
        observation = self._probe_log_sequence
        self._log_observation("native_spot observation started epoch=%s seq=%d", observation)
        claim_context = _PROBE_CLAIM.set(claim)
        loop = asyncio.get_running_loop()
        observation_deadline = loop.time() + _OBSERVATION_SECONDS
        trace = ProbeTrace(eligible, observation_deadline=observation_deadline)
        trace_token = _ACTIVE.set(trace)
        timeout = asyncio.timeout_at(observation_deadline)
        try:
            async with timeout:
                page = await (self._observe(client, eligible) if eligible else self._observe(client))
            ok = bool(page)
            result = 'page_verified' if ok else 'page_unverified'
        except websockets.InvalidStatusCode as exc:
            result = 'provider_rejected'
            if exc.status_code in (418, 429):
                result = 'provider_throttled'
                delay = self._back_off(exc.headers)
            ok = False
        except httpx.HTTPStatusError as exc:
            result = 'provider_rejected'
            note(Receipt.REST_REJECTED)
            if exc.response.status_code in (418, 429):
                result = 'provider_throttled'
                delay = self._back_off(exc.response.headers)
            ok = False
        except (OSError, ValueError, TimeoutError, SQLAlchemyError, httpx.HTTPError, websockets.WebSocketException) as exc:
            # An incomplete observation can use the normal cooldown only if
            # first corroborated. The shared settlement check below still applies.
            corroborated = (not isinstance(exc, (SQLAlchemyError, httpx.HTTPError))
                            and trace.has_verified_transport())
            delay = 60 if corroborated else None
            ok = False
            result = 'observation_unconfirmed'
            note(Receipt.UNCONFIRMED)
        finally:
            _ACTIVE.reset(trace_token)
            _PROBE_CLAIM.reset(claim_context)
        if delay is not None:
            # Every admitted observation, even a normal page return, must prove
            # the writer settled before the matching token can finish and allow
            # another worker. Check future completion before the trace, so a
            # final worker report cannot race this check.
            dispatch = self._on_verified_page
            writer_settled = getattr(dispatch, 'writer_settled', None)
            writer_pending = dispatch is not None and (writer_settled is None or not writer_settled())
            write_confirmed, transport_closed = trace.write_settled(), trace.verified_transport_settled()
            if writer_pending or not write_confirmed or not transport_closed:
                # A timeout may cancel only the *await* of the shielded writer.
                # Keep the original token and exact future only for that case;
                # never release early on a provider or database ambiguity.
                get_pending = getattr(dispatch, 'pending_writer', None)
                if (timeout.expired() and writer_pending and write_confirmed and transport_closed
                        and trace.has_verified_transport() and callable(get_pending)):
                    writer = get_pending()
                    if writer is not None:
                        self._deferred_finish = (claim, writer, trace, observation)
                self._log_observation(
                    "native_spot settlement held epoch=%s seq=%d deadline=%s writer_pending=%s write_confirmed=%s transport_closed=%s deferred=%s",
                    observation, timeout.expired(), writer_pending, write_confirmed, transport_closed,
                    self._deferred_finish is not None,
                )
                delay = None
                ok = False
                result = 'observation_unconfirmed'
                trace.note(Receipt.UNCONFIRMED)
        finalization = 'not_attempted'
        if delay is not None:
            if await asyncio.to_thread(self._gate.finish, claim, delay):
                finalization = 'confirmed'
            else:
                finalization = 'unconfirmed'
                ok = False
        self._checks = (attempts + 1, successes + int(ok), ok, time.monotonic() if ok else last_success)
        # Only advertise a counted attempt after the original counter update.
        # No terminal is emitted if the operation was interrupted before counting.
        self._log_observation(
            "native_spot observation counted epoch=%s seq=%d attempt=%d match=%d result=%s finish=%s "
            "receipt=%s coverage=%s entry_match=%s write=%s",
            observation, self._checks[0], int(ok), result, finalization, *trace.summary(),
        )
        return ok

    # ------------------------------------------------------------------
    # Continuous reader: capture, corroboration and writing are three
    # independent tasks. None of them ever blocks the stream.
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_page_row(raw):
        if not isinstance(raw, dict):
            return None
        return BoundedSpotEvidenceSource.normalize_row(
            StageBSeries('binance-spot-individual-trade', 'Spot', 'BTCUSDT', 'TRADE', 0),
            sequence=raw.get('id'), micros=raw.get('time'), price=raw.get('price'))

    def _record_live_row(self, row):
        self._spool.append(row)
        self._last_live_id = row['id']
        self._last_live_at = time.monotonic()
        receipt, _ = self._receipt_by_sequence.get(row['id'], (None, None))
        self._receipt_by_sequence[row['id']] = (receipt, effect_timing_ns())
        while len(self._spool) > _SPOOL_MAX_ROWS:
            old = self._spool.popleft()
            self._receipt_by_sequence.pop(old['id'], None)
            self._capture_rows_evicted += 1
        if self._continuous_live_rows >= 2:
            self._capture_qualified = True
            self._page_event.set()

    def _record_gap(self, after_id, before_id):
        if before_id is None or before_id < after_id:
            return
        self._spool_gaps.append((after_id, before_id))
        _log.info("native_spot capture unrecovered gap after_id=%s before_id=%s", after_id, before_id)

    def _hold_capture_evidence(self, reason):
        self._capture_overflow = True
        self._capture_hold_reason = reason
        _log.error("native_spot capture evidence held reason=%s; socket receives continue", reason)

    async def _fetch_recent_page(self, client, limit=BoundedSpotEvidenceSource.MAX_PAGE_ROWS):
        async with client.stream('GET', REST, params={'symbol': 'BTCUSDT', 'limit': limit},
                                 headers={'X-MBX-TIME-UNIT': 'MICROSECOND'}) as response:
            if response.status_code in (418, 429):
                raise httpx.HTTPStatusError('Provider throttle', request=response.request, response=response)
            response.raise_for_status()
            raw = bytearray()
            async for chunk in response.aiter_bytes(8192):
                if len(raw) + len(chunk) > _MAX_PAYLOAD:
                    return None
                raw.extend(chunk)
        payload = json.loads(raw)
        return payload if isinstance(payload, list) else None

    def _rebase_after_declared_gap(self, start_id):
        """Declare the uncovered prefix and restart capture from live rows.

        The recent-trades window only moves forward: once the first missing
        id is older than that window it can never be recovered from this
        endpoint, and waiting would grow the pending buffer until evidence
        is held for the life of the process. The gap is recorded, the old
        segment is dropped whole so no writer page can ever cross it, and
        capture resumes from the contiguous live chain already received.
        Nothing inside the gap is invented or treated as observed.
        """
        # A held capture or a stale anchor from before a network wait must
        # never move the watermark backwards or delete live rows.
        if self._capture_overflow or self._last_live_id is None or start_id <= self._last_live_id + 1:
            return False
        chain = []
        sequence = start_id
        while sequence in self._pending_live:
            row = self._pending_live[sequence]
            if ((chain and row['venue_time'] < chain[-1]['venue_time'])
                    or (not chain and self._spool
                        and row['venue_time'] < self._spool[-1]['venue_time'])):
                self._record_gap(self._last_live_id, start_id - 1)
                self._hold_capture_evidence("nonmonotonic_order")
                return False
            chain.append(row)
            sequence += 1
        if not chain:
            return False
        gap = (self._last_live_id, start_id - 1)
        if not self._spool_gaps or self._spool_gaps[-1] != gap:
            self._record_gap(*gap)
        for row in self._spool:
            self._receipt_by_sequence.pop(row['id'], None)
        self._spool.clear()
        self._declared_gap_count += 1
        self._segment_floor_id = start_id
        # Corroboration earned by the old segment never certifies the new
        # one: the card quote and audit must be re-earned on this segment.
        self._card_live_tick = None
        self._card_verified_generation = None
        self._verified_pending = None
        attempts, successes, _ok, _last_success = self._checks
        self._checks = (attempts, successes, False, None)
        self._capture_qualified = False
        self._continuous_live_rows = len(chain)
        for row in chain:
            self._pending_live.pop(row['id'], None)
            self._record_live_row(row)
        if self._capture_qualified:
            self._page_event.set()
        _log.info("native_spot capture rebased after declared gap after_id=%s before_id=%s rows=%d",
                  gap[0], gap[1], len(chain))
        return True

    def _fix_armed_acceptances(self, head):
        # A fence is the first qualified live row beyond every sequence
        # already known when the acceptance was armed, pending rows
        # included: a duplicate or late row at or below that horizon was
        # received before the commit and can never become the fence, and
        # its successor must not be evaluated as post-acceptance either.
        # Fixing a pending or rebase-triggering head keeps the successor
        # row inside evaluation instead of spending it as the fence.
        if self._capture_overflow or not self._capture_qualified:
            return
        for identity, fixed in self._armed_acceptances.items():
            if fixed is None and head['id'] > self._armed_horizons.get(identity, 0):
                self._armed_acceptances[identity] = head
                _log.info('native_spot acceptance fence_observed item=%s sequence=%s', identity[0], head['id'])
                self._acceptance_work.set()

    def _drain_contiguous_live(self):
        while self._last_live_id + 1 in self._pending_live:
            row = self._pending_live.pop(self._last_live_id + 1)
            if row['venue_time'] < self._spool[-1]['venue_time']:
                self._record_gap(self._last_live_id, row['id'])
                self._hold_capture_evidence("nonmonotonic_order")
                return
            self._record_live_row(row)

    def _splice_recovered(self, page, anchor):
        """Splice only a complete prefix confirmed against the WS jump anchor."""
        watermark = self._last_live_id
        if self._capture_overflow or not isinstance(page, list):
            return False
        rows = {}
        for raw in page:
            row = self._normalize_page_row(raw)
            if row is None or row['id'] in rows:
                return False
            rows[row['id']] = row
        through = anchor['id']
        if rows.get(through) != anchor:
            return False
        wanted = through - watermark
        if not 0 < wanted <= len(rows):
            return False
        prefix = [rows.get(i) for i in range(watermark + 1, through + 1)]
        prev = self._spool[-1]
        for row in prefix:
            if (row is None or row['venue_time'] < prev['venue_time']
                    or self._pending_live.get(row['id'], row) != row):
                return False
            prev = row
        for row in prefix:
            self._pending_live.pop(row['id'], None)
            self._record_live_row(row)
        self._drain_contiguous_live()
        _log.info("native_spot capture recovered rows=%d through=%s", len(prefix), through)
        return True

    async def _recover_capture_gaps(self, client):
        # The previous attempt may have consumed the wake before failing.
        if self._pending_live and not self._capture_overflow:
            self._gap_event.set()
        while not self._closing:
            await self._gap_event.wait()
            self._gap_event.clear()
            if not self._pending_live or self._capture_overflow:
                continue
            wait = self._retry_not_before - time.monotonic()
            if wait == float('inf'):
                continue
            if wait > 0:
                await asyncio.sleep(wait)
            if self._capture_overflow or not self._pending_live:
                continue
            anchor = self._pending_live[min(self._pending_live)]
            try:
                page = await self._fetch_recent_page(client, limit=_GAP_RECOVERY_PAGE_ROWS)
                # The capture loop kept receiving during the network wait:
                # a late page must not change held evidence, and the anchor
                # and watermark are re-read before any state changes.
                if self._capture_overflow:
                    continue
                for sequence in [s for s in self._pending_live if s <= self._last_live_id]:
                    self._pending_live.pop(sequence, None)
                    self._receipt_by_sequence.pop(sequence, None)
                if not self._pending_live:
                    continue
                anchor = self._pending_live[min(self._pending_live)]
                rows = {}
                valid = isinstance(page, list) and bool(page)
                if valid:
                    for raw in page:
                        row = self._normalize_page_row(raw)
                        if row is None or row['id'] in rows:
                            valid = False
                            break
                        rows[row['id']] = row
                if valid and anchor['id'] in self._pending_live:
                    # Conflict and time order are judged before any state
                    # changes: a platform row contradicting a live row, the
                    # watermark, or venue time order is an evidence
                    # conflict, never something to splice or rebase past.
                    conflict = any(
                        self._pending_live.get(sequence, row) != row
                        for sequence, row in rows.items())
                    watermark_row = rows.get(self._last_live_id)
                    if watermark_row is not None and self._spool and watermark_row != self._spool[-1]:
                        conflict = True
                    ordered = [rows[sequence] for sequence in sorted(rows)]
                    prev = self._spool[-1] if self._spool else None
                    for row in ordered:
                        if row['id'] <= self._last_live_id:
                            continue
                        if prev is not None and row['venue_time'] < prev['venue_time']:
                            conflict = True
                            break
                        prev = row
                    if conflict:
                        self._record_gap(self._last_live_id, anchor['id'] - 1)
                        self._hold_capture_evidence("conflicting_recovered_trade")
                        continue
                if self._splice_recovered(page, anchor):
                    if self._pending_live:
                        self._gap_event.set()
                    continue
                if valid and anchor['id'] in self._pending_live:
                    # Only a full, contiguous page proves the recent window
                    # is complete: a short or gappy response may simply be
                    # lagging, and the next page can still close the gap.
                    sequences = sorted(rows)
                    full_window = (
                        len(sequences) == _GAP_RECOVERY_PAGE_ROWS
                        and sequences[-1] - sequences[0] == len(sequences) - 1)
                    if full_window and sequences[0] > self._last_live_id + 1:
                        # The first missing id is already older than the
                        # recent window, which only moves forward: this
                        # prefix can never be recovered from the venue
                        # page. Declare it and resume from live rows
                        # instead of waiting until the buffer overflows.
                        if self._rebase_after_declared_gap(anchor['id']):
                            if self._pending_live:
                                self._gap_event.set()
                            continue
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (418, 429):
                    self._back_off(exc.response.headers)
            except (OSError, ValueError, TimeoutError, httpx.HTTPError) as exc:
                _log_swallowed(_log, "native_spot:gap_recovery_retry", exc, level=logging.DEBUG)
            # Retry a lagging/failed page without delaying socket receives.
            await asyncio.sleep(_VERIFY_INTERVAL_SECONDS)
            self._gap_event.set()

    async def _capture_connection(self, client):
        self._generation += 1
        generation = self._generation
        source = BoundedSpotEvidenceSource('BTCUSDT', generation)
        async with websockets.connect(WS, open_timeout=5, close_timeout=1, max_size=4096, max_queue=16) as ws:
            while not self._closing:
                packet = await asyncio.wait_for(ws.recv(), timeout=_STREAM_STALL_SECONDS)
                received_ns = effect_timing_ns()
                payload = json.loads(packet)
                if not source.observe_stream_trade(payload, generation=generation, time_unit='us'):
                    return
                head = source.freeze_horizon()[0]
                self._last_live_at = time.monotonic()
                if self._capture_overflow:
                    continue  # feed stays connected; unordered evidence is never submitted
                last = self._last_live_id
                if last is not None and head['id'] <= last:
                    retained = next((r for r in self._spool if r['id'] == head['id']), None)
                    if retained is not None and retained != head:
                        self._hold_capture_evidence("conflicting_retained_trade")
                        self._record_gap(head['id'], head['id'])
                        return
                    continue
                self._receipt_by_sequence.setdefault(head['id'], (received_ns, None))
                self._continuous_live_rows += 1
                if last is None:
                    self._record_live_row(head)
                    self._fix_armed_acceptances(head)
                    continue
                conflicting = self._pending_live.setdefault(head['id'], head) != head
                if conflicting:
                    self._hold_capture_evidence('conflicting_buffered_trade')
                    for sequence in self._pending_live:
                        self._receipt_by_sequence.pop(sequence, None)
                    self._pending_live.clear()
                    self._record_gap(last, head['id'])
                    continue
                # A row completing the contiguous prefix drains first: the
                # capacity check must never declare a gap with nothing
                # missing in it.
                self._drain_contiguous_live()
                if len(self._pending_live) > _SPOOL_MAX_ROWS:
                    # Recovery could not close the gap before the bounded
                    # buffer filled (for example the venue page stayed
                    # unavailable). Declare the uncovered prefix and resume
                    # from the latest contiguous live chain instead of
                    # holding evidence for the life of the process.
                    start = head['id']
                    while start - 1 in self._pending_live:
                        start -= 1
                    discarded = [sequence for sequence in self._pending_live if sequence < start]
                    if self._rebase_after_declared_gap(start):
                        for sequence in discarded:
                            self._pending_live.pop(sequence, None)
                            self._receipt_by_sequence.pop(sequence, None)
                        self._fix_armed_acceptances(head)
                    continue
                self._fix_armed_acceptances(head)
                if (self._capture_qualified and not self._pending_live and not self._capture_overflow
                        and self._last_live_id == head['id']):
                    self._card_live_tick = (generation, head['id'], head['venue_time'], head['price'])
                    # Only a fresh row received from this socket. Never a REST
                    # page, an audit callback, or a pre-commit retained head.
                    if not self._acceptance_live_event.is_set():
                        self._acceptance_live_row = head
                        self._acceptance_live_event.set()
                if self._pending_live:
                    self._gap_event.set()

    async def _capture_loop(self, client):
        while not self._closing:
            wait = self._stream_retry_not_before - time.monotonic()
            if self._stream_retry_not_before == float('inf'):
                await asyncio.Future()  # provider ban without guidance: park, cancellable
            elif wait > 0:
                await asyncio.sleep(wait)
            try:
                await self._capture_connection(client)
            except websockets.InvalidStatusCode as exc:
                if exc.status_code in (418, 429):
                    self._back_off(exc.headers, stream=True)
                _log.info("native_spot capture socket rejected status=%s", exc.status_code)
            except (OSError, ValueError, TimeoutError, httpx.HTTPError, websockets.WebSocketException) as exc:
                _log.info("native_spot capture reconnect reason=%s", type(exc).__name__)
            finally:
                self._card_live_tick = None
            if not self._closing:
                await asyncio.sleep(_RECONNECT_SECONDS)

    async def _verify_loop(self, client):
        """Background corroboration. Capture never waits for this loop."""
        while not self._closing:
            await asyncio.sleep(_VERIFY_INTERVAL_SECONDS)
            if not self._spool or time.monotonic() < self._retry_not_before:
                continue
            # Freeze two independently captured anchors before requesting REST.
            # Data arriving during HTTP I/O stays available to the writer.
            if len(self._spool) < 2:
                continue
            anchors = (self._spool[-2], self._spool[-1])
            card_tick = self._card_live_tick
            head = anchors[-1]
            # Only a matching current socket anchor permits display for this generation.
            generation = card_tick[0] if card_tick is not None and card_tick[1] == head['id'] else None
            attempts, successes, _, last_success = self._checks
            try:
                page = await self._fetch_recent_page(client)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (418, 429):
                    self._back_off(exc.response.headers)
                self._checks = (attempts + 1, successes, False, last_success)
                continue
            except (OSError, ValueError, TimeoutError, httpx.HTTPError) as exc:
                self._checks = (attempts + 1, successes, False, last_success)
                continue
            rows = {}
            ok = isinstance(page, list) and bool(page)
            if ok:
                for raw in page:
                    row = self._normalize_page_row(raw)
                    if row is None:
                        ok = False
                        break
                    if row['id'] > head['id']:
                        continue
                    if rows.setdefault(row['id'], row) != row:
                        ok = False
                        break
            if ok and any(rows.get(anchor['id']) != anchor for anchor in anchors):
                ok = False
            ordered = ()
            if ok:
                ordered = tuple(rows[key] for key in sorted(rows))
                if any(new['id'] != old['id'] + 1 or new['venue_time'] < old['venue_time']
                       for old, new in zip(ordered, ordered[1:])):
                    ok = False
            if ok and self._segment_floor_id is not None and ordered[0]['id'] < self._segment_floor_id:
                # A page reaching back across a declared gap corroborates
                # the old segment, never the current one.
                ok = False
            if ok:
                first = ordered[0]['id']
                # Every retained captured row inside the corroborated window must
                # match the platform record exactly, recovered rows included.
                if any(rows.get(r['id']) != r for r in self._spool if first <= r['id'] <= head['id']):
                    ok = False
            now = time.monotonic()
            self._checks = (attempts + 1, successes + int(ok), ok, now if ok else last_success)
            if ok:
                self._card_verified_generation = generation
                self._verified_pending = (head['id'], ordered)  # audit only; no writer queue replacement
            self._log_observation(
                "native_spot continuous audit epoch=%s attempt=%d match=%d covered_through=%d",
                attempts + 1, int(ok), head['id'],
            )

    def arm_paper_acceptance(self, item_id, revision):
        """Only called after the paper save commits, on the capture event loop."""
        from capitalguard.domain.native_spot_paper import is_native_spot_paper_revision
        if (self._closing or type(item_id) is not int or not is_native_spot_paper_revision(revision)
                or len(self._armed_acceptances) >= _MAX_ARMED_ACCEPTANCES):
            return
        identity = (item_id, revision)
        if identity not in self._armed_acceptances:
            self._armed_acceptances[identity] = None
            self._armed_horizons[identity] = max(
                [self._last_live_id or 0, *self._pending_live])
            self._acceptance_live_event.clear()
            _log.info('native_spot acceptance committed_identity_observed item=%s', item_id)

    async def _discover_committed_acceptances(self, client):
        # Recovery only (restart, another process, or lost in-memory signal).
        # A local post-commit save never waits for this query or its interval.
        while not self._closing:
            try:
                snapshot = await asyncio.wait_for(asyncio.to_thread(self._on_verified_page.snapshot), timeout=3)
                for item_id, revision in snapshot.unbound:
                    self.arm_paper_acceptance(item_id, revision)
            except (SQLAlchemyError, TimeoutError) as exc:
                _log_swallowed(_log, 'native_spot:acceptance_discovery', exc, level=logging.DEBUG)
            await asyncio.sleep(_ACCEPTANCE_DISCOVERY_SECONDS)

    async def _commit_live_acceptances(self, client):
        # One structural writer only. A slow effect, audit, or discovery
        # cannot choose a later point for a locally confirmed acceptance.
        loop = asyncio.get_running_loop()
        # A supervisor restart re-enters here with the wake event cleared:
        # prime it whenever a frozen row still waits for its commit.
        if any(row is not None for row in self._armed_acceptances.values()):
            self._acceptance_work.set()
        while not self._closing:
            await self._acceptance_work.wait()
            self._acceptance_work.clear()
            if not self._capture_overflow:
                for identity, row in tuple(self._armed_acceptances.items()):
                    if row is None or self._closing or self._capture_overflow:
                        continue
                    points = verified_sequence_points('BTCUSDT', (row['id'], (row,)))
                    if not points:
                        continue
                    _log.info('native_spot acceptance fence_attempt item=%s sequence=%s', identity[0], points[0].sequence)
                    self._acceptance_executor = loop.run_in_executor(
                        None, self._on_verified_page.bind_acceptance_only, (identity,), points[0])
                    settled = await asyncio.shield(self._acceptance_executor)
                    if identity in settled:
                        self._armed_acceptances.pop(identity, None)
                        self._armed_horizons.pop(identity, None)
                        # No cache expiry here: a settled bind writes only
                        # the sequence fence (or is an applied=False
                        # no-op), never the acceptance-order marker, so
                        # it cannot flip the verdict. The writer apply
                        # that commits the marker expires the cache.
                        self._page_event.set()  # writer can now evaluate the original successor
            if not self._closing and any(row is not None for row in self._armed_acceptances.values()):
                # Never strand a frozen row: re-wake after overflow, a failed
                # or ambiguous commit, or a restart, always on the same point.
                # One bounded pause per pass so a failing bind never parks the
                # other armed acceptances.
                await asyncio.sleep(_GATE_RETRY_SECONDS)
                self._acceptance_work.set()

    async def _bind_waiting_acceptances(self):
        dispatch = self._on_verified_page
        bind = getattr(dispatch, 'bind_acceptance_only', None)
        # Test/probe adapters which don't own durable paper state need no bind.
        if not callable(bind):
            return
        try:
            snapshot = await asyncio.wait_for(asyncio.to_thread(dispatch.snapshot), timeout=3)
            if not getattr(snapshot, 'unbound', ()):
                return
            # Do not use the current head: it may have reached this process
            # before the case's acceptance transaction became visible.
            self._acceptance_live_event.clear()
            await asyncio.wait_for(self._acceptance_live_event.wait(), timeout=2)
            if self._closing or self._capture_overflow or self._pending_live:
                return
            row = self._acceptance_live_row
            if not row:
                return
            points = verified_sequence_points('BTCUSDT', (row['id'], (row,)))
            if points:
                await asyncio.to_thread(bind, snapshot, points[0])
        except (SQLAlchemyError, TimeoutError) as exc:
            _log_swallowed(_log, 'native_spot:acceptance_sample', exc, level=logging.DEBUG)

    def _log_committed_timing(self, trace):
        # Only committed effects, never per input row or pre-commit SQL. A
        # REST-recovered or evicted receipt stays unknown, not time zero.
        def elapsed(start, end):
            return '-' if start is None or end is None or end < start else f'{(end - start) / 1_000_000:.3f}'

        for item, applying, committed, effects in trace.committed_effects:
            for kind, sequence, venue_us, staged in effects:
                received, contiguous = self._receipt_by_sequence.get(sequence, (None, None))
                batch = trace.batch_start_ns
                try:
                    _log.info('native_spot effect_timing item=%s event=%s sequence=%s venue_us=%s '
                              'receipt_to_contiguous_ms=%s contiguous_to_batch_ms=%s batch_to_apply_ms=%s '
                              'apply_to_staged_ms=%s staged_to_commit_ms=%s receipt_to_commit_ms=%s',
                              item, kind, sequence, venue_us, elapsed(received, contiguous) if contiguous is not None else '-',
                              elapsed(contiguous, batch), elapsed(batch, applying), elapsed(applying, staged),
                              elapsed(staged, committed), elapsed(received, committed))
                except Exception:
                    # Best-effort diagnostic only. The DB commit is already
                    # settled; retrying the same broken sink cannot help it.
                    self._effect_timing_log_failures = min(2**31 - 1, self._effect_timing_log_failures + 1)

    async def _writer_loop(self, claim=None):
        """Background writer. The claim is taken and released here; capture and
        corroboration never wait for either. Order is preserved by handling one
        page at a time through the existing single-writer dispatch."""
        # Only this writer renews its short DB lease, and only between
        # settled units of work. No network observation or audit extends it.
        renew_at = 0.0
        verify_owner = False
        try:
            while not self._closing:
                try:
                    await asyncio.wait_for(self._page_event.wait(), timeout=_WRITER_IDLE_SECONDS)
                except TimeoutError as exc:
                    _log_swallowed(_log, "native_spot:writer_idle", exc, level=logging.DEBUG)
                self._page_event.clear()
                if not self._capture_qualified or not self._spool or self._capture_overflow:
                    continue
                if verify_owner and claim is not None:
                    owns = await asyncio.to_thread(self._gate.ownership, claim)
                    if owns is None:
                        await asyncio.sleep(_GATE_RETRY_SECONDS)
                        continue  # an unobserved outcome grants no handoff
                    verify_owner = False
                    if not owns:
                        claim = None
                        self._writer_trace = None
                    else:
                        renew_at = 0.0  # explicitly re-confirm bounded same-token settlement
                if claim is None:
                    claim = await asyncio.to_thread(self._gate.claim_writer)
                    if claim is None:
                        self._writer_status = 'awaiting_claim'
                        if not getattr(self._on_verified_page, 'live_acceptance_managed', False):
                            await self._bind_waiting_acceptances()
                        await asyncio.sleep(_GATE_RETRY_SECONDS)
                        continue
                    self._writer_safe_to_finish = True
                    self._writer_status = 'recording'
                    renew_at = time.monotonic() + _WRITER_RENEW_SECONDS
                elif not self._writer_safe_to_finish:
                    raise _WriterSettlementUnconfirmed()
                elif time.monotonic() >= renew_at:
                    if not await asyncio.to_thread(self._gate.renew_writer, claim):
                        self._writer_status = 'awaiting_claim'
                        verify_owner = True
                        await asyncio.sleep(_GATE_RETRY_SECONDS)
                        continue
                    self._writer_status = 'recording'
                    renew_at = time.monotonic() + _WRITER_RENEW_SECONDS
                try:
                    eligible = await asyncio.wait_for(
                        asyncio.to_thread(self._on_verified_page.snapshot), timeout=3)
                except (SQLAlchemyError, TimeoutError):
                    await asyncio.sleep(_GATE_RETRY_SECONDS)
                    continue
                if not eligible or self._capture_overflow:
                    continue
                # Read the contiguous retained prefix, never the latest REST page.
                # The existing locked writer checks each exact original fence and
                # its durable checkpoint on every retry. No dangling queue item
                # can be lost while the executor awaits commit.
                batch_start_ns = effect_timing_ns()
                page = (self._spool[-1]['id'], tuple(self._spool))
                points = await asyncio.to_thread(verified_sequence_points, 'BTCUSDT', page)
                if not points or self._capture_overflow:
                    continue
                # A fence bind, cut bind and activation each require a distinct
                # commit before their successor. Drive these immediately for
                # the captured horizon; no next audit, tick or timer needed.
                for _ in range(4):
                    if self._closing or self._capture_overflow:
                        break
                    trace = ProbeTrace(eligible, batch_start_ns=batch_start_ns)
                    self._writer_trace = trace
                    context = _ACTIVE.set(trace)
                    self._writer_safe_to_finish = False
                    try:
                        if await self._on_verified_page.apply(eligible, points, claim=claim):
                            self._note_acceptance_evidence_committed()
                        self._writer_safe_to_finish = trace.write_settled() and self._on_verified_page.writer_settled()
                        verify_owner = self._writer_safe_to_finish and trace.fence_refused()
                    finally:
                        _ACTIVE.reset(context)
                        try:
                            self._log_committed_timing(trace)
                        except Exception:
                            # Any emitter/formatting failure must also leave
                            # the original writer outcome (or error) intact.
                            self._effect_timing_log_failures = min(2**31 - 1, self._effect_timing_log_failures + 1)
                    if not self._writer_safe_to_finish:
                        raise _WriterSettlementUnconfirmed()
                    if verify_owner or not trace.followup_needed():
                        break
        finally:
            self._writer_claim = claim

    async def _supervise_writer(self):
        """Recover a dead recording task without releasing an ambiguous claim."""
        claim = None
        while not self._closing:
            self._writer_status = 'awaiting_claim' if claim is None else 'recording'
            try:
                await self._writer_loop(claim)
                return  # normal shutdown only
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._writer_status = 'reconciling_claim'
                _log.error("native_spot writer stopped type=%s; reconciling claim", type(exc).__name__)
                claim = self._writer_claim
                # No overlapping executor, and no assumption about a result
                # whose await failed. The transaction's trace and the exact
                # future are both needed before the same token may continue.
                dispatch = self._on_verified_page
                await dispatch.drain()
                trace = self._writer_trace
                settled = dispatch.writer_settled() and (trace is None or trace.write_settled())
                while not self._closing and claim is not None:
                    try:
                        owns = await asyncio.to_thread(self._gate.ownership, claim)
                    except Exception as exc:
                        _log.warning("native_spot writer ownership unavailable type=%s", type(exc).__name__)
                        owns = None
                    if owns is False:
                        # Deadline/other owner confirmed; the stale token is
                        # never reused. The usual acquire+fence and committed
                        # lifecycle checkpoint establish authority anew.
                        claim = None
                        self._writer_claim = None
                        self._writer_trace = None
                        break
                    if owns is True and settled:
                        # _writer_loop renews this SAME token with a CAS before
                        # any new work, in case ownership moves after this read.
                        self._writer_safe_to_finish = True
                        break
                    self._writer_status = 'waiting_for_settlement_or_expiry'
                    await asyncio.sleep(_GATE_RETRY_SECONDS)
                if self._closing:
                    return
                self._writer_restarts += 1
                _log.info("native_spot writer resumed ownership=%s", 'same_token' if claim else 'normal_admission')
                self._page_event.set()  # process the retained prefix now
                await asyncio.sleep(_GATE_RETRY_SECONDS)

    async def _supervise_observer(self, name, worker, client):
        """Restart only the failed observer; keep evidence and provider cooldowns."""
        delay = _WORKER_RESTART_MIN_SECONDS
        while not self._closing:
            started = time.monotonic()
            try:
                await worker(client)
                if self._closing:
                    return
                reason = 'unexpected_return'
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = type(exc).__name__
            if self._closing:
                return
            if time.monotonic() - started >= _WORKER_STABLE_SECONDS:
                delay = _WORKER_RESTART_MIN_SECONDS
            self._observer_restarts[name] += 1
            _log.error('native_spot observer restarting task=%s reason=%s delay_seconds=%s', name, reason, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, _WORKER_RESTART_MAX_SECONDS)

    async def run(self):
        """Runtime owner: one socket, ordered recovery, independent audit and paper writer."""
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False, trust_env=False) as client:
            def child(name, fn):
                return asyncio.create_task(self._supervise_observer(name, fn, client), name=f'native-spot-{name}')

            tasks = [child('capture', self._capture_loop),
                     child('audit', self._verify_loop),
                     child('gap-recovery', self._recover_capture_gaps)]
            if self._on_verified_page is not None:
                if hasattr(self._on_verified_page, 'live_acceptance_managed'):
                    self._on_verified_page.live_acceptance_managed = True
                    tasks += [child('acceptance-bind', self._commit_live_acceptances),
                              child('acceptance-discovery', self._discover_committed_acceptances)]
                tasks.append(asyncio.create_task(self._supervise_writer(), name='native-spot-writer'))
            try:
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
