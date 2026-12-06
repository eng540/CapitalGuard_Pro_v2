import asyncio, logging, threading, time
from capitalguard.application.services import alert_stall_watchdog as w


def test_dump_names_the_await_and_has_no_payload(caplog):
    loop = asyncio.new_event_loop()
    ev = {}
    started = threading.Event()

    async def stuck():
        started.set()
        await asyncio.Event().wait()

    def run():
        asyncio.set_event_loop(loop)
        ev["task"] = loop.create_task(stuck(), name="router")  # strong ref: a pending task must never be garbage-collected
        ev["id"] = threading.get_ident()
        loop.run_forever()

    ready = threading.Event()
    th = threading.Thread(target=run, daemon=True); th.start()
    loop.call_soon_threadsafe(ready.set); assert ready.wait(2); assert started.wait(2)
    with caplog.at_level(logging.ERROR):
        w.dump_once(loop, ev["id"], 200.0, " (price_queue=3)")
    loop.call_soon_threadsafe(loop.stop)
    text = caplog.text
    assert "no tick routed for 200s" in text and "router pending" in text and "stuck" in text and "price_queue=3" in text
    # Cleanup: cancel the pending task and close the loop. A dropped pending task is
    # destroyed by the cyclic GC at an arbitrary later point, logging
    # "Task was destroyed but it is pending!" (with exc_info=False) inside whatever
    # unrelated test happens to be running then.
    th.join(2)
    loop.call_soon_threadsafe(ev["task"].cancel)
    try:
        loop.run_until_complete(ev["task"])
    except asyncio.CancelledError:
        pass
    loop.close()


def test_the_dump_test_leaves_no_pending_task(caplog):
    """Regression: after the dump test, a GC must not emit "Task was destroyed"
    into an unrelated test (the flake root cause: a leaked pending task)."""
    import gc
    test_dump_names_the_await_and_has_no_payload(caplog)
    before = len(caplog.records)
    gc.collect()
    assert all("Task was destroyed" not in r.getMessage() for r in caplog.records[before:])


def test_start_watchdog_fires_only_when_stalled(monkeypatch, caplog):
    monkeypatch.setattr(w, "CHECK_SECONDS", 0.05)
    monkeypatch.setattr(w, "STALL_SECONDS", 1.0)
    ages = iter([0.1, 0.1, 5.0])
    calls = []
    monkeypatch.setattr(w, "dump_once", lambda *a, **k: calls.append(a))
    last = {"v": 0.1}
    def age():
        try: last["v"] = next(ages)
        except StopIteration: pass
        return last["v"]
    w.start_watchdog(age, lambda: None, lambda: None)
    deadline = time.time() + 3
    while not calls and time.time() < deadline:
        time.sleep(0.02)
    time.sleep(0.15)
    assert len(calls) == 1


def test_health_line_logged_without_stall(monkeypatch, caplog):
    import logging
    monkeypatch.setattr(w, "CHECK_SECONDS", 0.05)
    monkeypatch.setattr(w, "HEALTH_SECONDS", 0.0)
    expected = "AlertHealth: price_queue=3/5000"
    with caplog.at_level(logging.WARNING):
        # A watchdog thread leaked by another test shares these module-level intervals and logs its own AlertHealth line
        # first (seen in CI: price_queue=0/5000). The wait must be for this test's own line, not any AlertHealth line.
        w.start_watchdog(lambda: 0.1, lambda: None, lambda: None, health=lambda: "AlertHealth: price_queue=0/5000 decoy")
        deadline = time.time() + 3
        while "decoy" not in caplog.text and time.time() < deadline:
            time.sleep(0.02)
        assert "decoy" in caplog.text
        w.start_watchdog(lambda: 0.1, lambda: None, lambda: None, health=lambda: expected + " router_lag_s=0.2")
        deadline = time.time() + 3
        while expected not in caplog.text and time.time() < deadline:
            time.sleep(0.02)
    assert expected in caplog.text
