"""Independence scan for the WATCH replay writers (declared gap): the only code that sets replay_marker_at or writes a WATCH_REPLAY_*/WATCH_* event
is LifecycleService (_write_replay_marker, _write_replay_partial, process_watch_terminal_event, add_keyed_event). Test-only; no source change."""
import inspect
import pathlib
import re

from capitalguard.application.services.lifecycle_service import LifecycleService as L

SRC = pathlib.Path("src/capitalguard")


def _files():
    return [p for p in SRC.rglob("*.py")]


def test_only_lifecycle_service_assigns_replay_marker_at():
    hits = {p.name for p in _files() if re.search(r"\.replay_marker_at\s*=[^=]", p.read_text())}
    assert hits == {"lifecycle_service.py"}, hits


def test_only_the_marker_writer_assigns_it_inside_lifecycle_service():
    text = pathlib.Path(SRC / "application/services/lifecycle_service.py").read_text()
    assert len(re.findall(r"\.replay_marker_at\s*=[^=]", text)) == 1
    assert re.search(r"\.replay_marker_at\s*=[^=]", inspect.getsource(L._write_replay_marker))


def test_watch_events_are_written_only_through_add_keyed_event_or_the_terminal_writer():
    for p in _files():
        t = p.read_text()
        if p.name == "lifecycle_service.py":
            continue
        assert "WATCH_REPLAY_PARTIAL" not in t or p.name == "performance_repository.py", p
        assert not re.search(r"UserTradeEvent\([^)]*WATCH_", t), p


def test_the_replay_writers_do_no_network_or_provider_work():
    for fn in (L._write_replay_marker, L._write_replay_partial):
        s = inspect.getsource(fn)
        for bad in ("provider", "fetch", "to_thread", "await ", "requests", "httpx", "notifier", "_notify", "send_"):
            assert bad not in s, (fn.__name__, bad)


def test_the_replay_writers_take_the_row_lock_and_use_the_same_guard():
    for fn in (L._write_replay_marker, L._write_replay_partial):
        s = inspect.getsource(fn)
        assert "with_for_update()" in s and "WATCHLIST" in s and "replay_marker_at is not None" in s and "is_personal" in s


def test_the_partial_writer_adds_its_event_only_through_add_keyed_event():
    s = inspect.getsource(L._write_replay_partial)
    assert "add_keyed_event(" in s and "UserTradeEvent(" not in s and "replay_marker_at =" not in s
    assert "status =" not in s and "closed_at" not in s


def test_the_terminal_writer_never_sets_the_marker_nor_notifies_the_owner():
    s = inspect.getsource(L.process_watch_terminal_event)
    assert "replay_marker_at =" not in s and "_notify_trade_event" not in s and "FOLLOWER_NOTICES_KEY" not in s
