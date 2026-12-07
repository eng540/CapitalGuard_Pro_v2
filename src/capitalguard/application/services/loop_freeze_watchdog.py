"""Diagnostic only: when the asyncio event loop stops answering for FREEZE_SECONDS, dump every thread's stack to the log
(at most once per 120s). Temporary: remove after the root cause is fixed. No behaviour change, no data read, no network."""
from __future__ import annotations

import asyncio
import faulthandler
import logging
import sys
import threading
import time

log = logging.getLogger(__name__)
CHECK_SECONDS = 5.0
FREEZE_SECONDS = 20.0
REPEAT_SECONDS = 120.0


def start_loop_freeze_watchdog(loop: asyncio.AbstractEventLoop) -> threading.Thread:
    state = {"beat": time.monotonic()}

    def _beat():
        state["beat"] = time.monotonic()

    def _run():
        last_dump = -REPEAT_SECONDS  # monotonic() can be < REPEAT_SECONDS on a fresh host
        while True:
            time.sleep(CHECK_SECONDS)
            if loop.is_closed():
                return  # the loop it watches is gone (shutdown, or a test's asyncio.run): stop instead of logging every tick forever
            try:
                loop.call_soon_threadsafe(_beat)
                age = time.monotonic() - state["beat"]
                if age < FREEZE_SECONDS or time.monotonic() - last_dump < REPEAT_SECONDS:
                    continue
                last_dump = time.monotonic()
                log.error("LoopFreezeWatchdog: event loop silent for %.0fs; dumping thread stacks", age)
                faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
            except RuntimeError as exc:
                if loop.is_closed():
                    return  # the loop closed between the check above and the call: same quiet exit, no warning
                log.warning("LoopFreezeWatchdog error (%s)", type(exc).__name__)
            except Exception as exc:
                log.warning("LoopFreezeWatchdog error (%s)", type(exc).__name__)

    th = threading.Thread(target=_run, name="loop-freeze-watchdog", daemon=True)
    th.start()
    return th
