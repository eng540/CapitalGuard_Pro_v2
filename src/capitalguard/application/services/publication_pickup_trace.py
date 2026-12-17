"""One-shot, lab-scoped timing on the existing publication worker.

No query, write, extra wake, send or periodic task. Missing data is not zero.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import Lock
from time import monotonic_ns


@dataclass(frozen=True)
class Stamp:
    tick: int
    utc: str


def pickup_stamp() -> Stamp:
    return Stamp(monotonic_ns(), datetime.now(timezone.utc).isoformat())


@dataclass
class PickupScan:
    submitted: Stamp = field(default_factory=pickup_stamp)
    thread_started: Stamp | None = None
    query_started: Stamp | None = None
    rows_read: Stamp | None = None


class PickupTrace:
    """Keep at most one eligible committed row, for at most five minutes."""
    ttl_ns = 300 * 1_000_000_000

    def __init__(self, channel: int):
        self.channel = channel
        self.row_id: int | None = None
        self.stamps: dict[str, Stamp] = {}
        self.finished = False
        self._guard = Lock()  # only the opted-in path uses this

    def wants(self, channel: int) -> bool:
        return channel == self.channel and self.row_id is None and not self.finished

    def producer_committed(self, row_id: int, flushed: Stamp) -> None:
        with self._guard:
            if self.finished or self.row_id is not None:
                return
            self.stamps = {'row_flushed': flushed, 'outer_commit_observed': pickup_stamp()}
            self.row_id = row_id

    def scan(self) -> PickupScan | None:
        if self.row_id is not None and monotonic_ns() - self.stamps['outer_commit_observed'].tick > self.ttl_ns:
            self.discard_if(self.row_id)
        return None if self.finished else PickupScan()

    def discard_if(self, row_id: int) -> dict[str, Stamp]:
        with self._guard:
            if self.row_id != row_id:
                return {}
            stamps = self.stamps
            self.finished, self.row_id, self.stamps = True, None, {}
            return stamps

    def seen(self, row_id: int, scan: PickupScan | None) -> None:
        if self.row_id != row_id or scan is None:
            return
        points = {'scan_submitted': scan.submitted, 'scan_started': scan.thread_started,
                  'search_started': scan.query_started, 'candidate_observed': scan.rows_read}
        self.stamps.update({name: value for name, value in points.items() if value is not None})

    def mark(self, row_id: int, name: str) -> None:
        if self.row_id == row_id:
            self.stamps[name] = pickup_stamp()

    def result(self, row_id: int) -> dict | None:
        stamps = self.discard_if(row_id)
        if not stamps:
            return None
        intervals = {
            'flush_to_outer_commit': ('row_flushed', 'outer_commit_observed'),
            'outer_commit_to_scan': ('outer_commit_observed', 'scan_submitted'),
            'scan_executor_queue': ('scan_submitted', 'scan_started'),
            'scanner_before_query': ('scan_started', 'search_started'),
            'scan_sql': ('search_started', 'candidate_observed'),
            'candidate_to_dispatch': ('candidate_observed', 'entity_load_started'),
            'entity_load': ('entity_load_started', 'entity_loaded'),
            'entity_to_claim_sql': ('entity_loaded', 'claim_started'),
            'claim_sql': ('claim_started', 'claim_sql_returned'),
            'claim_commit': ('claim_sql_returned', 'claim_committed'),
            'outer_commit_to_claim': ('outer_commit_observed', 'claim_committed'),
        }
        elapsed = {}
        for label, (left, right) in intervals.items():
            if left in stamps and right in stamps:
                delta = stamps[right].tick - stamps[left].tick
                if delta >= 0:  # an already-active scan can start before this commit
                    elapsed[label] = delta // 1000
        return {'delivery_id': row_id, 'schema': 1,
                'status': 'MEASURED' if 'outer_commit_to_claim' in elapsed and 'scan_sql' in elapsed else 'INCOMPLETE',
                'scan_already_active_at_commit': ('scan_submitted' in stamps and
                    stamps['scan_submitted'].tick < stamps['outer_commit_observed'].tick),
                'utc': {name: stamp.utc for name, stamp in stamps.items()}, 'elapsed_us': elapsed}
