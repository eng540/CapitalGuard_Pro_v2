"""Stage 4.4: every verification surface declares the build fingerprint,
and the evidence checker fails closed on missing/invalid/mismatched proof.
Stage 4.2 bound: PostgreSQL restore proof stays with the synthetic drill
(scripts/drill_encrypted_pg_backup.sh) and the atomic generated-restore
test; this file only pins that their receipts declare rows/digest/fingerprint
fields, it does not create any production backup.
"""
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

import pytest

pytest.importorskip("fastapi.testclient", reason="FastAPI test client")
from fastapi.testclient import TestClient  # noqa: E402

from capitalguard.infrastructure.observability.build_identity import (  # noqa: E402
    declared_build_identity,
)
from capitalguard.interfaces.api.main import app  # noqa: E402

COMMIT = "a" * 40
REPO = Path(__file__).resolve().parents[1]


def _load_verifier():
    spec = importlib.util.spec_from_file_location(
        "verify_release_evidence", REPO / "scripts" / "verify_release_evidence.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def ready_state(monkeypatch):
    # A genuinely healthy feed, isolated from suite order: a bare MagicMock
    # has no ticks and int(active_trigger_count()) == 1, so once the process
    # outlives the feed-blind grace and an earlier /ready observation ages
    # past its confirm window, /ready correctly answers 503 (fingerprint
    # inside detail) and this test KeyErrors on the summary shape. That leak
    # is pre-existing (identical on 77efaab9); pin the healthy state and the
    # module clocks/caches instead of weakening the assertions.
    from capitalguard.interfaces.api import main as api_main

    monkeypatch.setattr(api_main, "_BLIND_FIRST_SEEN", [None])
    monkeypatch.setattr(api_main, "_BLIND_FIRST_SEEN_SPOT", [None])
    import time as _time

    monkeypatch.setattr(api_main, "_AI_SERVICE_CACHE",
                        {"status": "unconfigured", "at": _time.monotonic(), "running_since": None})
    monkeypatch.delenv("AI_SERVICE_URL", raising=False)
    # A leaked ALERT_SPOT_FEED_ENABLED arms the held-count coverage reads;
    # clear it and pin both held counts to a verified zero, as the
    # neighbouring /ready fixtures do, so suite order cannot flip /ready
    # to 503 (fingerprint under detail) through unverifiable MagicMocks.
    monkeypatch.delenv("ALERT_SPOT_FEED_ENABLED", raising=False)
    alert = MagicMock()
    alert.is_running.return_value = True
    alert.last_tick_age_seconds.return_value = 1.0
    alert.degraded_symbols.return_value = []
    alert.symbol_tick_ages.return_value = {"BTCUSDT:Futures": 1.0, "BTCUSDT:Spot": 1.0}
    alert.scalar_spot_trigger_count.return_value = 0
    alert.other_spot_trigger_count.return_value = 0
    alert.scalar_spot_reconciliation_held_count.return_value = 0
    alert.other_spot_cutover_held_count.return_value = 0
    alert.active_trigger_count.return_value = 0
    alert.observe_feed_blind.return_value = {"blind": False, "first_seen": None}
    alert.streamer.client.connected = True
    alert.streamer.spot_client.connected = True
    for attr, value in {
        "ready": True,
        "ptb_app": MagicMock(),
        "services": {"alert_service": alert},
        "runtime_status": "ready",
        "degraded_tasks": set(),
    }.items():
        monkeypatch.setattr(app.state, attr, value, raising=False)
    return alert


def test_identity_contract(monkeypatch):
    monkeypatch.delenv("RAILWAY_GIT_COMMIT_SHA", raising=False)
    assert declared_build_identity() == {
        "build_commit": None,
        "build_commit_state": "missing",
    }
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "not-a-sha")
    assert declared_build_identity() == {
        "build_commit": None,
        "build_commit_state": "invalid",
    }
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", COMMIT.upper())
    assert declared_build_identity() == {
        "build_commit": COMMIT,
        "build_commit_state": "declared",
    }


@pytest.mark.parametrize("path", ["/ready", "/health", "/", "/api/v1/status"])
def test_every_core_surface_declares_fingerprint(ready_state, monkeypatch, path):
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", COMMIT)
    body = TestClient(app).get(path).json()
    assert body["build_commit"] == COMMIT
    assert body["build_commit_state"] == "declared"


def test_not_ready_surfaces_still_declare_fingerprint(ready_state, monkeypatch):
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", COMMIT)
    # Direct assignment: the fixture's monkeypatch owns restoration;
    # re-setting via monkeypatch double-deletes at teardown and leaks env.
    app.state.ready = False
    client = TestClient(app, raise_server_exceptions=False)
    for path in ("/health", "/api/v1/status"):
        detail = client.get(path).json()["detail"]
        assert detail["build_commit"] == COMMIT
        assert detail["build_commit_state"] == "declared"


def test_evidence_checker_fails_closed():
    verifier = _load_verifier()
    good = {"build_commit": COMMIT, "build_commit_state": "declared"}
    full = {surface: good for surface in verifier.REQUIRED_SURFACES}
    assert verifier.verify_payloads(full, COMMIT) == []
    # Core alone is not release evidence: Web and ai-service must declare too.
    core_only = verifier.verify_payloads({"core-ready": good}, COMMIT)
    assert any("web-health" in failure for failure in core_only)
    assert any("ai-health" in failure for failure in core_only)
    # Green status without a fingerprint is not evidence.
    assert verifier.verify_payloads({"web-health": {"status": "ok"}}, COMMIT)
    assert verifier.verify_payloads(
        {"core-health": {"build_commit": None, "build_commit_state": "missing"}}, COMMIT
    )
    assert verifier.verify_payloads(
        {"core-ready": {"build_commit": "b" * 40, "build_commit_state": "declared"}},
        COMMIT,
    )
    assert verifier.verify_payloads({}, COMMIT)


def test_restore_drill_receipt_declares_rows_digest_and_fingerprint():
    drill = (REPO / "scripts" / "drill_encrypted_pg_backup.sh").read_text()
    assert "rows=5000" in drill
    assert "digest_match=yes" in drill
    assert "ciphertext_sha256" in drill
    # Test-environment only: the drill refuses source/target arguments.
    assert "accepts no source or target arguments" in drill
