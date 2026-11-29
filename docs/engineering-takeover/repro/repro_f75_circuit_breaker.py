"""Local pure repro: core_engine.CircuitBreaker never resets failure_count on success while CLOSED."""
import asyncio
from capitalguard.infrastructure.core_engine import CircuitBreaker
async def ok(): return "ok"
async def bad(): raise RuntimeError("x")
async def main():
    cb = CircuitBreaker("t", failure_threshold=5)
    for i in range(5):
        try: await cb.execute(bad)
        except RuntimeError: pass
        print("after failure", i + 1, "state =", cb.state, "failure_count =", cb.failure_count)
        if cb.state == "OPEN":
            break
        for _ in range(1000):          # 1000 successes between each failure
            await cb.execute(ok)
    try:
        await cb.execute(ok)
    except Exception as e:
        print("next call after 5 failures spread over 4000 successes:", type(e).__name__)
asyncio.run(main())
