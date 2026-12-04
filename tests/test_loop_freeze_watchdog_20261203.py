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
        await asyncio.sleep(0.6)
        time.sleep(1.5)  # blocks the loop
        await asyncio.sleep(0.6)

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
