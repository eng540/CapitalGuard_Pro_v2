"""Selective hierarchical recovery: durable gap entity + proof plan.

Implements sections 3, 4.2 and 4.4 of the approved final architecture
audit (2026-12-31), replacing full catch-up as the default.  Pure domain
logic: no I/O, no evaluation engine, no lifecycle/financial rule change.

Invariants enforced here, not by convention:

* A gap is a half-open interval ``[start, end_exclusive)`` in agg ids
  (and approximately in time).  Unknown end stays unknown until a first
  tick / head check proves it.
* State machine ``SUSPECTED -> OPEN -> CAPTURING -> CAPTURED_UNVERIFIED
  -> VERIFIED_READY -> EVALUATING -> CLOSED_PROVEN | CLOSED_NO_EFFECT |
  UNPROVABLE``.  Evaluation is reachable only from ``VERIFIED_READY``.
* ``UNPROVABLE`` only on proven absence (repeated), retention expiry
  with no self-archive / lawful source, or an unresolvable conflict.
  A transport failure, budget limit or slowness never closes a gap.
* A final candle excludes a period only when it is proven free of
  *every* influencer for every affected recommendation under its
  governing path (section 3.5).  Anything else is ambiguous and needs
  aggTrades for that period only, with predecessor/successor context.
* Evidence is captured oldest / nearest retention deadline first,
  before any evaluation; financial decisiveness only breaks ties
  after the retention deadline.
* No result is invented: ambiguous, held and unprovable outcomes are
  named states, never a fabricated price or disposition.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Iterable, Optional, Sequence


class RecoveryError(ValueError):
    """A named refusal: the requested transition/claim is not proven."""


# ---------------------------------------------------------------- states

class GapState(str, Enum):
    SUSPECTED = "SUSPECTED"
    OPEN = "OPEN"
    CAPTURING = "CAPTURING"
    CAPTURED_UNVERIFIED = "CAPTURED_UNVERIFIED"
    VERIFIED_READY = "VERIFIED_READY"
    EVALUATING = "EVALUATING"
    CLOSED_PROVEN = "CLOSED_PROVEN"
    CLOSED_NO_EFFECT = "CLOSED_NO_EFFECT"
    UNPROVABLE = "UNPROVABLE"


TERMINAL_STATES = frozenset({
    GapState.CLOSED_PROVEN, GapState.CLOSED_NO_EFFECT, GapState.UNPROVABLE,
})

_ALLOWED: dict[GapState, frozenset] = {
    GapState.SUSPECTED: frozenset({GapState.OPEN, GapState.UNPROVABLE}),
    GapState.OPEN: frozenset({GapState.CAPTURING, GapState.UNPROVABLE}),
    # Capture may fall back to OPEN when a fetch fails (transport), and
    # may re-enter CAPTURING; it may never skip verification.
    GapState.CAPTURING: frozenset({
        GapState.OPEN, GapState.CAPTURED_UNVERIFIED, GapState.UNPROVABLE}),
    GapState.CAPTURED_UNVERIFIED: frozenset({
        GapState.CAPTURING, GapState.VERIFIED_READY, GapState.UNPROVABLE}),
    GapState.VERIFIED_READY: frozenset({
        GapState.EVALUATING, GapState.CAPTURING, GapState.UNPROVABLE}),
    # A held evaluation returns to VERIFIED_READY with a named reason;
    # it does not close and does not invent a disposition.
    GapState.EVALUATING: frozenset({
        GapState.VERIFIED_READY, GapState.CLOSED_PROVEN,
        GapState.CLOSED_NO_EFFECT, GapState.UNPROVABLE}),
    GapState.CLOSED_PROVEN: frozenset(),
    GapState.CLOSED_NO_EFFECT: frozenset(),
    GapState.UNPROVABLE: frozenset(),
}


class GapCause(str, Enum):
    ID_JUMP = "id_jump"
    DISCONNECT = "disconnect"
    RESTART = "restart"
    LOCAL_DROP = "local_drop"
    SOURCE_CONFLICT = "source_conflict"


class UnprovableReason(str, Enum):
    PROVEN_ABSENT_REPEATED = "proven_absent_repeated"
    RETENTION_EXPIRED_NO_ARCHIVE = "retention_expired_no_archive"
    UNRESOLVABLE_CONFLICT = "unresolvable_conflict"


# Repeated proven absence: one empty answer is not proof (section 4.2
# keeps the existing discipline of three proven absences).
MIN_ABSENCE_PROOFS = 3
# Safe assumed retention horizon until 24h vs 48h is proven live.
DEFAULT_RETENTION_MS = 24 * 60 * 60 * 1000


@dataclass(frozen=True)
class AbsenceEvidence:
    """Evidence offered to close a gap as UNPROVABLE.

    ``transport_failure`` is deliberately representable so callers must
    pass it explicitly -- and it is always refused as a closing reason.
    """
    reason: Optional[UnprovableReason] = None
    proven_absent_count: int = 0
    retention_expired: bool = False
    self_archive_available: bool = False
    lawful_source_available: bool = False
    transport_failure: bool = False
    # A bare conflict assertion is not proof: the caller must attest a
    # proven, unresolvable conflict (e.g. quarantined duplicate ids
    # with differing fingerprints from governing sources).
    conflict_proven: bool = False

    def validate(self) -> UnprovableReason:
        if self.transport_failure or self.reason is None:
            raise RecoveryError(
                "unprovable_refused: transport failure / budget / slowness "
                "never closes a gap")
        if self.reason is UnprovableReason.PROVEN_ABSENT_REPEATED:
            if self.proven_absent_count < MIN_ABSENCE_PROOFS:
                raise RecoveryError(
                    "unprovable_refused: proven absence requires "
                    f">={MIN_ABSENCE_PROOFS} repeated proofs, got "
                    f"{self.proven_absent_count}")
        elif self.reason is UnprovableReason.RETENTION_EXPIRED_NO_ARCHIVE:
            if not self.retention_expired:
                raise RecoveryError(
                    "unprovable_refused: retention not proven expired")
            if self.self_archive_available or self.lawful_source_available:
                raise RecoveryError(
                    "unprovable_refused: archive/lawful source exists; "
                    "capture from it instead")
        elif self.reason is UnprovableReason.UNRESOLVABLE_CONFLICT:
            if not self.conflict_proven:
                raise RecoveryError(
                    "unprovable_refused: conflict not proven; a bare "
                    "assertion never closes a gap")
        return self.reason


@dataclass
class MarketGap:
    venue: str
    market: str
    symbol: str
    cause: GapCause
    start_agg_id: Optional[int] = None       # first missing id, inclusive
    end_agg_id_exclusive: Optional[int] = None  # None = end unknown yet
    start_time_ms: Optional[int] = None
    end_time_ms_exclusive: Optional[int] = None
    state: GapState = GapState.SUSPECTED
    retention_deadline_ms: Optional[int] = None
    financial_decisiveness: int = 0          # higher = more decisive
    origin_ids: tuple = ()                   # merged-away gap ids
    gap_id: Optional[int] = None
    unprovable_reason: Optional[UnprovableReason] = None
    held_reason: Optional[str] = None
    disposition: Optional[str] = None        # proven evaluation outcome
    history: list = field(default_factory=list)

    def __post_init__(self):
        if (self.start_agg_id is not None
                and self.end_agg_id_exclusive is not None
                and self.end_agg_id_exclusive <= self.start_agg_id):
            raise RecoveryError("gap interval must be non-empty half-open")
        if (self.start_time_ms is not None
                and self.end_time_ms_exclusive is not None
                and self.end_time_ms_exclusive <= self.start_time_ms):
            raise RecoveryError("gap time interval must be non-empty half-open")
        if self.retention_deadline_ms is None and self.start_time_ms is not None:
            self.retention_deadline_ms = self.start_time_ms + DEFAULT_RETENTION_MS

    @property
    def scope(self) -> tuple:
        return (self.venue, self.market, self.symbol)

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def end_known(self) -> bool:
        return self.end_agg_id_exclusive is not None

    def extend(self, *, end_agg_id_exclusive: Optional[int] = None,
               end_time_ms_exclusive: Optional[int] = None) -> None:
        """Growth updates the end only; a gap never shrinks silently."""
        if self.is_terminal:
            raise RecoveryError("terminal gap cannot be extended")
        if end_agg_id_exclusive is not None:
            if (self.end_agg_id_exclusive is not None
                    and end_agg_id_exclusive < self.end_agg_id_exclusive):
                raise RecoveryError("gap end cannot move backwards")
            if (self.start_agg_id is not None
                    and end_agg_id_exclusive <= self.start_agg_id):
                raise RecoveryError("gap end must exceed start")
            self.end_agg_id_exclusive = end_agg_id_exclusive
        if end_time_ms_exclusive is not None:
            if (self.end_time_ms_exclusive is not None
                    and end_time_ms_exclusive < self.end_time_ms_exclusive):
                raise RecoveryError("gap time end cannot move backwards")
            self.end_time_ms_exclusive = end_time_ms_exclusive
        if self.retention_deadline_ms is None and self.start_time_ms is not None:
            self.retention_deadline_ms = self.start_time_ms + DEFAULT_RETENTION_MS

    def overlaps(self, other: "MarketGap") -> bool:
        if self.scope != other.scope:
            return False
        a_lo, a_hi = self.start_agg_id, self.end_agg_id_exclusive
        b_lo, b_hi = other.start_agg_id, other.end_agg_id_exclusive
        if None in (a_lo, b_lo):
            return True  # unknown bound: treat as overlapping, merge-safe
        a_hi = a_hi if a_hi is not None else float("inf")
        b_hi = b_hi if b_hi is not None else float("inf")
        return a_lo < b_hi and b_lo < a_hi

    def merge(self, other: "MarketGap") -> "MarketGap":
        """Union of overlapping gaps, keeping an origin record."""
        if self.scope != other.scope:
            raise RecoveryError("cannot merge gaps of different scopes")
        if self.is_terminal or other.is_terminal:
            raise RecoveryError("cannot merge a terminal gap")
        if not self.overlaps(other):
            raise RecoveryError("gaps do not overlap")
        starts = [x for x in (self.start_agg_id, other.start_agg_id)
                  if x is not None]
        ends = [self.end_agg_id_exclusive, other.end_agg_id_exclusive]
        t_starts = [x for x in (self.start_time_ms, other.start_time_ms)
                    if x is not None]
        t_ends = [self.end_time_ms_exclusive, other.end_time_ms_exclusive]
        deadlines = [x for x in (self.retention_deadline_ms,
                                 other.retention_deadline_ms) if x is not None]
        # Earliest non-terminal state governs: merged evidence must be
        # re-captured/re-verified for the union, never assumed.
        order = [GapState.SUSPECTED, GapState.OPEN, GapState.CAPTURING,
                 GapState.CAPTURED_UNVERIFIED, GapState.VERIFIED_READY,
                 GapState.EVALUATING]
        state = min((self.state, other.state), key=order.index)
        if state is GapState.EVALUATING:
            state = GapState.VERIFIED_READY
        origins = tuple(dict.fromkeys(
            (*self.origin_ids, *other.origin_ids,
             *([other.gap_id] if other.gap_id is not None else []))))
        return MarketGap(
            venue=self.venue, market=self.market, symbol=self.symbol,
            cause=self.cause,
            start_agg_id=min(starts) if starts else None,
            end_agg_id_exclusive=(None if None in ends else max(ends)),
            start_time_ms=min(t_starts) if t_starts else None,
            end_time_ms_exclusive=(None if None in t_ends else max(t_ends)),
            state=state,
            retention_deadline_ms=min(deadlines) if deadlines else None,
            financial_decisiveness=max(self.financial_decisiveness,
                                       other.financial_decisiveness),
            origin_ids=origins, gap_id=self.gap_id)

    def transition(self, to: GapState, *, at_ms: Optional[int] = None,
                   absence: Optional[AbsenceEvidence] = None,
                   disposition: Optional[str] = None,
                   held_reason: Optional[str] = None,
                   proof_plan: Optional["ProofPlan"] = None) -> None:
        if to not in _ALLOWED[self.state]:
            raise RecoveryError(
                f"illegal gap transition {self.state.value} -> {to.value}")
        if to is GapState.OPEN and self.state is GapState.SUSPECTED:
            pass  # confirmation of a suspected gap needs no evidence here
        if to is GapState.CAPTURING and not self.end_known \
                and self.end_time_ms_exclusive is None:
            raise RecoveryError(
                "cannot capture a gap whose end is still unknown; "
                "prove the end (first tick / head check) first")
        if to is GapState.EVALUATING and self.state is not GapState.VERIFIED_READY:
            raise RecoveryError("evaluation requires VERIFIED_READY evidence")
        if to is GapState.UNPROVABLE:
            if absence is None:
                raise RecoveryError(
                    "unprovable_refused: absence evidence required")
            self.unprovable_reason = absence.validate()
        if to is GapState.CLOSED_PROVEN:
            if not disposition:
                raise RecoveryError(
                    "closed_proven requires a proven evaluation disposition; "
                    "no invented result")
            self.disposition = disposition
        if to is GapState.CLOSED_NO_EFFECT:
            if proof_plan is None or not proof_plan.all_excluded_no_effect:
                raise RecoveryError(
                    "closed_no_effect requires a proof plan whose every "
                    "period is excluded with proven absence of influencers")
            self.disposition = disposition or "no_effect_proven"
        if to is GapState.VERIFIED_READY and held_reason:
            self.held_reason = held_reason
        self.history.append((self.state.value, to.value, at_ms))
        self.state = to

    def assert_evaluable(self) -> None:
        if self.state is not GapState.VERIFIED_READY:
            raise RecoveryError(
                f"evaluation refused: gap is {self.state.value}, "
                "only VERIFIED_READY evidence may be evaluated")

    def priority_key(self, now_ms: int) -> tuple:
        """Retention deadline first (overdue first), then decisiveness."""
        deadline = self.retention_deadline_ms
        overdue = 0 if (deadline is not None and deadline <= now_ms) else 1
        return (overdue, deadline if deadline is not None else float("inf"),
                -self.financial_decisiveness,
                self.start_time_ms if self.start_time_ms is not None
                else float("inf"))


def order_gaps(gaps: Iterable[MarketGap], now_ms: int) -> list:
    """Capture/evaluation order: nearest retention deadline, then
    financial decisiveness.  Terminal gaps are not work."""
    return sorted((g for g in gaps if not g.is_terminal),
                  key=lambda g: g.priority_key(now_ms))


def retention_escalation(gap: MarketGap, now_ms: int,
                         warn_within_ms: int = 60 * 60 * 1000) -> Optional[str]:
    """Owner escalation when a deadline nears without capture."""
    if gap.is_terminal or gap.retention_deadline_ms is None:
        return None
    if gap.state in (GapState.CAPTURED_UNVERIFIED, GapState.VERIFIED_READY,
                     GapState.EVALUATING):
        return None  # evidence already captured
    remaining = gap.retention_deadline_ms - now_ms
    if remaining <= 0:
        return "retention_deadline_passed_uncaptured"
    if remaining <= warn_within_ms:
        return "retention_deadline_near_uncaptured"
    return None


# ------------------------------------------------------------- influencers

class PathKind(str, Enum):
    SCALAR = "scalar"        # range reaching the level is the touch
    PLAN = "plan"            # exact print at leg/edge price required
    NATIVE = "native"        # LIMIT exact print; BREAKOUT strict crossing
    HISTORICAL = "historical"


class InfluencerKind(str, Enum):
    ENTRY_LIMIT = "entry_limit"
    ENTRY_STOP_MARKET = "entry_stop_market"
    ENTRY_MARKET = "entry_market"
    ZONE_EDGE = "zone_edge"
    WEIGHTED_LEG = "weighted_leg"
    TARGET = "target"
    STOP = "stop"
    INVALIDATION = "invalidation"        # stop before activation
    TARGET_BEFORE_ENTRY = "target_before_entry"
    TRAILING = "trailing"
    BREAKEVEN = "breakeven"
    FIXED_EXIT = "fixed_exit"
    CANDLE_CLOSE = "candle_close"
    MANUAL = "manual"
    EXPIRY = "expiry"
    CREATION = "creation"
    EDIT = "edit"


# Kinds a candle can never prove or exclude on price range alone:
# intent / confirmed-quote / administrative facts live in their own
# dated records (section 3.4).
_NEVER_CANDLE_KINDS = frozenset({
    InfluencerKind.ENTRY_MARKET, InfluencerKind.MANUAL,
    InfluencerKind.CREATION, InfluencerKind.EDIT,
})
_EXACT_PRINT_KINDS = frozenset({
    InfluencerKind.ZONE_EDGE, InfluencerKind.WEIGHTED_LEG,
})


def _dec(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise RecoveryError(f"not a decimal price: {value!r}")
    if not number.is_finite():
        raise RecoveryError(f"not a finite price: {value!r}")
    return number


@dataclass(frozen=True)
class Influencer:
    """One thing that could change state/result/timing/price."""
    kind: InfluencerKind
    recommendation_id: str
    level: Optional[Decimal] = None
    # First-crossing price matters financially (e.g. STOP_MARKET entry
    # price feeding profit/BreakEven/trailing): a candle range alone
    # does not prove it unless the candle opened beyond the level.
    price_outcome_matters: bool = False
    # Trailing parameters (kind=TRAILING): distance and proven peak /
    # current stop at period start; None peak = start state unknown.
    trailing_distance: Optional[Decimal] = None
    trailing_peak: Optional[Decimal] = None
    trailing_stop: Optional[Decimal] = None
    direction: str = "LONG"              # LONG | SHORT
    # Administrative boundary inside time (expiry/creation/edit/manual).
    at_time_ms: Optional[int] = None
    # Candle-close condition: required close side, e.g. ("<=", level).
    close_op: Optional[str] = None

    def __post_init__(self):
        if self.level is not None:
            object.__setattr__(self, "level", _dec(self.level))
        for name in ("trailing_distance", "trailing_peak", "trailing_stop"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _dec(value))

    @property
    def requires_exact_print(self) -> bool:
        return self.kind in _EXACT_PRINT_KINDS


@dataclass(frozen=True)
class RecommendationSnapshot:
    """Proven start state + dated conditions for one recommendation.

    Every flag defaults to *unproven*: exclusion must be earned.
    """
    recommendation_id: str
    path: PathKind
    influencers: tuple = ()
    start_state_proven: bool = False
    conditions_versioned_throughout: bool = False
    external_events_resolved: bool = False
    terminal_at_ms: Optional[int] = None  # proven terminal moment


@dataclass(frozen=True)
class Candle:
    venue: str
    market: str
    symbol: str
    start_ms: int
    end_ms_exclusive: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    is_final: bool
    price_type: str = "TRADE"            # governing: last trade only

    def __post_init__(self):
        for name in ("open", "high", "low", "close", "volume"):
            object.__setattr__(self, name, _dec(getattr(self, name)))
        if self.end_ms_exclusive <= self.start_ms:
            raise RecoveryError("candle interval must be non-empty half-open")

    @property
    def scope(self) -> tuple:
        return (self.venue, self.market, self.symbol)

    def ohlc_consistent(self) -> bool:
        return (self.low <= min(self.open, self.close)
                and max(self.open, self.close) <= self.high
                and self.low <= self.high)

    def fingerprint(self) -> str:
        canonical = json.dumps({
            "venue": self.venue, "market": self.market,
            "symbol": self.symbol, "start": self.start_ms,
            "end": self.end_ms_exclusive, "price_type": self.price_type,
            "o": format(self.open.normalize(), "f"),
            "h": format(self.high.normalize(), "f"),
            "l": format(self.low.normalize(), "f"),
            "c": format(self.close.normalize(), "f"),
            "v": format(self.volume.normalize(), "f"),
            "final": self.is_final,
        }, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()


class PeriodClass(str, Enum):
    EXCLUDED_NO_EFFECT = "excluded_no_effect"   # final candle proof
    CANDLE_PROVEN = "candle_proven"             # single settled event
    STATE_FOLD = "state_fold"                   # proven state change only
    AMBIGUOUS_NEEDS_AGG = "ambiguous_needs_agg"
    AFTER_TERMINAL = "after_terminal"           # recommendation already over


@dataclass(frozen=True)
class PeriodVerdict:
    start_ms: int
    end_ms_exclusive: int
    classification: PeriodClass
    reasons: tuple = ()
    touched: tuple = ()                  # InfluencerKind values touched
    candle_fingerprint: Optional[str] = None
    # For STATE_FOLD trailing: proven new peak and candidate stop.
    folded_peak: Optional[Decimal] = None
    folded_stop: Optional[Decimal] = None
    proven_price: Optional[Decimal] = None  # e.g. open beyond level
    # Which recommendation the single proven influencer belongs to,
    # so the existing engine can apply exactly that event.
    recommendation_id: Optional[str] = None


_UP_KINDS_LONG = frozenset({
    InfluencerKind.ENTRY_STOP_MARKET, InfluencerKind.TARGET,
    InfluencerKind.TARGET_BEFORE_ENTRY, InfluencerKind.BREAKEVEN})
_DOWN_KINDS_LONG = frozenset({
    InfluencerKind.ENTRY_LIMIT, InfluencerKind.STOP,
    InfluencerKind.INVALIDATION, InfluencerKind.FIXED_EXIT})


def _crossing(inf: Influencer) -> Optional[str]:
    """Direction price must move to trigger, or None for containment
    (exact-print legs/edges, close conditions)."""
    if inf.kind in _UP_KINDS_LONG:
        return "up" if inf.direction == "LONG" else "down"
    if inf.kind in _DOWN_KINDS_LONG:
        return "down" if inf.direction == "LONG" else "up"
    return None


def _touched(candle: Candle, inf: Influencer) -> bool:
    level = inf.level
    crossing = _crossing(inf)
    if crossing == "up":
        # Includes a candle that opened already beyond the level: the
        # crossing existed at its first print.
        return candle.high >= level
    if crossing == "down":
        return candle.low <= level
    return candle.low <= level <= candle.high


def _opened_beyond(candle: Candle, inf: Influencer) -> bool:
    # Open already past the level in the crossing direction: the open
    # is the proven first price for historical/scalar paths.
    crossing = _crossing(inf)
    if crossing == "up":
        return candle.open >= inf.level
    if crossing == "down":
        return candle.open <= inf.level
    return False


def classify_candle(candle: Candle, gap_scope: tuple,
                    snapshots: Sequence[RecommendationSnapshot]
                    ) -> PeriodVerdict:
    """Classify one candle period against every influencer (sec. 3.5).

    Exclusion requires *all* of: final candle, governing source,
    positive volume, consistent OHLC, proven start state, versioned
    conditions throughout, resolved external events, and no influencer
    touched -- including a trailing candidate derived from the candle's
    own favourable extreme.  One failure makes the period ambiguous.
    """
    base = dict(start_ms=candle.start_ms,
                end_ms_exclusive=candle.end_ms_exclusive,
                candle_fingerprint=candle.fingerprint())

    def ambiguous(*reasons, touched=()):
        return PeriodVerdict(
            classification=PeriodClass.AMBIGUOUS_NEEDS_AGG,
            reasons=tuple(reasons), touched=tuple(touched), **base)

    if candle.scope != gap_scope:
        return ambiguous("candle_source_mismatch")
    if candle.price_type != "TRADE":
        return ambiguous("candle_price_type_not_governing")
    if not candle.is_final:
        return ambiguous("candle_not_final")
    if candle.volume <= 0:
        return ambiguous("candle_zero_volume_range_unproven")
    if not candle.ohlc_consistent():
        return ambiguous("candle_ohlc_inconsistent")

    active = []
    for snap in snapshots:
        if (snap.terminal_at_ms is not None
                and candle.start_ms >= snap.terminal_at_ms):
            continue  # after a proven terminal event: nothing to affect
        active.append(snap)
    if snapshots and not active:
        return PeriodVerdict(classification=PeriodClass.AFTER_TERMINAL,
                             reasons=("all_recommendations_terminal",), **base)
    if not active:
        # No active recommendation in the period: not a gap to recover.
        return PeriodVerdict(classification=PeriodClass.EXCLUDED_NO_EFFECT,
                             reasons=("no_active_recommendation",), **base)

    for snap in active:
        if not snap.start_state_proven:
            return ambiguous("start_state_unproven")
        if not snap.conditions_versioned_throughout:
            return ambiguous("conditions_not_versioned_throughout")
        if not snap.external_events_resolved:
            return ambiguous("external_events_unresolved")

    touched: list[Influencer] = []
    folds: list[PeriodVerdict] = []
    for snap in active:
        for inf in snap.influencers:
            if inf.kind in _NEVER_CANDLE_KINDS:
                if inf.at_time_ms is None or (
                        candle.start_ms <= inf.at_time_ms
                        < candle.end_ms_exclusive):
                    return ambiguous(
                        f"{inf.kind.value}_needs_dated_record_not_candle",
                        touched=[i.kind.value for i in touched])
                continue
            if inf.kind is InfluencerKind.EXPIRY:
                if inf.at_time_ms is None:
                    continue  # no valid_until: no expiry influencer
                if candle.start_ms < inf.at_time_ms < candle.end_ms_exclusive:
                    return ambiguous("expiry_inside_candle_needs_agg_time")
                if inf.at_time_ms == candle.start_ms or \
                        inf.at_time_ms == candle.end_ms_exclusive:
                    return ambiguous("expiry_on_candle_boundary_sensitive")
                continue
            if inf.kind is InfluencerKind.TRAILING:
                verdict = _classify_trailing(candle, inf, base)
                if verdict is None:
                    continue
                if verdict.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG:
                    return verdict
                folds.append(verdict)
                continue
            if inf.kind is InfluencerKind.CANDLE_CLOSE:
                # The final candle itself is the original evidence for a
                # close condition; aggTrades cannot replace it.
                if inf.level is not None and _close_met(candle, inf):
                    touched.append(inf)
                continue
            if inf.level is not None and _touched(candle, inf):
                touched.append(inf)

    if folds and touched:
        return ambiguous("state_fold_with_competing_influencer",
                         touched=[i.kind.value for i in touched])
    if len(folds) > 1:
        return ambiguous("multiple_trailing_folds_order_unproven")
    if folds:
        return folds[0]
    if not touched:
        return PeriodVerdict(
            classification=PeriodClass.EXCLUDED_NO_EFFECT,
            reasons=("final_candle_free_of_every_influencer",), **base)
    if len(touched) > 1:
        # Order inside a candle is unproven: stop vs target, leg vs
        # target, entry vs invalidation, two targets, zone both edges.
        return ambiguous("multiple_influencers_order_unproven",
                         touched=[i.kind.value for i in touched])

    inf = touched[0]
    snap = next(s for s in active
                if s.recommendation_id == inf.recommendation_id)
    if inf.kind is InfluencerKind.CANDLE_CLOSE:
        return PeriodVerdict(
            classification=PeriodClass.CANDLE_PROVEN,
            reasons=("final_candle_close_condition_proven",),
            touched=(inf.kind.value,), proven_price=candle.close,
            recommendation_id=inf.recommendation_id, **base)
    if inf.requires_exact_print or (
            snap.path is PathKind.PLAN and inf.kind in (
                InfluencerKind.ENTRY_LIMIT,
                InfluencerKind.ENTRY_STOP_MARKET)):
        # Range reaching a leg/edge does not prove an exact print there;
        # a jump over it is held, never converted to a fill.  A written
        # stop/target after activation is different: the candle range
        # proves the crossing and the written level is the price
        # (owner stop/replay decision 2026-12-30), so a single such
        # influencer with no competitor is candle-proven even on a
        # plan path -- unfilled legs are influencers of their own and
        # would have made this period ambiguous above.
        return ambiguous("plan_exact_print_unproven_by_candle",
                         touched=[inf.kind.value])
    if snap.path is PathKind.NATIVE and \
            inf.kind is InfluencerKind.ENTRY_LIMIT:
        return ambiguous("native_limit_exact_print_unproven_by_candle",
                         touched=[inf.kind.value])
    if inf.price_outcome_matters:
        if _opened_beyond(candle, inf):
            return PeriodVerdict(
                classification=PeriodClass.CANDLE_PROVEN,
                reasons=("opened_beyond_level_open_is_proven_price",),
                touched=(inf.kind.value,), proven_price=candle.open,
                recommendation_id=inf.recommendation_id, **base)
        return ambiguous("first_crossing_price_unproven_by_candle",
                         touched=[inf.kind.value])
    return PeriodVerdict(
        classification=PeriodClass.CANDLE_PROVEN,
        reasons=("single_influencer_no_competitor_candle_proven",),
        touched=(inf.kind.value,), proven_price=inf.level,
        recommendation_id=inf.recommendation_id, **base)


def _close_met(candle: Candle, inf: Influencer) -> bool:
    if inf.close_op == "<=":
        return candle.close <= inf.level
    if inf.close_op == ">=":
        return candle.close >= inf.level
    if inf.close_op == "<":
        return candle.close < inf.level
    if inf.close_op == ">":
        return candle.close > inf.level
    return False


def _classify_trailing(candle: Candle, inf: Influencer,
                       base: dict) -> Optional[PeriodVerdict]:
    """Trailing/BreakEven-style ratchet from the candle's own extreme.

    Proven no-exit fold (LONG): ``low > max(old_stop, high-distance)``
    means no ordering inside the candle could have exited; the new
    peak/stop candidate is folded into state -- the period is *not*
    excluded as no-effect.  Otherwise peak-then-fall vs fall-then-peak
    is unproven and needs ordered prints.
    """
    if inf.trailing_distance is None or inf.trailing_peak is None \
            or inf.trailing_stop is None:
        return PeriodVerdict(
            classification=PeriodClass.AMBIGUOUS_NEEDS_AGG,
            reasons=("trailing_start_state_unproven",),
            touched=(inf.kind.value,), **base)
    distance = inf.trailing_distance
    if inf.direction == "LONG":
        if candle.high <= inf.trailing_peak:
            # No new peak; exit only if the adverse extreme reached stop.
            if candle.low > inf.trailing_stop:
                return None
            return PeriodVerdict(
                classification=PeriodClass.AMBIGUOUS_NEEDS_AGG,
                reasons=("trailing_stop_touched_first_price_unproven",),
                touched=(inf.kind.value,), **base)
        candidate = candle.high - distance
        if candle.low > max(inf.trailing_stop, candidate):
            return PeriodVerdict(
                classification=PeriodClass.STATE_FOLD,
                reasons=("trailing_peak_folded_no_exit_any_order",),
                touched=(inf.kind.value,), folded_peak=candle.high,
                folded_stop=max(inf.trailing_stop, candidate),
                recommendation_id=inf.recommendation_id, **base)
        return PeriodVerdict(
            classification=PeriodClass.AMBIGUOUS_NEEDS_AGG,
            reasons=("trailing_peak_vs_fall_order_unproven",),
            touched=(inf.kind.value,), **base)
    # SHORT mirror.
    if candle.low >= inf.trailing_peak:
        if candle.high < inf.trailing_stop:
            return None
        return PeriodVerdict(
            classification=PeriodClass.AMBIGUOUS_NEEDS_AGG,
            reasons=("trailing_stop_touched_first_price_unproven",),
            touched=(inf.kind.value,), **base)
    candidate = candle.low + distance
    if candle.high < min(inf.trailing_stop, candidate):
        return PeriodVerdict(
            classification=PeriodClass.STATE_FOLD,
            reasons=("trailing_peak_folded_no_exit_any_order",),
            touched=(inf.kind.value,), folded_peak=candle.low,
            folded_stop=min(inf.trailing_stop, candidate),
                recommendation_id=inf.recommendation_id, **base)
    return PeriodVerdict(
        classification=PeriodClass.AMBIGUOUS_NEEDS_AGG,
        reasons=("trailing_peak_vs_rise_order_unproven",),
        touched=(inf.kind.value,), **base)


# -------------------------------------------------------------- proof plan

@dataclass(frozen=True)
class CaptureTask:
    """One evidence capture unit, ordered before any evaluation."""
    kind: str                      # "agg" | "candle"
    start_ms: int
    end_ms_exclusive: int
    retention_deadline_ms: Optional[int]
    financial_decisiveness: int = 0
    reason: str = ""
    # Ambiguous agg periods need one predecessor and one successor
    # print to prove approach direction and continuity (section 3.5).
    needs_context_prints: bool = False

    def order_key(self) -> tuple:
        # Oldest / nearest retention deadline first, then decisiveness.
        return (self.retention_deadline_ms
                if self.retention_deadline_ms is not None else float("inf"),
                self.start_ms, -self.financial_decisiveness)


@dataclass(frozen=True)
class ProofPlan:
    gap_scope: tuple
    periods: tuple                 # PeriodVerdict, time order
    capture_tasks: tuple           # CaptureTask, capture order
    coverage_complete: bool

    @property
    def ambiguous_periods(self) -> tuple:
        return tuple(p for p in self.periods
                     if p.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG)

    @property
    def all_excluded_no_effect(self) -> bool:
        return bool(self.periods) and self.coverage_complete and all(
            p.classification in (PeriodClass.EXCLUDED_NO_EFFECT,
                                 PeriodClass.AFTER_TERMINAL)
            for p in self.periods)

    @property
    def needs_agg(self) -> bool:
        return any(t.kind == "agg" for t in self.capture_tasks)

    def fingerprint(self) -> str:
        canonical = json.dumps({
            "scope": self.gap_scope,
            "periods": [[p.start_ms, p.end_ms_exclusive,
                         p.classification.value, list(p.reasons),
                         list(p.touched), p.candle_fingerprint]
                        for p in self.periods],
            "tasks": [[t.kind, t.start_ms, t.end_ms_exclusive, t.reason]
                      for t in self.capture_tasks],
            "coverage_complete": self.coverage_complete,
        }, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()


def build_proof_plan(gap: MarketGap, candles: Sequence[Candle],
                     snapshots: Sequence[RecommendationSnapshot]
                     ) -> ProofPlan:
    """Classify every period of the gap before any fetch (sec. 4.4).

    Final candles exclude only proven influencer-free periods;
    aggTrades are requested for ambiguous periods only.  Missing /
    partial-edge coverage is itself ambiguous, never silently skipped.
    """
    if gap.start_time_ms is None or gap.end_time_ms_exclusive is None:
        raise RecoveryError(
            "proof plan requires proven gap time bounds; an unknown end "
            "must be proven before planning capture")
    ordered = sorted(candles, key=lambda c: c.start_ms)
    current = list(snapshots)
    periods: list[PeriodVerdict] = []
    tasks: list[CaptureTask] = []
    cursor = gap.start_time_ms
    coverage_complete = True

    def ambiguous_period(start, end, reason):
        periods.append(PeriodVerdict(
            start_ms=start, end_ms_exclusive=end,
            classification=PeriodClass.AMBIGUOUS_NEEDS_AGG,
            reasons=(reason,)))
        tasks.append(CaptureTask(
            kind="agg", start_ms=start, end_ms_exclusive=end,
            retention_deadline_ms=gap.retention_deadline_ms,
            financial_decisiveness=gap.financial_decisiveness,
            reason=reason, needs_context_prints=True))

    for candle in ordered:
        if candle.end_ms_exclusive <= gap.start_time_ms or \
                candle.start_ms >= gap.end_time_ms_exclusive:
            continue
        if candle.start_ms > cursor:
            coverage_complete = False
            ambiguous_period(cursor, min(candle.start_ms,
                                         gap.end_time_ms_exclusive),
                             "candle_coverage_hole")
        if candle.start_ms < cursor and cursor < candle.end_ms_exclusive:
            # Gap boundary (or previous period) cuts this candle: the
            # partial edge cannot be divided arithmetically.
            coverage_complete = False
            end = min(candle.end_ms_exclusive, gap.end_time_ms_exclusive)
            ambiguous_period(cursor, end, "partial_edge_candle")
            cursor = end
            continue
        if candle.end_ms_exclusive > gap.end_time_ms_exclusive:
            coverage_complete = False
            ambiguous_period(candle.start_ms, gap.end_time_ms_exclusive,
                             "partial_edge_candle")
            cursor = gap.end_time_ms_exclusive
            continue
        verdict = classify_candle(candle, gap.scope, current)
        periods.append(verdict)
        # Sequential state fold: a proven terminal event ends that
        # recommendation for later periods (they are AFTER_TERMINAL,
        # not a second stop), and a proven trailing fold updates
        # the peak/stop the next candle is judged against.  Without
        # this, every post-stop candle re-proves the same stop.
        if verdict.recommendation_id and verdict.classification in (
                PeriodClass.CANDLE_PROVEN, PeriodClass.STATE_FOLD):
            folded = []
            for snap in current:
                if snap.recommendation_id != verdict.recommendation_id:
                    folded.append(snap)
                    continue
                if verdict.classification is PeriodClass.STATE_FOLD:
                    influencers = tuple(
                        replace(inf,
                                trailing_peak=verdict.folded_peak,
                                trailing_stop=verdict.folded_stop)
                        if inf.kind is InfluencerKind.TRAILING else inf
                        for inf in snap.influencers)
                    folded.append(replace(
                        snap, influencers=influencers))
                elif verdict.touched and verdict.touched[0] in (
                        InfluencerKind.STOP.value,
                        InfluencerKind.INVALIDATION.value,
                        InfluencerKind.FIXED_EXIT.value):
                    folded.append(replace(
                        snap, terminal_at_ms=candle.end_ms_exclusive))
                else:
                    folded.append(snap)
            current = folded
        if verdict.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG:
            tasks.append(CaptureTask(
                kind="agg", start_ms=candle.start_ms,
                end_ms_exclusive=candle.end_ms_exclusive,
                retention_deadline_ms=gap.retention_deadline_ms,
                financial_decisiveness=gap.financial_decisiveness,
                reason=";".join(verdict.reasons),
                needs_context_prints=True))
        cursor = candle.end_ms_exclusive

    if cursor < gap.end_time_ms_exclusive:
        coverage_complete = False
        ambiguous_period(cursor, gap.end_time_ms_exclusive,
                         "candle_coverage_hole")

    # Merge adjacent agg tasks into single capture windows (still only
    # the ambiguous span; excluded periods are never fetched as agg).
    merged: list[CaptureTask] = []
    for task in sorted(tasks, key=lambda t: t.start_ms):
        if merged and merged[-1].kind == "agg" \
                and merged[-1].end_ms_exclusive == task.start_ms:
            prev = merged[-1]
            merged[-1] = replace(
                prev, end_ms_exclusive=task.end_ms_exclusive,
                reason=prev.reason + ";" + task.reason)
        else:
            merged.append(task)
    capture_order = tuple(sorted(merged, key=lambda t: t.order_key()))
    return ProofPlan(gap_scope=gap.scope, periods=tuple(periods),
                     capture_tasks=capture_order,
                     coverage_complete=coverage_complete)


def order_capture_tasks(tasks: Iterable[CaptureTask]) -> list:
    """Oldest / nearest retention deadline first across gaps, then
    financial decisiveness.  Capture always precedes evaluation."""
    return sorted(tasks, key=lambda t: t.order_key())


# ------------------------------------------------------- evidence verify

@dataclass(frozen=True)
class AggPrint:
    agg_id: int
    price: Decimal
    event_time_ms: int
    qty: Optional[Decimal] = None

    def __post_init__(self):
        object.__setattr__(self, "price", _dec(self.price))
        if self.qty is not None:
            object.__setattr__(self, "qty", _dec(self.qty))

    def fingerprint(self) -> str:
        canonical = json.dumps({
            "agg_id": self.agg_id,
            "price": format(self.price.normalize(), "f"),
            "qty": (format(self.qty.normalize(), "f")
                    if self.qty is not None else None),
            "event_time_ms": self.event_time_ms,
        }, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class Verification:
    ok: bool
    fingerprint: str
    reasons: tuple = ()
    count: int = 0


def verify_agg_sequence(prints: Sequence[AggPrint], *,
                        expected_first_id: int,
                        expected_end_id_exclusive: int,
                        predecessor_id: Optional[int] = None,
                        successor_id: Optional[int] = None) -> Verification:
    """Continuity of ids from a known predecessor to a known successor.

    A truncated page, a hole, a duplicate with a different fingerprint
    or an out-of-order id is a named failure -- never proof of absence.
    """
    reasons: list[str] = []
    ids = [p.agg_id for p in prints]
    if predecessor_id is not None and predecessor_id != expected_first_id - 1:
        reasons.append("predecessor_not_adjacent")
    if successor_id is not None and successor_id != expected_end_id_exclusive:
        reasons.append("successor_not_adjacent")
    if ids != sorted(ids):
        reasons.append("ids_out_of_order")
    seen: dict[int, str] = {}
    for p in prints:
        fp = p.fingerprint()
        if p.agg_id in seen and seen[p.agg_id] != fp:
            reasons.append(f"conflicting_duplicate:{p.agg_id}")
        seen[p.agg_id] = fp
    expected = list(range(expected_first_id, expected_end_id_exclusive))
    if sorted(seen) != expected:
        missing = [i for i in expected if i not in seen]
        extra = [i for i in sorted(seen) if i not in set(expected)]
        if missing:
            reasons.append(f"id_hole:{missing[0]}..{missing[-1]}"
                           f"({len(missing)})")
        if extra:
            reasons.append(f"id_outside_interval:{extra[0]}")
    digest = hashlib.sha256(json.dumps(
        [seen[i] for i in sorted(seen)], separators=(",", ":")
    ).encode()).hexdigest()
    return Verification(ok=not reasons, fingerprint=digest,
                        reasons=tuple(reasons), count=len(seen))


def merge_print_copies(copies: Iterable[AggPrint]) -> tuple:
    """Overlap merge by fingerprint; disagreement quarantines the id.

    Returns ``(merged, quarantined_ids)``.  A quarantined id is never
    silently resolved by picking a copy.
    """
    by_id: dict[int, AggPrint] = {}
    quarantined: set[int] = set()
    for p in copies:
        existing = by_id.get(p.agg_id)
        if existing is None:
            by_id[p.agg_id] = p
        elif existing.fingerprint() != p.fingerprint():
            quarantined.add(p.agg_id)
    merged = tuple(by_id[i] for i in sorted(by_id) if i not in quarantined)
    return merged, tuple(sorted(quarantined))


def verify_candle_set(candles: Sequence[Candle], *, gap_scope: tuple,
                      start_ms: int, end_ms_exclusive: int) -> Verification:
    """Final, contiguous, governing-source candles covering the span."""
    reasons: list[str] = []
    ordered = sorted(candles, key=lambda c: c.start_ms)
    cursor = start_ms
    for candle in ordered:
        if candle.scope != gap_scope:
            reasons.append("candle_source_mismatch")
        if candle.price_type != "TRADE":
            reasons.append("candle_price_type_not_governing")
        if not candle.is_final:
            reasons.append("candle_not_final")
        if not candle.ohlc_consistent():
            reasons.append("candle_ohlc_inconsistent")
        if candle.start_ms != cursor:
            reasons.append("candle_coverage_not_contiguous")
        cursor = candle.end_ms_exclusive
    if cursor != end_ms_exclusive:
        reasons.append("candle_coverage_incomplete")
    digest = hashlib.sha256(json.dumps(
        [c.fingerprint() for c in ordered], separators=(",", ":")
    ).encode()).hexdigest()
    return Verification(ok=not reasons, fingerprint=digest,
                        reasons=tuple(dict.fromkeys(reasons)),
                        count=len(ordered))
