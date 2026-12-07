import asyncio
import time

from capitalguard.application.services import loop_freeze_watchdog as w


def test_dumps_once_when_loop_blocked(monkeypatch, capsys):
    monkeypatch.setattr(w, "CHECK_SECONDS", 0.05)
    monkeypatch.setattr(w, "FREEZE_SECONDS", 0.3)
    dumps = []
    monkeypatch.setattr(w.faulthandler, "dump_traceback", lambda **k: dumps.append(1))

    async def main():
        w.start_loop_freeze_watchdog(asyncio.get_running_loop())
        await asyncio.sleep(0.2)
        time.sleep(0.8)  # blocks the loop
        await asyncio.sleep(0.2)

    asyncio.run(main())
    assert len(dumps) == 1


def test_quiet_when_loop_healthy(monkeypatch):
    monkeypatch.setattr(w, "CHECK_SECONDS", 0.05)
    monkeypatch.setattr(w, "FREEZE_SECONDS", 0.3)
    dumps = []
    monkeypatch.setattr(w.faulthandler, "dump_traceback", lambda **k: dumps.append(1))

    async def main():
        w.start_loop_freeze_watchdog(asyncio.get_running_loop())
        await asyncio.sleep(0.8)

    asyncio.run(main())
    assert dumps == []


def test_thread_exits_quietly_when_its_loop_is_closed(monkeypatch, caplog):
    """Flake root cause: the daemon thread outlived its loop and logged 'LoopFreezeWatchdog error' warnings every
    tick, landing inside unrelated tests that assert 'no WARNING records' (caplog sees every thread)."""
    import logging
    monkeypatch.setattr(w, "CHECK_SECONDS", 0.05)
    holder = {}

    async def main():
        holder["th"] = w.start_loop_freeze_watchdog(asyncio.get_running_loop())
        await asyncio.sleep(0.1)

    caplog.set_level(logging.DEBUG)
    asyncio.run(main())  # closes the loop
    holder["th"].join(timeout=2.0)
    assert not holder["th"].is_alive()
    assert not [r for r in caplog.records if "LoopFreezeWatchdog error" in r.getMessage()]


def test_loop_closing_between_check_and_call_exits_quietly(monkeypatch, caplog):
    """Narrow race (review note): is_closed() False, then the loop closes and call_soon_threadsafe raises RuntimeError."""
    import logging
    monkeypatch.setattr(w, "CHECK_SECONDS", 0.02)

    class RacyLoop:
        def __init__(self):
            self.closed = False

        def is_closed(self):
            return self.closed

        def call_soon_threadsafe(self, cb):
            self.closed = True
            raise RuntimeError("Event loop is closed")

    caplog.set_level(logging.DEBUG)
    th = w.start_loop_freeze_watchdog(RacyLoop())
    th.join(timeout=2.0)
    assert not th.is_alive()
    assert not [r for r in caplog.records if "LoopFreezeWatchdog error" in r.getMessage()]


def test_runtime_error_with_open_loop_still_warns(monkeypatch, caplog):
    import logging
    monkeypatch.setattr(w, "CHECK_SECONDS", 0.02)
    calls = {"n": 0}

    class OpenLoop:
        def is_closed(self):
            return calls["n"] >= 2

        def call_soon_threadsafe(self, cb):
            calls["n"] += 1
            raise RuntimeError("other failure")

    caplog.set_level(logging.DEBUG)
    th = w.start_loop_freeze_watchdog(OpenLoop())
    th.join(timeout=2.0)
    assert any("LoopFreezeWatchdog error" in r.getMessage() for r in caplog.records)


def test_generic_exception_in_loop_still_warns_once_per_tick_and_keeps_running(monkeypatch, caplog):
    """Review note on #522: the generic (non-RuntimeError) exception path keeps its warning and the thread keeps going."""
    import logging
    import time
    monkeypatch.setattr(w, "CHECK_SECONDS", 0.02)

    class BrokenLoop:
        closed = False

        def is_closed(self):
            return self.closed

        def call_soon_threadsafe(self, cb):
            raise ValueError("boom")

    loop = BrokenLoop()
    caplog.set_level(logging.DEBUG)
    th = w.start_loop_freeze_watchdog(loop)
    time.sleep(0.2)
    alive_while_open = th.is_alive()
    loop.closed = True
    th.join(timeout=2.0)
    assert alive_while_open and not th.is_alive()
    warns = [r for r in caplog.records if "LoopFreezeWatchdog error (ValueError)" in r.getMessage()]
    assert len(warns) >= 2 and all(r.levelno == logging.WARNING for r in warns)
