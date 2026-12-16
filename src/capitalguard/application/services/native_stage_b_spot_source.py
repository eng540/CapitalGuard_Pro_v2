"""Bound an offline Spot evidence batch to a separately observed trade head.

This consumes captured public payloads. It does not connect a socket, fetch a
page, supply credentials, or attest acceptance clocks from a machine clock.
"""
from dataclasses import dataclass

from capitalguard.application.services.native_stage_b_input import parse_stage_b_trade
from capitalguard.application.services.native_stage_b_recovery import StageBSeries
from capitalguard.application.services.native_stage_b_spot import SpotEvidenceAnchor, SpotObservedHorizon


@dataclass(frozen=True)
class SpotClockBound:
    item_id: int
    revision: str
    generation: int
    earliest_us: int
    latest_us: int


class BoundedSpotEvidenceSource:
    """One symbol/generation at a time, with no recovery beyond one retained page."""
    MAX_PAGE_ROWS = 500

    def __init__(self, symbol: str, generation: int):
        self.series = StageBSeries('binance-spot-individual-trade', 'Spot', symbol, 'TRADE', generation)
        self._head = None
        self._observed = {}
        self._invalid = False

    @staticmethod
    def normalize_row(series, *, sequence, micros, price):
        """One normalized individual-trade row, or None. Shared by the live
        observer and the continuous reader's platform-page recovery so both
        apply exactly the same validation."""
        if (type(sequence) is not int or type(micros) is not int
                or not 10**15 <= micros < 10**17):
            return None
        ms_row = dict(kind='INDIVIDUAL_TRADE', source=series.source, market='Spot', symbol=series.symbol,
                      id=sequence, venue_time=micros // 1000, time_unit='ms', price=price)
        if parse_stage_b_trade(series=series, row=ms_row) is None:
            return None
        return {**ms_row, 'venue_time': micros, 'time_unit': 'us'}

    def _normalize(self, *, sequence, micros, price):
        return self.normalize_row(self.series, sequence=sequence, micros=micros, price=price)

    def observe_stream_trade(self, payload, *, generation: int, time_unit: str) -> bool:
        """Only raw WS trades can advance the horizon; REST never writes it."""
        if (type(generation) is not int or generation != self.series.generation or time_unit != 'us'
                or not isinstance(payload, dict) or payload.get('e') != 'trade'
                or payload.get('s') != self.series.symbol):
            return False
        row = self._normalize(sequence=payload.get('t'), micros=payload.get('T'), price=payload.get('p'))
        if row is None:
            return False
        previous = self._observed.get(row['id'])
        if previous is not None and previous != row:
            self._head = None
            self._invalid = True
            return False
        if self._head is not None:
            if (row['id'] < self._head['id'] or row['venue_time'] < self._head['venue_time']
                    or (row['id'] == self._head['id'] and row != self._head)):
                # Contradictory identity: this generation is no longer usable.
                self._head = None
                self._invalid = True
                return False
        if self._invalid:
            return False
        self._head = row
        self._observed[row['id']] = row
        cutoff = row['id'] - self.MAX_PAGE_ROWS + 1
        self._observed = {key: value for key, value in self._observed.items() if key >= cutoff}
        return True

    def snapshot(self, *, anchor, clock, fetch_recent):
        """Return a verified page limited to the independently snapshotted horizon.

        The caller still must prove the original eligibility bracket and match
        the immutable checkpoint. A short REST page proves no historical coverage
        outside itself. A new source instance needs a new observed horizon.
        """
        if (not isinstance(anchor, SpotEvidenceAnchor) or not isinstance(clock, SpotClockBound)
                or anchor.market != 'Spot'
                or anchor.symbol != self.series.symbol or anchor.generation != self.series.generation
                or (clock.item_id, clock.revision, clock.generation) != (anchor.item_id, anchor.revision, anchor.generation)
                or type(clock.earliest_us) is not int or type(clock.latest_us) is not int
                or not 0 < clock.earliest_us <= clock.latest_us):
            return None
        continuity = self.verify_recent(fetch_recent)
        if continuity is None:
            return None
        through, ordered = continuity
        return SpotObservedHorizon(self.series, through, clock.earliest_us, clock.latest_us), ordered

    def verify_recent(self, fetch_recent):
        """Verify transport continuity only; this does not confer acceptance authority."""
        horizon = self.freeze_horizon()
        if horizon is None:
            return None
        return self.verify_frozen_page(horizon, fetch_recent(self.series.symbol, self.MAX_PAGE_ROWS))

    def freeze_horizon(self):
        if self._head is None or self._invalid:
            return None
        return self._head, self._observed.copy()

    def verify_frozen_page(self, horizon, page):
        if horizon is None or self._invalid:
            return None
        head, observed = horizon
        if not isinstance(page, (tuple, list)) or not 1 <= len(page) <= self.MAX_PAGE_ROWS:
            return None
        rows = {}
        for raw in page:
            if not isinstance(raw, dict):
                return None
            row = self._normalize(sequence=raw.get('id'), micros=raw.get('time'), price=raw.get('price'))
            if row is None:
                return None
            if row['id'] > head['id']:
                continue
            if rows.setdefault(row['id'], row) != row:
                return None
        if rows.get(head['id']) != head or self._invalid:
            return None
        first = min(rows)
        if any(first <= key <= head['id'] and rows.get(key) != reference
               for key, reference in observed.items()):
            return None
        ordered = tuple(rows[i] for i in sorted(rows))
        if any(new['id'] != old['id'] + 1 or new['venue_time'] < old['venue_time']
               for old, new in zip(ordered, ordered[1:])):
            return None
        return head['id'], ordered
