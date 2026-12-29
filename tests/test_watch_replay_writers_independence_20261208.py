"""Independence scan for the WATCH replay writers (declared gap): the only code that sets replay_marker_at or writes a WATCH_REPLAY_*/WATCH_* event
is LifecycleService (adopt_historical_run_boundary, process_watch_terminal_event, add_keyed_event). Test-only; no source change.

Readers are not writers: performance_repository classifies recorded events,
and display_presentation holds the one Arabic label dictionary every surface
reads (2026-12-29: WATCH_REPLAY_PARTIAL had no label, so /events showed a
generic «حدث مسجّل»).  The label lives in that dictionary — lifecycle_service
imports display_presentation, so the dictionary cannot import the writer —
and this scan pins it to exactly one label entry with no writing machinery,
while the literal stays banned everywhere else outside the writer."""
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
    assert re.search(r"\.replay_marker_at\s*=[^=]", inspect.getsource(L.adopt_historical_run_boundary))


def test_watch_events_are_written_only_through_add_keyed_event_or_the_terminal_writer():
    for p in _files():
        t = p.read_text()
        if p.name == "lifecycle_service.py":
            continue
        if p.name == "display_presentation.py":
            # Label only: exactly one dictionary entry naming the event for
            # the user, and no event-writing machinery of any kind.
            assert t.count('"WATCH_REPLAY_PARTIAL"') == 1, p
            assert re.search(r'"WATCH_REPLAY_PARTIAL":\s*"[^"]*[؀-ۿ][^"]*"', t), p
            assert "UserTradeEvent(" not in t and "add_keyed_event" not in t, p
            assert not re.search(r"\.event_type\s*=[^=]", t), p
        else:
            assert "WATCH_REPLAY_PARTIAL" not in t or p.name == "performance_repository.py", p
        assert not re.search(r"UserTradeEvent\([^)]*WATCH_", t), p


def test_watch_replay_partial_label_stays_visible_to_the_user():
    from capitalguard.application.display_presentation import event_label_ar

    assert event_label_ar("WATCH_REPLAY_PARTIAL") == "فحص تاريخي جزئي للمراقبة"


def test_the_boundary_writer_does_no_network_or_provider_work():
    s = inspect.getsource(L.adopt_historical_run_boundary)
    for bad in ("provider", "fetch", "to_thread", "await ", "requests", "httpx", "notifier", "_notify", "send_"):
        assert bad not in s, bad


def test_the_boundary_writer_takes_the_row_lock_and_guards_the_row():
    s = inspect.getsource(L.adopt_historical_run_boundary)
    assert "with_for_update()" in s and "WATCHLIST" in s and "replay_marker_at is not None" in s and "is_personal" in s
    assert "add_keyed_event(" not in s and "UserTradeEvent(" not in s and "status =" not in s and "closed_at" not in s


def test_the_terminal_writer_never_sets_the_marker_nor_notifies_the_owner():
    s = inspect.getsource(L.process_watch_terminal_event)
    assert "replay_marker_at =" not in s and "_notify_trade_event" not in s and "FOLLOWER_NOTICES_KEY" not in s
