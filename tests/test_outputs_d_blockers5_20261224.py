"""Outputs D, fifth reviewer round (head 0921dd53): one blocker.

The provider RetryAfter cooldown was per-row: after request A drew a
RetryAfter to the admin chat, the same sweep walked straight to request
B — a different request, the same destination chat — and sent inside
Telegram's explicit ban; a manual resubmission of B and the owner sweep
did the same, because B's claim only checked B's own cooldown.  The
cooldown is now enforced destination-wide in the shared atomic claim
gate (an unexpired value on any row blocks every claim; sends to the
one admin chat are serialized through the claim so B cannot be claimed
just before A's RetryAfter is recorded), on every path, until expiry —
then B proceeds.  Previous tests seeded one request; these seed two.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

from tests.test_outputs_d_blockers3_20261224 import (  # noqa: F401  (fixture)
    _aware, _bot, _row, upgrade_db)


def _seed_two(factory):
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    with factory() as s:
        a = AnalystUpgradeRequest(telegram_user_id=5, status="pending",
                                  requester_name="A")
        b = AnalystUpgradeRequest(telegram_user_id=6, status="pending",
                                  requester_name="B")
        s.add_all([a, b])
        s.commit()
        return a.id, b.id


def _expire_cooldown(factory, request_id):
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    with factory() as s:
        row = s.get(AnalystUpgradeRequest, request_id)
        row.owner_notice_retry_after_until = (
            datetime.now(timezone.utc) - timedelta(seconds=1))
        s.commit()


def _assert_b_blocked_every_path(factory, bot, b_id):
    from capitalguard.interfaces.telegram import commands as c
    before = bot.send_message.await_count
    # Manual resubmission of B, due-only claim, and the owner/job sweep:
    # zero sends to the admin chat while A's cooldown stands.
    assert asyncio.run(c._deliver_upgrade_notice(bot, b_id)) is False
    assert asyncio.run(
        c._deliver_upgrade_notice(bot, b_id, due_only=True)) is False
    assert asyncio.run(c.deliver_pending_upgrade_notices(bot)) == 0
    assert bot.send_message.await_count == before
    row_b = _row(factory, b_id)
    assert row_b.owner_notified_at is None
    assert row_b.owner_notice_attempts == 0  # never even claimed


def test_sweep_retry_after_on_a_blocks_b_in_same_sweep_and_beyond(upgrade_db):
    from telegram.error import RetryAfter
    from capitalguard.interfaces.telegram import commands as c
    a_id, b_id = _seed_two(upgrade_db)
    bot = _bot(side_effect=[RetryAfter(7200), None])
    # One sweep selects both ids; A draws the RetryAfter and B, already
    # selected, must not be sent in the same sweep.
    assert asyncio.run(c.deliver_pending_upgrade_notices(bot)) == 0
    assert bot.send_message.await_count == 1
    assert bot.send_message.await_args.kwargs["chat_id"] == 999
    row_a = _row(upgrade_db, a_id)
    assert _aware(row_a.owner_notice_retry_after_until) > (
        datetime.now(timezone.utc) + timedelta(seconds=7000))
    _assert_b_blocked_every_path(upgrade_db, bot, b_id)
    # After the provider cooldown expires B proceeds (manual path).
    _expire_cooldown(upgrade_db, a_id)
    assert asyncio.run(c._deliver_upgrade_notice(bot, b_id)) is True
    assert bot.send_message.await_count == 2
    assert _row(upgrade_db, b_id).owner_notified_at is not None


def test_manual_retry_after_on_a_blocks_b_until_expiry_then_sweep(upgrade_db):
    from telegram.error import RetryAfter
    from capitalguard.interfaces.telegram import commands as c
    a_id, b_id = _seed_two(upgrade_db)
    bot = _bot(side_effect=[RetryAfter(7200), None])
    assert asyncio.run(c._deliver_upgrade_notice(bot, a_id)) is False
    assert bot.send_message.await_count == 1
    _assert_b_blocked_every_path(upgrade_db, bot, b_id)
    # Expiry: the sweep delivers B (A still in its ordinary backoff).
    _expire_cooldown(upgrade_db, a_id)
    assert asyncio.run(c.deliver_pending_upgrade_notices(bot)) == 1
    assert bot.send_message.await_count == 2
    assert _row(upgrade_db, b_id).owner_notified_at is not None
    assert _row(upgrade_db, a_id).owner_notified_at is None


def test_b_cannot_claim_while_a_in_flight_then_cooldown_binds(upgrade_db):
    """B claimed just before A's RetryAfter lands must not send inside
    the ban: destination sends serialize through the claim."""
    from telegram.error import RetryAfter
    from capitalguard.interfaces.telegram import commands as c
    a_id, b_id = _seed_two(upgrade_db)
    entered, release = asyncio.Event(), asyncio.Event()
    sends = []

    async def send(**kwargs):
        sends.append(kwargs["chat_id"])
        if len(sends) == 1:
            entered.set()
            await release.wait()
            raise RetryAfter(7200)

    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=send)

    async def scenario():
        first = asyncio.create_task(c._deliver_upgrade_notice(bot, a_id))
        await entered.wait()
        # A in flight to the admin chat: B cannot claim or send.
        assert await c._deliver_upgrade_notice(bot, b_id) is False
        assert await c.deliver_pending_upgrade_notices(bot) == 0
        assert len(sends) == 1
        release.set()
        assert await first is False  # A drew the RetryAfter
        # Now the recorded cooldown binds B on every path.
        assert await c._deliver_upgrade_notice(bot, b_id) is False
        assert await c.deliver_pending_upgrade_notices(bot) == 0
        assert len(sends) == 1

    asyncio.run(scenario())
    assert _row(upgrade_db, b_id).owner_notice_attempts == 0
    _expire_cooldown(upgrade_db, a_id)
    assert asyncio.run(c._deliver_upgrade_notice(bot, b_id)) is True
    assert sends == [999, 999]
    assert _row(upgrade_db, b_id).owner_notified_at is not None
