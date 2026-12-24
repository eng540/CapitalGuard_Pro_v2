"""Outputs D, third reviewer round (head b436817a): two blockers.

1. The values editor accepted a stated-but-malformed target share as the
   unstated null ("47800@50 48500@0,47" stored like "48500@-").  Only the
   deliberate "@-" marker may carry null; every malformed stated share is
   refused before the draft is touched, and "@-" is preserved.
2. The upgrade-notice sender had no shared claim: a second sender (sweep,
   owner entry, requester resubmission) could pass the same check and send
   the same request, and a due-selected id could be sent after a backoff
   was recorded.  Sending is now one atomic claim with a recoverable
   lease, due-ness rechecked at claim time, and unconfirmed Telegram
   outcomes held to lease expiry instead of racing an immediate resend.
"""
import asyncio
import copy
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from capitalguard.interfaces.telegram import text_signal_handler as tsh
from tests.test_outputs_d_blockers2_20261224 import _fixed_preview


# ---------- blocker 1: malformed stated share is never the unstated null ----------

@pytest.mark.parametrize("targets", [
    "47800@50 48500@0,47",   # ambiguous comma: refused, never 47, never null
    "47800@50 48500@abc",
    "47800@50 48500@",       # empty stated share
    "47800@50 48500@-5",
    "47800@50 48500@50@60",
    "47800@50 48500@-%",
    "48500@0,47",
])
def test_malformed_stated_share_refused_draft_untouched(targets):
    preview = _fixed_preview()
    before = copy.deepcopy(preview)
    with pytest.raises(ValueError):
        tsh.apply_preview_value_fields(preview, {"targets": targets})
    assert preview == before  # refused before any draft mutation


def test_deliberate_unstated_marker_still_preserved():
    preview = _fixed_preview()
    edited = tsh.apply_preview_value_fields(
        preview, {"targets": "47900@50 48500@-"})
    assert [t["close_percent"] for t in edited["targets"]] == [50.0, None]
    # And a stated valid share beside it is stored as stated, not null.
    edited = tsh.apply_preview_value_fields(
        preview, {"targets": "47900@50 48500@50"})
    assert [t["close_percent"] for t in edited["targets"]] == [50.0, 50.0]


# ---------- blocker 2: atomic claim across every sender ----------

@pytest.fixture()
def upgrade_db(tmp_path, monkeypatch):
    """File-backed SQLite so concurrent senders use real separate
    connections/transactions, like production Postgres sessions."""
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest, User
    from capitalguard.interfaces.telegram import commands as c
    engine = create_engine(
        f"sqlite:///{tmp_path}/upgrade.db",
        connect_args={"check_same_thread": False, "timeout": 30})

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.close()

    User.__table__.create(engine)
    AnalystUpgradeRequest.__table__.create(engine)
    factory = sessionmaker(engine, expire_on_commit=False)

    @contextmanager
    def scope():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr("capitalguard.infrastructure.db.uow.session_scope", scope)
    monkeypatch.setattr(c.settings, "TELEGRAM_ADMIN_CHAT_ID", "999", raising=False)
    return factory


def _seed(factory, **kw):
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    with factory() as s:
        row = AnalystUpgradeRequest(
            telegram_user_id=5, status="pending", requester_name="M", **kw)
        s.add(row)
        s.commit()
        return row.id


def _row(factory, request_id):
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    with factory() as s:
        row = s.get(AnalystUpgradeRequest, request_id)
        s.expunge(row)
        return row


def _aware(value):
    # SQLite round-trips DateTime(timezone=True) as naive UTC.
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _bot(side_effect=None):
    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=side_effect)
    return bot


def test_concurrent_senders_send_exactly_once(upgrade_db):
    from capitalguard.interfaces.telegram import commands as c
    request_id = _seed(upgrade_db)

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        sends = 0

        async def blocking_send(**_kw):
            nonlocal sends
            sends += 1
            entered.set()
            await release.wait()

        bot = _bot(side_effect=blocking_send)
        first = asyncio.create_task(c._deliver_upgrade_notice(bot, request_id))
        await asyncio.wait_for(entered.wait(), 5)
        # While the first sender is inside the Telegram await, a manual
        # resubmission and the due sweep both contend for the same row.
        manual, swept = await asyncio.gather(
            c._deliver_upgrade_notice(bot, request_id),
            c.deliver_pending_upgrade_notices(bot))
        assert manual is False and swept == 0
        assert sends == 1  # neither contender sent
        release.set()
        assert await asyncio.wait_for(first, 5) is True
        assert sends == 1

    asyncio.run(scenario())
    row = _row(upgrade_db, request_id)
    assert row.owner_notified_at is not None
    assert row.owner_notice_attempts == 1
    assert row.owner_notice_claim_token is None
    assert row.owner_notice_claim_expires_at is None
    assert row.owner_notice_next_at is None


def test_due_selection_rechecked_at_claim_time(upgrade_db):
    from capitalguard.interfaces.telegram import commands as c
    # Selected while due, then a backoff lands before the send: the due
    # path must not send early.  The requester's explicit manual retry
    # still may (existing behaviour), under the same claim.
    request_id = _seed(
        upgrade_db, owner_notice_attempts=1,
        owner_notice_next_at=datetime.now(timezone.utc) + timedelta(hours=1))
    bot = _bot()
    assert asyncio.run(
        c._deliver_upgrade_notice(bot, request_id, due_only=True)) is False
    assert bot.send_message.await_count == 0
    assert asyncio.run(c._deliver_upgrade_notice(bot, request_id)) is True
    assert bot.send_message.await_count == 1


def test_expired_claim_is_recoverable_live_claim_blocks(upgrade_db):
    from capitalguard.interfaces.telegram import commands as c
    now = datetime.now(timezone.utc)
    request_id = _seed(
        upgrade_db, owner_notice_attempts=1,
        owner_notice_next_at=now - timedelta(minutes=1),
        owner_notice_claim_token="dead-sender",
        owner_notice_claim_expires_at=now + timedelta(minutes=5))
    bot = _bot()
    assert asyncio.run(c.deliver_pending_upgrade_notices(bot)) == 0
    assert asyncio.run(c._deliver_upgrade_notice(bot, request_id)) is False
    assert bot.send_message.await_count == 0
    # Lease expires (crash/cancellation): the next due sweep recovers it.
    with upgrade_db() as s:
        from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
        row = s.get(AnalystUpgradeRequest, request_id)
        row.owner_notice_claim_expires_at = now - timedelta(seconds=1)
        s.commit()
    assert asyncio.run(c.deliver_pending_upgrade_notices(bot)) == 1
    assert bot.send_message.await_count == 1
    row = _row(upgrade_db, request_id)
    assert row.owner_notified_at is not None
    assert row.owner_notice_claim_token is None


def test_unconfirmed_outcome_held_to_lease_then_recovered(upgrade_db):
    from telegram.error import TimedOut
    from capitalguard.interfaces.telegram import commands as c
    request_id = _seed(upgrade_db)
    bot = _bot(side_effect=TimedOut())
    assert asyncio.run(c._deliver_upgrade_notice(bot, request_id)) is False
    row = _row(upgrade_db, request_id)
    assert row.owner_notified_at is None  # never claimed delivered
    assert row.owner_notice_claim_token is not None  # held, not released
    assert _aware(row.owner_notice_next_at) == _aware(row.owner_notice_claim_expires_at)
    assert _aware(row.owner_notice_claim_expires_at) > datetime.now(timezone.utc)
    # No immediate second send from any entry point while unconfirmed.
    bot2 = _bot()
    assert asyncio.run(c._deliver_upgrade_notice(bot2, request_id)) is False
    assert asyncio.run(c.deliver_pending_upgrade_notices(bot2)) == 0
    assert bot2.send_message.await_count == 0
    # After lease expiry the due sweep retries (bounded at-least-once).
    with upgrade_db() as s:
        from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
        r = s.get(AnalystUpgradeRequest, request_id)
        past = datetime.now(timezone.utc) - timedelta(seconds=1)
        r.owner_notice_claim_expires_at = past
        r.owner_notice_next_at = past
        s.commit()
    assert asyncio.run(c.deliver_pending_upgrade_notices(bot2)) == 1
    assert bot2.send_message.await_count == 1


def test_definite_rejection_releases_claim_with_backoff(upgrade_db):
    from telegram.error import BadRequest, RetryAfter
    from capitalguard.interfaces.telegram import commands as c
    request_id = _seed(upgrade_db)
    bot = _bot(side_effect=BadRequest("chat not found"))
    assert asyncio.run(c._deliver_upgrade_notice(bot, request_id)) is False
    row = _row(upgrade_db, request_id)
    assert row.owner_notified_at is None
    assert row.owner_notice_claim_token is None
    assert row.owner_notice_claim_expires_at is None
    assert _aware(row.owner_notice_next_at) > datetime.now(timezone.utc)
    # Due sweep respects the backoff; RetryAfter's own delay is honoured.
    bot2 = _bot(side_effect=RetryAfter(7200))
    assert asyncio.run(c.deliver_pending_upgrade_notices(bot2)) == 0
    assert asyncio.run(c._deliver_upgrade_notice(bot2, request_id)) is False
    row = _row(upgrade_db, request_id)
    assert row.owner_notice_claim_token is None
    assert _aware(row.owner_notice_next_at) > (
        datetime.now(timezone.utc) + timedelta(seconds=7000))
