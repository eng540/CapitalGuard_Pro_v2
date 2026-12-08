"""M5 acceptance pin: a WATCH item's tracking never depends on the source message. The row owns a COPY of what it needs; it has no
foreign key to a receipt or to the source message, and neither the live WATCH branch nor the replay reads one, so deleting the
source cannot stop or change tracking. (Whether a source deletion can be DETECTED is a separate, unproven question.)"""
import inspect

from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent

ALLOWED_FK = {"users.id", "recommendations.id", "watched_channels.id"}


def test_user_trade_rows_hold_no_reference_to_a_source_message_or_receipt():
    targets = {f.target_fullname for c in UserTrade.__table__.columns for f in c.foreign_keys}
    assert targets <= ALLOWED_FK, targets
    assert {f.target_fullname for c in UserTradeEvent.__table__.columns for f in c.foreign_keys} == {"user_trades.id"}
    assert not [c.name for c in UserTrade.__table__.columns if "message_id" in c.name or "receipt" in c.name]


def test_live_watch_branch_and_replay_never_read_a_source_message_or_receipt():
    for fn in (AlertService._evaluate_core_triggers, LifecycleService._replay_watch_item, LifecycleService.replay_watch_item_async,
               LifecycleService.process_watch_terminal_event):
        src = inspect.getsource(fn)
        assert "source_message" not in src and "receipt" not in src.lower(), fn.__name__
