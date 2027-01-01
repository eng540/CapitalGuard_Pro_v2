"""Deployment-profile contract (owner decision 2026-12-31 21:17/21:18).

The system is built complete and host-agnostic: current small-host
numbers are profile defaults an operator raises by configuration, not
architectural ceilings.  Venue-official limits stay binding.

Declared-only boundary: scale/distributed presets, WORKER_ROLES, the
backend names and the *Port protocols declare the intended shape and
interfaces; they activate no adapter, role gating or extra host.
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


def test_profiles_upgrade_operating_layer_without_logic_change():
    compact = Settings(DEPLOYMENT_PROFILE="compact")
    standard = Settings(DEPLOYMENT_PROFILE="standard")
    scale = Settings(DEPLOYMENT_PROFILE="scale")
    distributed = Settings(DEPLOYMENT_PROFILE="distributed")
    assert compact.ROUTER_QUEUE_SIZE < standard.ROUTER_QUEUE_SIZE
    assert standard.ROUTER_QUEUE_SIZE < scale.ROUTER_QUEUE_SIZE
    assert scale.ROUTER_QUEUE_SIZE < distributed.ROUTER_QUEUE_SIZE
    assert compact.EVENT_BUS_BACKEND == "none"
    assert scale.EVENT_BUS_BACKEND == "nats"
    assert distributed.OBJECT_STORE_BACKEND == "s3"
    # Legacy profile name keeps the current deployment working.
    assert Settings(DEPLOYMENT_PROFILE="current").ROUTER_QUEUE_SIZE == 5000


def test_explicit_setting_always_overrides_profile_preset():
    s = Settings(DEPLOYMENT_PROFILE="distributed", ROUTER_QUEUE_SIZE=12345,
                 EVENT_BUS_BACKEND="none")
    assert s.ROUTER_QUEUE_SIZE == 12345
    assert s.EVENT_BUS_BACKEND == "none"


def test_worker_roles_declared_vocabulary_is_validated_only():
    assert Settings().worker_roles == frozenset(
        {"api", "feed", "evaluator", "recovery", "audit", "outbox"})
    assert Settings(WORKER_ROLES="evaluator").worker_roles == {"evaluator"}
    with pytest.raises(ValueError, match="WORKER_ROLES"):
        Settings(WORKER_ROLES="evaluator,unknown")
    with pytest.raises(ValueError, match="DEPLOYMENT_PROFILE"):
        Settings(DEPLOYMENT_PROFILE="tiny-host")
    with pytest.raises(ValueError, match="EVENT_BUS_BACKEND"):
        Settings(EVENT_BUS_BACKEND="magic")


def test_spot_profile_pace_is_actually_used(monkeypatch):
    import capitalguard.config as config
    import capitalguard.infrastructure.market.aggtrades_budget as budget
    monkeypatch.setattr(config.settings, "AGGTRADES_SPOT_CALLS_PER_MINUTE", 77.0)
    monkeypatch.setattr(config.settings, "AGGTRADES_SPOT_BURST_CALLS", 9)
    spot = budget._default_budgets()["SPOT"]
    assert spot.calls_per_minute == 77.0
    assert spot.burst_calls == 9


def test_scale_distributed_backends_and_roles_are_declared_only():
    """Selecting scale/distributed records declared names; it must not
    be readable as runtime activation of adapters or role gating."""
    from capitalguard.infrastructure import deployment_profile as dp
    assert dp.DECLARED_ONLY_PROFILES == frozenset({"scale", "distributed"})
    assert dp.RUNTIME_ACTIVATION and not any(dp.RUNTIME_ACTIVATION.values())
    assert "DECLARED-ONLY BOUNDARY" in dp.__doc__
    assert "no adapters" in dp.__doc__.lower()
    for profile in ("scale", "distributed"):
        s = Settings(DEPLOYMENT_PROFILE=profile)
        # Declared names are recorded/validated, nothing more.
        assert s.EVENT_BUS_BACKEND == "nats"
        assert s.OBJECT_STORE_BACKEND == "s3"
    # Ports are interface declarations with no implementation shipped.
    for port in (dp.EventBusPort, dp.CoordinationPort, dp.ObjectStorePort):
        assert "Declared interface only" in port.__doc__


def test_declared_settings_have_no_runtime_consumer_yet():
    """WORKER_ROLES/backend settings are parsed in config and declared
    in deployment_profile only; no other module may read them until an
    adapter/wiring change flips RUNTIME_ACTIVATION with live proof."""
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[1] / "src" / "capitalguard"
    allowed = {"config.py", "deployment_profile.py"}
    needles = ("WORKER_ROLES", "EVENT_BUS_BACKEND",
               "COORDINATION_BACKEND", "OBJECT_STORE_BACKEND",
               "EventBusPort", "CoordinationPort", "ObjectStorePort")
    offenders = []
    for path in src.rglob("*.py"):
        if path.name in allowed:
            continue
        text = path.read_text(encoding="utf-8")
        if any(n in text for n in needles):
            offenders.append(str(path.relative_to(src)))
    assert offenders == []
