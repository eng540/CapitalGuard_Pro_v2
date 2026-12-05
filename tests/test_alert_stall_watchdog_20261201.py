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
    with caplog.at_level(logging.WARNING):
        w.start_watchdog(lambda: 0.1, lambda: None, lambda: None, health=lambda: "AlertHealth: price_queue=3/5000 router_lag_s=0.2")
        deadline = time.time() + 3
        while "AlertHealth" not in caplog.text and time.time() < deadline:
            time.sleep(0.02)
    assert "AlertHealth: price_queue=3/5000" in caplog.text
