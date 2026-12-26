"""Independent ai worker separation (owner order 2026-12-26).

Embedded loopback stays the default; an external worker must be
authenticated, the embedded process must not start for it, and the
standalone image must honor a host-injected PORT.
"""
import configparser
import importlib.util
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load("auth_guard", ROOT / "ai_service/services/auth_guard.py")
auth = _load("ai_service_auth", ROOT / "src/capitalguard/application/services/ai_service_auth.py")


def test_no_secret_means_embedded_loopback_passes(monkeypatch):
    monkeypatch.delenv("AI_SERVICE_SHARED_SECRET", raising=False)
    assert guard.request_authorized("/ai/parse", {}) is True
    assert auth.ai_service_headers() == {}


def test_secret_protects_ai_and_ready_only(monkeypatch):
    secret = "s" * 40
    monkeypatch.setenv("AI_SERVICE_SHARED_SECRET", secret)
    assert guard.request_authorized("/ai/parse", {}) is False
    assert guard.request_authorized("/ai/parse", {"X-AI-Service-Key": "wrong"}) is False
    assert guard.request_authorized("/ai/parse", {"x-ai-service-key": secret}) is True
    assert guard.request_authorized("/ready", {}) is False
    assert guard.request_authorized("/health", {}) is True
    assert guard.request_authorized("/live", {}) is True
    assert auth.ai_service_headers() == {"X-AI-Service-Key": secret}


def test_standalone_refuses_boot_without_strong_secret(monkeypatch):
    monkeypatch.setenv("AI_SERVICE_REQUIRE_AUTH", "1")
    monkeypatch.delenv("AI_SERVICE_SHARED_SECRET", raising=False)
    try:
        guard.assert_boot_auth_policy()
        raise AssertionError("boot must refuse")
    except RuntimeError:
        pass
    monkeypatch.setenv("AI_SERVICE_SHARED_SECRET", "short")
    try:
        guard.assert_boot_auth_policy()
        raise AssertionError("boot must refuse")
    except RuntimeError:
        pass
    monkeypatch.setenv("AI_SERVICE_SHARED_SECRET", "s" * 32)
    guard.assert_boot_auth_policy()


def test_every_core_call_site_sends_the_header():
    sites = [
        "src/capitalguard/application/services/historical_ai_routing.py",
        "src/capitalguard/application/services/image_parsing_service.py",
        "src/capitalguard/application/services/single_truth_eval.py",
        "src/capitalguard/interfaces/telegram/forward_parsing_handler.py",
        "src/capitalguard/interfaces/api/main.py",
    ]
    for site in sites:
        assert "ai_service_headers()" in (ROOT / site).read_text(), site
    assert "request_authorized" in (ROOT / "ai_service/main.py").read_text()


def test_embedded_process_starts_only_for_loopback():
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(ROOT / "config/supervisord.conf")
    command = parser.get("program:ai", "command")
    assert "127.0.0.1" in command and "localhost" in command
    assert "AI_SERVICE_URL" in command
    # Clean exit when external/unconfigured must not restart-loop.
    assert parser.get("program:ai", "autorestart") == "unexpected"
    assert parser.getboolean("program:api", "autorestart") is True


def test_standalone_image_and_adapter():
    dockerfile = (ROOT / "ai_service/Dockerfile").read_text()
    assert "${PORT:-8001}" in dockerfile
    assert "mirror.gcr.io" not in dockerfile
    reqs = (ROOT / "ai_service/requirements.txt").read_text()
    assert "openai" not in reqs and "dotenv" not in reqs
    compose = (ROOT / "docker-compose.ai.yml").read_text()
    assert "AI_SERVICE_REQUIRE_AUTH=1" in compose
    assert "AI_SERVICE_SHARED_SECRET=${AI_SERVICE_SHARED_SECRET:?required}" in compose
    assert "volumes" not in compose.split("services:")[1]
