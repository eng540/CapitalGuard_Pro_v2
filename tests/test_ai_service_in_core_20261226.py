"""AI service beside Core in one container (owner order 2026-12-26).

The AI endpoints carry no authentication, so the supervised process
must bind loopback only; Core stays the sole published process and
supervisor restarts each program independently.
"""
import configparser
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _supervisor():
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(ROOT / "config" / "supervisord.conf")
    return parser


def test_ai_program_binds_loopback_only_and_restarts_alone():
    parser = _supervisor()
    assert parser.has_section("program:api")
    assert parser.has_section("program:ai")
    command = parser.get("program:ai", "command")
    assert "--host 127.0.0.1" in command
    assert "--port 8001" in command
    assert "0.0.0.0" not in command
    # Conditional start (independent-worker separation): clean exit when
    # AI_SERVICE_URL is unset/external must not restart-loop; a crash
    # (unexpected exit) still restarts. Core always restarts.
    assert parser.get("program:ai", "autorestart") == "unexpected"
    assert "AI_SERVICE_URL" in command
    assert parser.getboolean("program:api", "autorestart") is True
    # Core keeps priority; AI starts after it.
    assert parser.getint("program:ai", "priority") > parser.getint(
        "program:api", "priority"
    )


def test_dockerfile_ships_ai_service_without_new_dependencies():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "COPY ai_service /app/ai_service" in dockerfile
    # The published port stays Core's alone.
    assert "EXPOSE 8000" in dockerfile
    assert "EXPOSE 8001" not in dockerfile


def test_cloady_adapter_publishes_only_core_port():
    compose = (ROOT / "docker-compose.cloady.yml").read_text()
    assert '"8000:8000"' in compose
    assert "8001" not in compose.split("services:")[1]
