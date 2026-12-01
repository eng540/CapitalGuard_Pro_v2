"""Diagnostic-only stall watchdog for the alert service loop.

When the last routed tick is older than STALL_SECONDS it logs, once per stall (then every REPEAT_SECONDS), where the
alert loop thread and every task on it are waiting: file, line and function only, no payloads, no values. It changes
no behavior: no cancel, no restart, no lock release. Its job is to turn the next silent stall into a proof.
"""
from __future__ import annotations

import asyncio
import faulthandler
import logging
import sys
import threading
import time
import traceback
from typing import Callable, Optional

log = logging.getLogger(__name__)

STALL_SECONDS = 120.0
REPEAT_SECONDS = 600.0
CHECK_SECONDS = 30.0
HEALTH_SECONDS = 60.0
MAX_FRAMES = 6
MAX_TASKS = 40
MAX_OTHER_THREADS = 10
MAX_NAME = 40


def _frames(frame_summaries) -> str:
    return " <- ".join(f"{s.filename.rsplit('/', 1)[-1]}:{s.lineno}:{s.name}" for s in frame_summaries[-MAX_FRAMES:][::-1])


def describe_tasks(loop: asyncio.AbstractEventLoop) -> list:
    out = []
    for t in list(asyncio.all_tasks(loop))[:MAX_TASKS]:
        try:
            stack = t.get_stack(limit=MAX_FRAMES)
            summ = [traceback.FrameSummary(f.f_code.co_filename, f.f_lineno, f.f_code.co_name) for f in stack]
            out.append(f"{str(t.get_name())[:MAX_NAME]} {'done' if t.done() else 'pending'}: {_frames(summ) or 'no frames'}")
        except Exception as exc:  # diagnostics must never raise
            out.append(f"task: unreadable ({type(exc).__name__})")
    return out


def dump_once(loop, thread_ident: Optional[int], age: float, extra: str = "") -> None:
    """Two short log lines (line 1: state, line 2: tasks) plus a raw faulthandler dump to stderr that bypasses the
    logging lock. Never raises."""
    head = [f"AlertStallWatchdog: no tick routed for {age:.0f}s{extra[:600]}."]
    frames = sys._current_frames()
    frame = frames.get(thread_ident) if thread_ident else None
    if frame is not None:
        head.append("loop thread now in: " + _frames(traceback.extract_stack(frame)))
    others = []
    for ident, fr in list(frames.items()):
        if ident == thread_ident or ident == threading.get_ident():
            continue
        top = traceback.extract_stack(fr, limit=1)
        if top:
            others.append(f"{top[-1].filename.rsplit('/', 1)[-1]}:{top[-1].lineno}:{top[-1].name}")
        if len(others) >= MAX_OTHER_THREADS:
            break
    if others:
        head.append("other threads top frame: " + "; ".join(others))
    try:
        log.error(" | ".join(head))
        tasks = describe_tasks(loop) if loop is not None else []
        log.error("AlertStallWatchdog tasks: " + " | ".join(tasks)[:6000])
    except Exception as exc:
        log.error("AlertStallWatchdog: tasks unreadable (%s)", type(exc).__name__)
    try:
        faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
    except Exception as exc:
        log.warning("AlertStallWatchdog: faulthandler dump failed (%s)", type(exc).__name__)


def start_watchdog(get_age: Callable[[], Optional[float]], get_loop: Callable[[], Optional[asyncio.AbstractEventLoop]],
                   get_thread: Callable[[], Optional[threading.Thread]], extra: Callable[[], str] = lambda: "",
                   health: Optional[Callable[[], str]] = None) -> threading.Thread:
    def _run():
        last_dump = 0.0
        last_health = 0.0
        while True:
            time.sleep(CHECK_SECONDS)
            try:
                if health is not None and time.monotonic() - last_health >= HEALTH_SECONDS:
                    last_health = time.monotonic()
                    log.warning(health()[:600])  # warning so it prints at any production log level (1 line/min)
                age = get_age()
                if age is None or age < STALL_SECONDS:
                    last_dump = 0.0
                    continue
                now = time.monotonic()
                if last_dump and now - last_dump < REPEAT_SECONDS:
                    continue
                last_dump = now
                th = get_thread()
                dump_once(get_loop(), getattr(th, "ident", None), age, extra())
            except Exception as exc:
                log.warning("AlertStallWatchdog error (%s)", type(exc).__name__)

    t = threading.Thread(target=_run, name="alert-stall-watchdog", daemon=True)
    t.start()
    return t
