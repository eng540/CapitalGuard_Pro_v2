"""Conservative clock-proof contract. No local clock trust or network by default."""
from dataclasses import dataclass

from capitalguard.application.services.native_stage_b_spot_source import SpotClockBound


@dataclass(frozen=True)
class SpotServerTimeSample:
    sent_utc_us: int
    received_utc_us: int
    elapsed_monotonic_us: int
    server_us: int


def bound_spot_acceptance_clock(*, item_id, revision, generation, acceptance_us,
                                before, after, verified_trade_clock_error_us):
    """Bracket a committed acceptance with two observed venue-time calls.

    No bound is issued without a separately verified server-time to execution-
    clock error bound. Receiver wall time and the midpoint are not evidence.
    """
    if (type(item_id) is not int or item_id <= 0 or not isinstance(revision, str) or not revision.strip()
            or type(generation) is not int or generation < 0 or type(acceptance_us) is not int
            or not 10**15 <= acceptance_us < 10**17 or type(verified_trade_clock_error_us) is not int
            or not 0 <= verified_trade_clock_error_us <= 1_000_000):
        return None
    for sample in (before, after):
        if (not isinstance(sample, SpotServerTimeSample)
                or any(type(t) is not int for t in (sample.sent_utc_us, sample.received_utc_us,
                                                    sample.elapsed_monotonic_us, sample.server_us))
                or not 10**15 <= sample.server_us < 10**17
                or not 0 < sample.received_utc_us - sample.sent_utc_us <= 1_000_000
                or not 0 < sample.elapsed_monotonic_us <= 1_000_000
                or abs((sample.received_utc_us - sample.sent_utc_us) - sample.elapsed_monotonic_us) > 100):
            return None
    if not (0 < acceptance_us - before.received_utc_us <= 1_000_000
            and 0 < after.sent_utc_us - acceptance_us <= 1_000_000
            and before.server_us < after.server_us):
        return None
    # Protocol serialization implies the server's first sample predates the
    # acceptance and the second follows it. Account for inter-clock uncertainty
    # and union with the existing UTC estimate; never tighten by midpoint.
    return SpotClockBound(item_id, revision, generation,
                          min(acceptance_us, before.server_us - verified_trade_clock_error_us),
                          max(acceptance_us, after.server_us + verified_trade_clock_error_us))
