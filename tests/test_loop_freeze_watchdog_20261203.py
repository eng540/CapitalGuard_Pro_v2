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
