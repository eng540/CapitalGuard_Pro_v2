"""Read-only evidence checks for recommendation closure. No legacy timestamps are inferred."""
import logging
from datetime import timedelta
from decimal import Decimal

from capitalguard.domain.value_objects import (
    declared_remainder_percent, dust_close_applies, stored_open_after_shares,
)
from capitalguard.infrastructure.market.market_venue import canonical_market

log = logging.getLogger(__name__)
MINUTE = timedelta(minutes=1)


def verified_closure_window(*, candles, symbol, market, start, end):
    """Validate a whole, venue-specific closed-minute window before staging effects.

    ``start`` is a verified state boundary supplied by the caller, not a
    timestamp inferred from price data. Never round that boundary away: doing so
    can hide a touch in a partially observed first minute. ``end`` is exclusive.
    No prefix is returned after a refusal.
    """
    canonical = canonical_market(market)
    if canonical not in ('Spot', 'Futures') or not symbol:
        return None
    if any(t.utcoffset() != timedelta(0) or t.second or t.microsecond for t in (start, end)):
        return None
    if start >= end:
        return None
    rows = sorted(candles, key=lambda candle: candle.open_time)
    if len(rows) != (end - start) // MINUTE:
        return None
    for index, candle in enumerate(rows):
        if (candle.open_time != start + index * MINUTE or candle.asset.upper() != symbol.upper()
                or canonical_market(candle.market) != canonical):
            return None
        prices = candle.open, candle.high, candle.low, candle.close
        if any(not isinstance(p, Decimal) or not p.is_finite() or p <= 0 for p in prices):
            return None
        if not candle.low <= min(candle.open, candle.close) <= max(candle.open, candle.close) <= candle.high:
            return None
    return tuple(rows)


def verified_market_window(*, candles, symbol, market, start, end, endpoint):
    """Only the named trade-price series qualifies. Never substitute Spot/Futures."""
    from capitalguard.infrastructure.market.binance_client import FUTURES_KLINES, SPOT_KLINES

    canonical = canonical_market(market)
    source = {'Spot': ('BINANCE_SPOT', SPOT_KLINES), 'Futures': ('BINANCE_FUTURES', FUTURES_KLINES)}.get(canonical)
    if source is None or endpoint != source[1]:
        return None
    rows = tuple(candles)
    if any(row.data_source != source[0] for row in rows):
        return None
    return verified_closure_window(candles=rows, symbol=symbol, market=canonical, start=start, end=end)


def terminal_replay_plan(alert, trigger, terms, candles, remaining):
    """Pure planning, shared touch decisions. Preserve existing target/size rules.

    Return no partial plan on ambiguous evidence. Candle windows can prove the
    touch of a written level, not an execution time or a prospective stop fill.
    """
    from capitalguard.infrastructure.db.models import RecommendationStatusEnum as Status

    if terms['profit_stop_active'] or terms['order_type'] == 'STOP_MARKET':
        return None, 'PRICE_PATH_REQUIRES_ORDERED_POINTS'
    work = dict(trigger, processed_events=set(trigger['processed_events']))
    staged = []
    _prev_close = None
    for candle in candles:
        if _prev_close is not None:
            work['reference_price'] = _prev_close
        _prev_close = candle.close
        for kind, price, index, _late in alert.recommendation_window_effects(
                work, candle.high, candle.low, candle.close, historical=True):
            if kind == 'AMBIGUOUS':
                return None, 'AMBIGUOUS_INTRACANDLE_ORDER'
            if kind == 'STOP':
                stop = Decimal(terms['stop_loss'])
                stopped_at_open = (candle.open <= stop if work['side'] == 'LONG' else candle.open >= stop)
                if not stopped_at_open:
                    # OHLC cannot prove the observed price of an intraminute
                    # crossing. The first trade is usable only if already through.
                    return None, 'STOP_OBSERVATION_PRICE_UNPROVEN'
                price = alert._paper_stop_fill(work['side'], stop, candle.open)
            staged.append((kind, price, index, candle.open_time))
            if kind in ('INVALIDATE', 'STOP'):
                return tuple(staged), None
            if kind == 'ACTIVATE':
                work['status'] = Status.ACTIVE
                work['processed_events'].add('ACTIVATED')
            if kind == 'TARGET':
                work['processed_events'].add(f'TP{index}_HIT')
                amount = Decimal(terms['targets'][index - 1]['close_percent'])
                # Legacy policy: terminal state follows the stored open
                # result of this share, not the raw remainder (99.999%
                # stores 0.00 and closes; 33.333% x3 stores 0.01 and
                # stays under its declared intention).
                _stored = stored_open_after_shares(remaining, [amount])
                remaining = _stored if _stored is not None else remaining - min(amount, remaining)
                if dust_close_applies(remaining, terms['targets']) or (index == len(terms['targets'])
                        and terms['exit_strategy'] == 'CLOSE_AT_FINAL_TP'
                        and not (declared_remainder_percent(terms['targets']) or 0) > 0):
                    staged.append(('FINAL_TARGET', price, index, candle.open_time))
                    return tuple(staged), None
    # This command's only effect is closure. The ordinary live writer still
    # owns open records; a walk without a terminal effect writes nothing.
    return (), None


def verified_replay_plan(alert, trigger, terms, candles, remaining, effective_start):
    """A first candle that contains no possible effect proves its own suffix.

    If that candle touches any live rule, don't guess which side of the
    eligibility boundary contained the touch. The complete candle is still
    hash-bound as evidence, and no close can be staged on it.
    """
    if terms['profit_stop_active'] or terms['order_type'] == 'STOP_MARKET':
        return None, 'PRICE_PATH_REQUIRES_ORDERED_POINTS'
    if candles[0].open_time < effective_start:
        first = candles[0]
        if tuple(alert.recommendation_window_effects(trigger, first.high, first.low, first.close, historical=True)):
            return None, 'INITIAL_PARTIAL_CANDLE_REQUIRES_ORDERED_POINTS'
        candles = candles[1:]
    return terminal_replay_plan(alert, trigger, terms, candles, remaining)


class StaleRecommendationClosureService:
    """Admin-invoked evidence acquisition, transaction and readback. No direct writer."""

    def __init__(self, lifecycle, provider=None):
        from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider

        self.lifecycle = lifecycle
        self.provider = provider if provider is not None else BinanceHistoricalOhlcvProvider()

    async def close_one(self, rec_id, *, end):
        import asyncio
        from sqlalchemy import select
        from capitalguard.application.services.recommendation_audit_evidence import reconstruct_initial_terms
        from capitalguard.domain.native_spot_paper import is_native_spot_paper_revision
        from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent, RecommendationStatusEnum as Status
        from capitalguard.infrastructure.db.uow import independent_read_session, independent_write_session

        with independent_read_session() as s:
            rec = s.get(Recommendation, rec_id)
            if rec is None:
                return {'status': 'MISSING'}
            if rec.status not in (Status.PENDING, Status.ACTIVE):
                return {'status': 'ALREADY_TERMINAL'}
            if rec.is_shadow or rec.native_order_kind is not None or is_native_spot_paper_revision(rec.native_acceptance_revision):
                return {'status': 'REFUSED', 'reason': 'EXISTING_OWNER_OR_HANDOFF_NOT_COMPLETE'}
            proof, refusal = reconstruct_initial_terms(rec, rec.events)
            if refusal:
                return {'status': 'REFUSED', 'reason': refusal}
        start, terms, _origin = proof
        grid_start = start.replace(second=0, microsecond=0)
        if start >= end:
            return {'status': 'OPEN_NO_COMPLETE_PRICE_WINDOW'}
        market = terms['market']
        if market not in ('Spot', 'Futures'):
            return {'status': 'REFUSED', 'reason': 'ORIGINAL_PRICE_SOURCE_UNPROVEN'}
        try:
            candles, endpoint = await asyncio.to_thread(self.provider.fetch, asset=terms['asset'], market=market,
                                                         interval='1m', start=grid_start, end=end - timedelta(microseconds=1))
        except Exception:
            return {'status': 'REFUSED', 'reason': 'PRICE_PROVIDER_UNAVAILABLE'}
        staged = None
        try:
            with independent_write_session() as s:
                staged = await self.lifecycle.stage_verified_recommendation_closure(s, rec_id, proof, candles, endpoint, end)
                if staged['status'] != 'STAGED':
                    return staged
        except Exception:
            if not staged or staged['status'] != 'STAGED':
                return {'status': 'FAILED', 'reason': 'TRANSACTION_STAGING_FAILED'}
            # An interrupted acknowledgement may mean COMMIT was accepted. Do
            # not retry an unconfirmed commit or send undeduplicated private DMs.
            try:
                with independent_read_session() as s:
                    event = s.scalars(select(RecommendationEvent).where(
                        RecommendationEvent.recommendation_id == rec_id,
                        RecommendationEvent.event_type == 'VERIFIED_REPLAY_CLOSURE',
                    )).one_or_none()
                    if event and event.event_data.get('audit_key') == staged['audit_key']:
                        self._rebuild_after_commit()
                        return {'status': 'CLOSED_COMMIT_RECONCILED', 'audit_key': staged['audit_key']}
            except Exception as exc:
                log.warning('Closure commit readback unavailable: %s', type(exc).__name__)
            return {'status': 'COMMIT_UNCONFIRMED', 'audit_key': staged['audit_key']}
        self._rebuild_after_commit()
        return {'status': 'CLOSED', 'audit_key': staged['audit_key']}

    async def ordered_spot(self, rec_id, *, end, apply_key=None, provider=None):
        """Review/apply in the existing, explicitly owner-invoked reconciliation flow."""
        import asyncio
        import hashlib
        import json
        from dataclasses import replace
        from datetime import timezone
        import requests
        from zipfile import BadZipFile
        from capitalguard.application.services.recommendation_audit_evidence import reconstruct_initial_terms
        from capitalguard.application.services.ordered_spot_reconciliation import (
            BinanceOrderedSpotArchive, OrderedSpotUnavailable, plan_ordered_spot,
        )
        from capitalguard.domain.native_spot_paper import is_native_spot_paper_revision
        from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum as Status
        from capitalguard.infrastructure.db.uow import independent_read_session, independent_write_session

        with independent_read_session() as session:
            rec = session.get(Recommendation, rec_id)
            if rec is None:
                return {'status': 'MISSING'}
            if rec.is_shadow or rec.native_order_kind is not None or is_native_spot_paper_revision(rec.native_acceptance_revision):
                return {'status': 'REFUSED', 'reason': 'EXISTING_OWNER_OR_HANDOFF_NOT_COMPLETE'}
            last = max(rec.events, key=lambda item: item.id, default=None)
            base = {'ref': rec.public_ref, 'market': canonical_market(rec.market),
                    'order_type': rec.order_type.value, 'row_status': rec.status.value,
                    'last_event': last.event_type if last else None,
                    'last_at': (last.event_timestamp.replace(tzinfo=timezone.utc) if last.event_timestamp.utcoffset() is None
                                else last.event_timestamp.astimezone(timezone.utc)).isoformat() if last else None}
            if rec.status not in (Status.PENDING, Status.ACTIVE):
                prior = next((e for e in rec.events if e.event_type == 'VERIFIED_ORDERED_SPOT_RECONCILIATION'
                              and (e.event_data or {}).get('proof_key') == apply_key), None)
                return {**base, 'status': 'ALREADY_RECONCILED' if prior else 'ALREADY_TERMINAL'}
            proof, refusal = reconstruct_initial_terms(rec, rec.events)
            if refusal:
                return {**base, 'status': 'HELD', 'reason': refusal}
            base['eligibility_at'] = proof[0].isoformat()
            destinations = self.lifecycle.ordered_spot_published_destinations(session, rec.id)
            if not destinations or not self.lifecycle.outbox_service:
                return {**base, 'status': 'HELD', 'reason': 'DURABLE_CHANNEL_DELIVERY_UNAVAILABLE'}
            alert = self.lifecycle.alert_service
            trigger = alert.build_trigger_data_from_orm(rec) if alert is not None else None
            if trigger is None:
                return {**base, 'status': 'HELD', 'reason': 'LIVE_TRIGGER_UNAVAILABLE'}
            remaining = rec.open_size_percent

        try:
            replay = await asyncio.to_thread(plan_ordered_spot, alert, trigger, proof[1], remaining,
                                             start=proof[0], end=end, provider=provider or BinanceOrderedSpotArchive())
        except OrderedSpotUnavailable as exc:
            return {**base, 'status': 'HELD', 'reason': str(exc)}
        except (ArithmeticError, UnicodeError, OSError, BadZipFile, requests.RequestException):
            return {**base, 'status': 'HELD', 'reason': 'ORDERED_SPOT_SOURCE_UNVERIFIED'}
        reviewed_identity = [rec_id, base['ref'], proof[2], destinations, replay.key]
        replay = replace(replay, key=hashlib.sha256(json.dumps(reviewed_identity, separators=(',', ':')).encode()).hexdigest())
        if apply_key is None:
            return {**base, 'status': 'REVIEW_REQUIRED', 'proof_key': replay.key,
                    'destinations': destinations,
                    'effects': [(e.kind, e.target, e.trade.observed_at.isoformat(), str(e.trade.price), e.trade.sequence)
                                for e in replay.effects], 'archives': replay.archives}
        if apply_key != replay.key:
            return {**base, 'status': 'HELD', 'reason': 'REVIEWED_EVIDENCE_CHANGED'}
        staged = None
        try:
            with independent_write_session() as session:
                staged = self.lifecycle.stage_ordered_spot_reconciliation(session, rec_id, proof, replay, reviewed_destinations=destinations)
        except Exception:
            # A commit acknowledgement may be interrupted. Owner can use the
            # same key to read back a committed proof, not issue another plan.
            return {**base, 'status': 'COMMIT_UNCONFIRMED' if staged and staged.get('status') == 'STAGED' else 'FAILED'}
        if staged['status'] != 'STAGED':
            return {**base, **staged}
        self._rebuild_after_commit()
        return {**base, 'status': 'RECONCILED', 'audit_key': staged['audit_key']}

    def _rebuild_after_commit(self):
        if self.lifecycle.alert_service:
            try:
                self.lifecycle.alert_service.schedule_rebuild_index()
            except Exception as exc:
                # A confirmed closure must not be returned as a failed write.
                log.warning('Closure index rebuild scheduling failed after commit: %s', type(exc).__name__)
