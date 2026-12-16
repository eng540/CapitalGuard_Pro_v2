"""Best-effort, bounded diagnostics for one admitted native Spot probe."""
from contextlib import contextmanager
from contextvars import ContextVar
from enum import Enum
from threading import Lock
import time


class Receipt(str, Enum):
    WS_REJECTED = 'ws_rejected'
    WS_ANCHOR_INCOMPLETE = 'ws_anchor_incomplete'
    REST_REJECTED = 'rest_rejected'
    WS_REST_UNVERIFIED = 'ws_rest_unverified'
    VERIFIED = 'verified'
    UNCONFIRMED = 'unconfirmed'


class Coverage(str, Enum):
    EXTENSION_REJECTED = 'extension_rejected'
    POINTS_UNAVAILABLE = 'points_unavailable'
    FENCE_ABSENT = 'fence_absent'
    FENCE_OUTSIDE_PAGE = 'fence_outside_page'
    FENCE_NO_SUFFIX = 'fence_no_suffix'
    FENCE_MISMATCH = 'fence_mismatch'
    PREFIX_UNPROVEN = 'prefix_unproven'
    RECOVERED = 'recovered'
    FENCE_COMMITTED = 'fence_committed'
    CUT_STAGED = 'cut_staged'


class Match(str, Enum):
    SCOPE_HELD = 'scope_held'
    NO_ELIGIBLE_ENTRY = 'no_eligible_entry'
    EXACT_TOUCH_STAGED = 'exact_touch_staged'
    ORDERED_CROSS_STAGED = 'ordered_cross_staged'


class Write(str, Enum):
    FENCE_REFUSED = 'fence_refused'
    WRITER_BUSY = 'writer_busy'
    SQL_UNCONFIRMED = 'sql_unconfirmed'
    ACTIVATION_COMMIT_CONFIRMED = 'activation_commit_confirmed'
    NO_ACTIVATION_COMMIT = 'no_activation_commit'


class ProbeTrace:
    def __init__(self, eligible, *, observation_deadline=None, batch_start_ns=None):
        self.observation_deadline = observation_deadline
        self.batch_start_ns = batch_start_ns
        self.committed_effects = []
        self._singleton = eligible is not None and len(eligible) == 1
        self._multi = eligible is not None and len(eligible) > 1
        self._seen = set()
        self._lock = Lock()
        self._verified_socket = None
        self._write_unconfirmed = False
        self._fence_refused = False
        self._followup = False

    def mark_verified_socket(self, socket):
        # Only after the corroborating REST stream has fully exited.
        self._verified_socket = socket

    def has_verified_transport(self):
        return self._verified_socket is not None

    def verified_transport_settled(self):
        # If sampled, a context unwinding without a closed protocol is not proof.
        return self._verified_socket is None or getattr(self._verified_socket, 'closed', None) is True

    def write_settled(self):
        with self._lock:
            return not self._write_unconfirmed

    def fence_refused(self):
        with self._lock:
            return self._fence_refused

    def followup_needed(self):
        with self._lock:
            return self._followup

    def note(self, verdict):
        with self._lock:
            # Internal admission evidence must survive multi-candidate log redaction.
            if (verdict is Coverage.CUT_STAGED or verdict is Coverage.FENCE_COMMITTED
                    or verdict is Write.ACTIVATION_COMMIT_CONFIRMED):
                self._followup = True
            if verdict is Write.FENCE_REFUSED:
                self._fence_refused = True
            if verdict is Write.SQL_UNCONFIRMED:
                self._write_unconfirmed = True
            if type(verdict) is Receipt or (self._singleton and type(verdict) in (Coverage, Match, Write)):
                self._seen.add(verdict)

    def summary(self):
        with self._lock:
            seen = frozenset(self._seen)
        def labels(category):
            return '+'.join(label.value for label in category if label in seen) or 'not_observed'
        return (labels(Receipt), *(('multi_candidate',) * 3 if self._multi else
                                   tuple(labels(category) for category in (Coverage, Match, Write))))


_ACTIVE = ContextVar('native_spot_probe_trace', default=None)


def note(verdict):
    trace = _ACTIVE.get()
    if trace is not None:
        trace.note(verdict)


_ACTIVATION_STAGED = ContextVar('native_spot_activation_staged', default=False)


def note_activation(exact_touch):
    if _ACTIVE.get() is not None:
        _ACTIVATION_STAGED.set(True)
        note(Match.EXACT_TOUCH_STAGED if exact_touch else Match.ORDERED_CROSS_STAGED)


_TIMED_EFFECTS = ContextVar('native_spot_timed_effects', default=None)


def effect_timing_ns():
    try:
        return time.monotonic_ns()
    except Exception:
        return None  # clock sampling is not a prerequisite for the market or writer


def note_timed_effect(kind, observation):
    staged = _TIMED_EFFECTS.get()
    if staged is None:
        return
    try:
        stamp = effect_timing_ns()
        if stamp is not None:
            staged.append((kind, observation.sequence, observation.venue_ts_us, stamp))
    except Exception:
        return  # do not turn a diagnostic sample failure into a ledger rollback


@contextmanager
def timed_effect_savepoint():
    # Scope this inside the outer transaction and outside its SQL savepoint;
    # a rolled back savepoint must never emit a confirmed effect sample.
    parent = _TIMED_EFFECTS.get()
    if parent is None:
        yield
        return
    child = []
    token = _TIMED_EFFECTS.set(child)
    try:
        yield
        try:
            parent.extend(child)
        except Exception:
            child.clear()  # the savepoint succeeded even if diagnostics could not advance
    finally:
        _TIMED_EFFECTS.reset(token)


@contextmanager
def timed_effect_write_scope(write_scope, item_id):
    trace = _ACTIVE.get()
    if not isinstance(trace, ProbeTrace) or trace.batch_start_ns is None:
        with write_scope() as session:
            yield session
        return
    captured = []
    token = _TIMED_EFFECTS.set(captured)
    apply_start = effect_timing_ns()
    try:
        with write_scope() as session:
            yield session
        if captured and apply_start is not None:
            # The scope exited normally, after its existing commit. A raised
            # or ambiguous commit does not emit a committed timing sample.
            try:
                committed_at = effect_timing_ns()
                if committed_at is not None:
                    trace.committed_effects.append((item_id, apply_start, committed_at, tuple(captured)))
            except Exception:
                captured.clear()  # the successful write scope remains successful
    finally:
        _TIMED_EFFECTS.reset(token)
