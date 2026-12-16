"""Credential-free native Spot transport. Receipt is not execution authority."""
import asyncio
from contextvars import ContextVar
import json
import logging
from secrets import token_hex
import time

import httpx
import websockets
from sqlalchemy.exc import SQLAlchemyError

from capitalguard.application.services.native_stage_b_spot_source import BoundedSpotEvidenceSource
from capitalguard.application.services.native_stage_b_spot_sequence import verified_sequence_points
from capitalguard.application.services.native_stage_b_spot_trace import _ACTIVE, Coverage, ProbeTrace, Receipt, note


WS = 'wss://data-stream.binance.vision/ws/btcusdt@trade?timeUnit=MICROSECOND'
REST = 'https://data-api.binance.vision/api/v3/trades'
_MAX_PAYLOAD = 262144
_OBSERVATION_SECONDS = 12
_EXTENSION_READ_SECONDS = 2
# Reserve part of the existing observation deadline to hand a proven prefix
# to the bounded writer; this does not extend the probe or the provider hold.
_EXTENSION_WRITE_RESERVE_SECONDS = 2
_PROBE_CLAIM = ContextVar("native_spot_probe_claim", default=None)
_log = logging.getLogger("uvicorn.error.capitalguard.native_spot")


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

    def close_admission(self):
        self._closing = True
        if self._on_verified_page is not None:
            self._on_verified_page.close_admission()

    async def drain(self):
        if self._on_verified_page is not None:
            await self._on_verified_page.drain()

    async def recover(self, item_id, revision):
        # The provider contract has no ordering witness at the durable acceptance
        # boundary. Even a healthy probe cannot authorize a recommendation cut.
        return None

    def diagnostics(self):
        attempts, successes, ok, last_success = self._checks
        # Aggregated from durable per-case markers committed by the fenced recovery writer
        # (never a provider-witness claim and never a constant). Any read failure stays False.
        acceptance_order = False
        dispatch = self._on_verified_page
        reader = getattr(dispatch, 'acceptance_order_verified_any', None)
        if reader is not None:
            try:
                acceptance_order = bool(reader())
            except Exception:
                acceptance_order = False
        return {
            'native_spot_source': 'binance-spot-individual-trade',
            'native_spot_probe_attempts': attempts,
            'native_spot_probe_matches': successes,
            'native_spot_transport_verified': ok and last_success is not None and time.monotonic() - last_success < 180,
            'native_spot_acceptance_order_verified': acceptance_order,
        }

    def _back_off(self, headers):
        # Duplicate, missing or invalid guidance is not permission to retry.
        try:
            retry = headers.get('Retry-After', '')
        except (LookupError, ValueError):
            retry = ''
        delay = int(retry) if retry.isascii() and retry.isdecimal() and len(retry) <= 10 else float('inf')
        self._retry_not_before = time.monotonic() + max(60, delay)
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
            await self._on_verified_page.apply(eligible, points)
        else:
            await self._on_verified_page.apply(eligible, points, claim=claim)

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

    async def run(self):
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False, trust_env=False) as client:
            while not self._closing:
                await self.probe_once(client)
                # No overlap, no immediate retry on failures or throttling.
                if self._retry_not_before == float('inf'):
                    await asyncio.Future()  # keep shutdown cancellable without retrying
                await asyncio.sleep(max(60, self._retry_not_before - time.monotonic()))
