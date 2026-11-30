"""A late job must still run: APScheduler's default 1 s grace silently dropped finalize and retry jobs."""
from capitalguard.interfaces.telegram.historical_ai_retry import MISFIRE_KWARGS, register_ai_retry_sweeper
from telegram.ext import JobQueue
import asyncio, datetime


def test_misfire_grace_is_generous_and_coalesced():
    assert MISFIRE_KWARGS["misfire_grace_time"] >= 600 and MISFIRE_KWARGS["coalesce"] is True


def test_late_job_still_runs_with_grace_and_is_dropped_without():
    async def run(kwargs):
        jq = JobQueue()
        class _App:  # minimal application for set_application
            bot = None
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        jq.scheduler.start()
        ran = []
        async def cb(ctx):
            ran.append(1)
        when = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)  # already 5 s late
        jq.scheduler.add_job(lambda: ran.append(1), "date", run_date=when, **kwargs)
        await asyncio.sleep(0.3)
        jq.scheduler.shutdown(wait=False)
        return ran
    assert asyncio.run(run(MISFIRE_KWARGS)) == [1]
    assert asyncio.run(run({})) == []   # negative control: the default drops it silently
