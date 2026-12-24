"""Outputs D, fourth reviewer round (head 410366a0): one blocker.

RetryAfter handling did not survive the requester path: the provider
cooldown was written into ``owner_notice_next_at`` and only honoured
under ``due_only=True``, while a resubmission calls with the default
False — so a second submission could send immediately inside Telegram's
explicit cooldown while the sweep waited.  The provider cooldown is now
recorded apart from the ordinary backoff
(``owner_notice_retry_after_until``) and checked in the atomic claim on
every send path; the manual bypass of our own ordinary backoff and the
claim/lease semantics are unchanged.
"""
import asyncio
from datetime import datetime, timedelta, timezone

from tests.test_outputs_d_blockers3_20261224 import (  # noqa: F401  (fixture)
    _aware, _bot, _row, _seed, upgrade_db)


def test_retry_after_cooldown_blocks_resubmission_and_sweep(upgrade_db):
    from telegram.error import RetryAfter
    from capitalguard.interfaces.telegram import commands as c
    request_id = _seed(upgrade_db)
    bot = _bot(side_effect=RetryAfter(7200))
    assert asyncio.run(c._deliver_upgrade_notice(bot, request_id)) is False
    row = _row(upgrade_db, request_id)
    assert row.owner_notified_at is None
    assert row.owner_notice_claim_token is None  # claim released as before
    assert row.owner_notice_attempts == 1
    cooldown = _aware(row.owner_notice_retry_after_until)
    assert cooldown > datetime.now(timezone.utc) + timedelta(seconds=7000)

    # Second submission (manual path, due_only=False) and the due sweep
    # both refuse inside the provider cooldown: no send, no new attempt.
    bot2 = _bot()

    async def contenders():
        return await asyncio.gather(
            c._deliver_upgrade_notice(bot2, request_id),
            c.deliver_pending_upgrade_notices(bot2))

    manual, swept = asyncio.run(contenders())
    assert manual is False and swept == 0
    assert bot2.send_message.await_count == 0
    assert _row(upgrade_db, request_id).owner_notice_attempts == 1

    # Once the provider cooldown ends, sending is possible again: the
    # manual path may still bypass the remaining ordinary backoff.
    with upgrade_db() as s:
        from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
        r = s.get(AnalystUpgradeRequest, request_id)
        r.owner_notice_retry_after_until = (
            datetime.now(timezone.utc) - timedelta(seconds=1))
        s.commit()
    assert _aware(_row(upgrade_db, request_id).owner_notice_next_at) > (
        datetime.now(timezone.utc))  # ordinary backoff still in future
    assert asyncio.run(c._deliver_upgrade_notice(bot2, request_id)) is True
    assert bot2.send_message.await_count == 1
    row = _row(upgrade_db, request_id)
    assert row.owner_notified_at is not None
    assert row.owner_notice_retry_after_until is None
    assert row.owner_notice_next_at is None
    assert row.owner_notice_claim_token is None


def test_seeded_cooldown_alone_blocks_every_path_until_expiry(upgrade_db):
    from capitalguard.interfaces.telegram import commands as c
    now = datetime.now(timezone.utc)
    request_id = _seed(
        upgrade_db, owner_notice_attempts=1,
        owner_notice_next_at=None,
        owner_notice_retry_after_until=now + timedelta(hours=1))
    bot = _bot()
    assert asyncio.run(c._deliver_upgrade_notice(bot, request_id)) is False
    assert asyncio.run(
        c._deliver_upgrade_notice(bot, request_id, due_only=True)) is False
    assert asyncio.run(c.deliver_pending_upgrade_notices(bot)) == 0
    assert bot.send_message.await_count == 0
    # Cooldown expiry restores the sweep (claim/lease untouched).
    with upgrade_db() as s:
        from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
        r = s.get(AnalystUpgradeRequest, request_id)
        r.owner_notice_retry_after_until = now - timedelta(seconds=1)
        s.commit()
    assert asyncio.run(c.deliver_pending_upgrade_notices(bot)) == 1
    assert bot.send_message.await_count == 1


def test_ordinary_backoff_still_manually_bypassable(upgrade_db):
    # Preserved behaviour: only the provider cooldown is non-bypassable;
    # our own backoff after a definite rejection still lets the
    # requester's explicit resubmission retry at once.
    from telegram.error import BadRequest
    from capitalguard.interfaces.telegram import commands as c
    request_id = _seed(upgrade_db)
    bot = _bot(side_effect=BadRequest("chat not found"))
    assert asyncio.run(c._deliver_upgrade_notice(bot, request_id)) is False
    row = _row(upgrade_db, request_id)
    assert row.owner_notice_retry_after_until is None
    assert _aware(row.owner_notice_next_at) > datetime.now(timezone.utc)
    bot2 = _bot()
    assert asyncio.run(c.deliver_pending_upgrade_notices(bot2)) == 0
    assert asyncio.run(c._deliver_upgrade_notice(bot2, request_id)) is True
    assert bot2.send_message.await_count == 1
