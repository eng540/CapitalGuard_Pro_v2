"""Deployment-profile contract (owner decision 2026-12-31 21:17/21:18).

The system is built complete and host-agnostic: current small-host
numbers are profile defaults an operator raises by configuration, not
architectural ceilings.  Venue-official limits stay binding.
"""
import pytest

from capitalguard.config import Settings
from capitalguard.infrastructure.resource_priority import Lane, ResourceGovernor


def test_defaults_preserve_current_profile():
    s = Settings()
    assert (s.ROUTER_QUEUE_SIZE, s.SYMBOL_QUEUE_SIZE) == (5000, 1000)
    assert (s.RESOURCE_LANE_RECOVERY_CAP,
            s.RESOURCE_LANE_SIMULATION_CAP,
            s.RESOURCE_LANE_AUDIT_CAP) == (2, 1, 3)
    assert (s.DB_POOL_SIZE, s.DB_MAX_OVERFLOW) == (5, 10)
    assert s.AGGTRADES_FUTURES_CALLS_PER_MINUTE == 60.0


def test_larger_profile_raises_caps_by_configuration_only():
    s = Settings(
        ROUTER_QUEUE_SIZE=500_000,
        SYMBOL_QUEUE_SIZE=100_000,
        DISPATCH_PARKED_MAX_PER_KEY=2_000_000,
        RESOURCE_LANE_RECOVERY_CAP=64,
        RESOURCE_LANE_SIMULATION_CAP=16,
        RESOURCE_LANE_AUDIT_CAP=32,
        CORE_IO_THREAD_WORKERS=128,
        ALERT_DB_THREAD_WORKERS=128,
        DB_POOL_SIZE=100,
        DB_MAX_OVERFLOW=200,
        EVENT_LOG_SHADOW_MAX_QUEUE=5_000_000,
        EVENT_LOG_SHADOW_MAX_TOTAL_BYTES=64 * 1024**3,
        PATH_PARTITIONS_MAX_QUEUE_PER_PATH=1_000_000,
        PATH_PARTITIONS_MAX_TOTAL_BYTES=16 * 1024**3,
        AGGTRADES_FUTURES_CALLS_PER_MINUTE=100.0,
    )
    assert s.ROUTER_QUEUE_SIZE == 500_000
    assert s.EVENT_LOG_SHADOW_MAX_TOTAL_BYTES == 64 * 1024**3
    governor = ResourceGovernor(caps={
        Lane.RECOVERY: s.RESOURCE_LANE_RECOVERY_CAP,
        Lane.SIMULATION: s.RESOURCE_LANE_SIMULATION_CAP,
        Lane.AUDIT: s.RESOURCE_LANE_AUDIT_CAP,
    })
    caps = governor.snapshot()["lanes"]
    assert caps["recovery"]["cap"] == 64
    assert caps["audit"]["cap"] == 32


def test_profile_pace_may_rise_but_never_past_venue_weight_limit():
    # Futures: weight 20, official limit 2400/min.  100/min + burst 5
    # is 2100 weight, inside the official limit.
    from capitalguard.infrastructure.market.aggtrades_budget import (
        _validate_profile_pace)
    _validate_profile_pace(calls_per_minute=100.0, burst_calls=5,
                           weight=20, weight_limit_per_minute=2400)
    with pytest.raises(ValueError, match="venue weight limit"):
        _validate_profile_pace(calls_per_minute=120.0, burst_calls=5,
                               weight=20, weight_limit_per_minute=2400)
