"""Credential-free native Spot transport. Receipt is not execution authority."""
import asyncio
from collections import deque
from contextvars import ContextVar
import json
import logging
from secrets import token_hex
import time

import httpx
import websockets
from sqlalchemy.exc import SQLAlchemyError

from capitalguard.application.services.native_stage_b_spot_source import BoundedSpotEvidenceSource
from capitalguard.application.services.native_stage_b_recovery import StageBSeries
from capitalguard.application.services.native_stage_b_spot_sequence import verified_sequence_points
from capitalguard.application.services.native_stage_b_spot_trace import _ACTIVE, Coverage, ProbeTrace, Receipt, note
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
_VERIFY_INTERVAL_SECONDS = 2.0
_GATE_RETRY_SECONDS = 2.0
_WRITER_IDLE_SECONDS = 5.0
_SPOOL_MAX_ROWS = 20000
_MAX_GAP_RECORDS = 64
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

        # Continuous reader state (capture task owns the spool on this loop).
        self._spool = deque()               # normalized rows in venue id order
        self._last_live_id = None           # highest venue id ever accepted
        self._spool_gaps = deque(maxlen=_MAX_GAP_RECORDS)  # (after_id, before_id), ordered
        self._verified_pending = None       # latest corroborated page, supersedes older ones
        self._page_event = asyncio.Event()
        self._new_data = asyncio.Event()
        self._writer_claim = None

    def close_admission(self):
        self._closing = True
        if self._on_verified_page is not None:
            self._on_verified_page.close_admission()

    async def drain(self):
        if self._on_verified_page is not None:
            await self._on_verified_page.drain()
        # Graceful shutdown only: the writer loop is stopped and the dispatch
        # writer settled, so the held claim is no longer ambiguous. Releasing
        # it here keeps a routine redeploy from freezing admission for the full
        # observation hold; a crash still recovers through the bounded expiry.
        claim = self._writer_claim
        if claim is not None:
            self._writer_claim = None
            try:
                await asyncio.to_thread(self._gate.finish, claim, 60)
            except Exception as exc:
                _log_swallowed(_log, 'native_stage_b_spot_live:drain_finish', exc, level=logging.WARNING)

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
            'native_spot_capture_rows_retained': len(self._spool),
            'native_spot_capture_unrecovered_gaps': len(self._spool_gaps),
            'native_spot_capture_last_live_age_seconds': (
                round(time.monotonic() - self._last_live_at, 1)
                if getattr(self, '_last_live_at', None) is not None else None),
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
        while len(self._spool) > _SPOOL_MAX_ROWS:
            self._spool.popleft()
        self._new_data.set()

    def _record_gap(self, after_id, before_id):
        if before_id is None or before_id < after_id:
            return
        self._spool_gaps.append((after_id, before_id))
        _log.info("native_spot capture unrecovered gap after_id=%s before_id=%s", after_id, before_id)

    async def _fetch_recent_page(self, client):
        async with client.stream('GET', REST, params={'symbol': 'BTCUSDT', 'limit': BoundedSpotEvidenceSource.MAX_PAGE_ROWS},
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

    def _splice_recovered(self, page):
        """Fill (watermark .. page head] from the platform's own recent page.

        Only rows the platform returns with exact ids and fields are spliced,
        in order. A prefix older than the retained window is recorded as an
        unrecovered gap and never invented.
        Returns the contiguous recovered rows, oldest first.
        """
        watermark = self._last_live_id
        if watermark is None or not isinstance(page, list):
            return []
        rows = []
        for raw in page:
            row = self._normalize_page_row(raw)
            if row is None:
                return []
            if row['id'] > watermark:
                if rows and rows[-1]['id'] == row['id']:
                    return []  # duplicate identity inside the platform page
                rows.append(row)
        rows.sort(key=lambda r: r['id'])
        if not rows or rows[0]['id'] != watermark + 1:
            return []  # caller records the gap once it can see where it ends
        if any(new['id'] != old['id'] + 1 or new['venue_time'] < old['venue_time']
               for old, new in zip(rows, rows[1:])):
            return []
        for row in rows:
            self._record_live_row(row)
        _log.info("native_spot capture recovered rows=%d through=%s", len(rows), rows[-1]['id'])
        return rows

    async def _capture_connection(self, client):
        self._generation += 1
        generation = self._generation
        source = BoundedSpotEvidenceSource('BTCUSDT', generation)
        async with websockets.connect(WS, open_timeout=5, close_timeout=1, max_size=4096, max_queue=16) as ws:
            if self._last_live_id is not None:
                # Immediate platform recovery of anything missed while the
                # socket was down, before new live rows are accepted.
                self._splice_recovered(await self._fetch_recent_page(client))
            while not self._closing:
                packet = await asyncio.wait_for(ws.recv(), timeout=_STREAM_STALL_SECONDS)
                payload = json.loads(packet)
                if not source.observe_stream_trade(payload, generation=generation, time_unit='us'):
                    note(Receipt.WS_REJECTED)
                    return
                head = source.freeze_horizon()[0]
                last = self._last_live_id
                if last is not None and head['id'] <= last:
                    retained = next((r for r in self._spool if r['id'] == head['id']), None)
                    if retained is not None and retained != head:
                        note(Receipt.WS_REJECTED)  # contradictory identity: drop this socket
                        return
                    continue  # exact duplicate or row older than the retained window
                if last is None or head['id'] == last + 1:
                    self._record_live_row(head)
                    continue
                # Stream gap while connected: recover from the platform now,
                # not on the next cycle. The platform page can lag the socket,
                # so only a page that has seen the jumped row may declare the
                # prefix unrecoverable; otherwise reconnect and splice fresh.
                page_covers_head = False
                for _ in range(2):
                    page = await self._fetch_recent_page(client)
                    self._splice_recovered(page)
                    if isinstance(page, list) and page:
                        tail = self._normalize_page_row(page[-1])
                        page_covers_head = tail is not None and tail['id'] >= head['id']
                    last = self._last_live_id
                    if last is not None and head['id'] <= last + 1:
                        break
                    if page_covers_head:
                        break
                    await asyncio.sleep(0.5)
                if last is not None and head['id'] <= last:
                    continue
                if last is not None and head['id'] == last + 1:
                    self._record_live_row(head)
                    continue
                if not page_covers_head:
                    return  # platform record behind the socket: reconnect and re-splice
                self._record_gap(last, head['id'] - 1)
                self._record_live_row(head)

    async def _capture_loop(self, client):
        while not self._closing:
            wait = self._retry_not_before - time.monotonic()
            if self._retry_not_before == float('inf'):
                await asyncio.Future()  # provider ban without guidance: park, cancellable
            elif wait > 0:
                await asyncio.sleep(wait)
            try:
                await self._capture_connection(client)
            except websockets.InvalidStatusCode as exc:
                if exc.status_code in (418, 429):
                    self._back_off(exc.headers)
                _log.info("native_spot capture socket rejected status=%s", exc.status_code)
            except (OSError, ValueError, TimeoutError, httpx.HTTPError, websockets.WebSocketException) as exc:
                _log.info("native_spot capture reconnect reason=%s", type(exc).__name__)
            if not self._closing:
                await asyncio.sleep(_RECONNECT_SECONDS)

    async def _verify_loop(self, client):
        """Background corroboration. Capture never waits for this loop."""
        while not self._closing:
            try:
                await asyncio.wait_for(self._new_data.wait(), timeout=_VERIFY_INTERVAL_SECONDS)
            except TimeoutError:
                pass
            self._new_data.clear()
            if not self._spool or time.monotonic() < self._retry_not_before:
                continue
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
            head = self._spool[-1]
            rows = {}
            ok = isinstance(page, list) and bool(page)
            if ok:
                for raw in page:
                    row = self._normalize_page_row(raw)
                    if row is None or row['id'] > head['id']:
                        continue
                    if rows.setdefault(row['id'], row) != row:
                        ok = False
                        break
            if ok and rows.get(head['id']) != head:
                ok = False
            ordered = ()
            if ok:
                ordered = tuple(rows[key] for key in sorted(rows))
                if any(new['id'] != old['id'] + 1 or new['venue_time'] < old['venue_time']
                       for old, new in zip(ordered, ordered[1:])):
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
                # Latest corroborated page supersedes: pages are ordered suffixes
                # of the same venue sequence, so an older pending page adds nothing.
                self._verified_pending = (head['id'], ordered)
                self._page_event.set()
                note(Receipt.VERIFIED)

    async def _writer_loop(self):
        """Background writer. The claim is taken and released here; capture and
        corroboration never wait for either. Order is preserved by handling one
        page at a time through the existing single-writer dispatch."""
        # Once taken, the claim is held until graceful drain: releasing it
        # costs the gate's minimum 60s admission cooldown, which would throttle
        # an active stream to one write per minute. A crash still recovers
        # through the existing bounded observation hold.
        claim = None
        try:
            while not self._closing:
                try:
                    await asyncio.wait_for(self._page_event.wait(), timeout=_WRITER_IDLE_SECONDS)
                except TimeoutError:
                    pass
                self._page_event.clear()
                page, self._verified_pending = self._verified_pending, None
                if page is None:
                    continue
                if claim is None:
                    claim = await asyncio.to_thread(self._gate.claim)
                    if claim is None:
                        # Another claim is live (e.g. a bounded hold): keep
                        # capturing; retry without disturbing the holder.
                        self._verified_pending = page
                        await asyncio.sleep(_GATE_RETRY_SECONDS)
                        continue
                    if not await asyncio.to_thread(self._gate.begin_observation, claim):
                        self._verified_pending = page
                        claim = None
                        continue
                try:
                    eligible = await asyncio.wait_for(
                        asyncio.to_thread(self._on_verified_page.snapshot), timeout=3)
                except (SQLAlchemyError, TimeoutError):
                    self._verified_pending = page
                    await asyncio.sleep(_GATE_RETRY_SECONDS)
                    continue
                points = verified_sequence_points('BTCUSDT', page)
                if not points:
                    continue
                await self._on_verified_page.apply(eligible, points, claim=claim)
        finally:
            # drain() releases the claim after the dispatch writer settles.
            self._writer_claim = claim

    async def _run_continuous_candidate(self):
        # Draft only. Production keeps the original bounded probe below.
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False, trust_env=False) as client:
            tasks = [asyncio.create_task(self._capture_loop(client), name='native-spot-capture'),
                     asyncio.create_task(self._verify_loop(client), name='native-spot-verify')]
            if self._on_verified_page is not None:
                tasks.append(asyncio.create_task(self._writer_loop(), name='native-spot-writer'))
            try:
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def run(self):
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False, trust_env=False) as client:
            while not self._closing:
                await self.probe_once(client)
                # No overlap, no immediate retry on failures or throttling.
                if self._retry_not_before == float('inf'):
                    await asyncio.Future()  # keep shutdown cancellable without retrying
                await asyncio.sleep(max(60, self._retry_not_before - time.monotonic()))
