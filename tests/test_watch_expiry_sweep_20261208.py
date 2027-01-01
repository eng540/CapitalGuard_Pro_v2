"""Owner 86489571 (2026-12-09, replacing M3's 30-day rule): a WATCH item NEVER ends by age — continuous tracking.
The age-based endings are gone: no WATCH_MAX_AGE, no expiry sweep in the index-sync loop, no age branch on the
price path. Only a stop touch, the last target touch or a manual end closes an item, through the one writer.
This file pins the REMOVAL (a mutant that re-introduces an age check dies here); test_watch_final_state_20261208
pins the live behavior."""
import inspect
from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import alert_service as am
from capitalguard.application.services import lifecycle_service as lifecycle_module
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

PUB = datetime(2026, 12, 7, 10, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def life(monkeypatch, db_session):
    depth = {"n": 0}

    class Scope:
        def __enter__(self):
            depth["n"] += 1
            return db_session

        def __exit__(self, *a):
            depth["n"] -= 1
            if a[0] is None:
                db_session.commit()

    monkeypatch.setattr(lifecycle_module, "session_scope", lambda: Scope())
    svc = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    svc.alert_service = MagicMock()
    svc.alert_service.remove_single_trigger = AsyncMock()
    svc._commit_and_dispatch = AsyncMock(side_effect=lambda session, obj, rebuild_alerts=True: session.commit())
    svc._depth = depth
    return svc


def _watch(db_session, tid, published=PUB, **kw):
    """Shared WATCH-row fixture (kept for test_watch_full_tracking_20261208)."""
    user = UserRepository(db_session).find_or_create(telegram_id=tid, first_name="B")
    f = dict(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
             targets=[{"price": "110", "close_percent": 100.0}], status=UserTradeStatus.WATCHLIST,
             tracking_kind="WATCH", original_published_at=published)
    f.update(kw)
    t = UserTrade(**f)
    db_session.add(t)
    db_session.commit()
    return t


def _state(db_session, t):
    db_session.expire_all()
    row = db_session.query(UserTrade).filter(UserTrade.id == t.id).one()
    return row, [e.event_type for e in db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).all()]


def test_no_age_constant_and_no_sweep_exist():
    assert not hasattr(am, "WATCH_MAX_AGE")
    assert not hasattr(AlertService, "_expire_stale_watch_items")
    assert not hasattr(AlertService, "WATCH_EXPIRY_SWEEP_LIMIT")


def test_no_age_check_anywhere_in_the_engine():
    import ast
    import textwrap
    src = inspect.getsource(AlertService)
    assert "WATCH_MAX_AGE" not in src
    assert "published_at > " not in src and "- published_at >" not in src          # no age comparison on the post time
    # The engine never ENDS an item as expired.  Reading a stored
    # terminal status is different (selective-recovery settlement
    # / snapshot proof check membership in the terminal set), so
    # "EXPIRED" may appear only inside an `in (...)` membership
    # tuple -- never assigned, returned, or passed as a new status.
    tree = ast.parse(textwrap.dedent(src))
    # Only the exact terminal-status membership expression is
    # allowed: `status in (..., "EXPIRED", ...)` -- any other
    # `value in ("EXPIRED",)` shape still fails (reviewer 20595).
    membership_literals = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and len(node.ops) == 1 \
                and isinstance(node.ops[0], ast.In) \
                and isinstance(node.left, ast.Name) \
                and node.left.id == "status" \
                and isinstance(node.comparators[0], ast.Tuple):
            for sub in node.comparators[0].elts:
                membership_literals.add(id(sub))
    offenders = [
        node.lineno for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value == "EXPIRED"
        and id(node) not in membership_literals]
    assert offenders == [], (
        f"EXPIRED used outside terminal-status membership: {offenders}")
    assert "_expire_stale_watch_items" not in inspect.getsource(AlertService._run_index_sync)


def test_creation_confirmation_has_no_age_gate():
    from capitalguard.application.services import creation_service as cs
    src = inspect.getsource(cs)
    assert "WATCH_MAX_AGE" not in src and '"expired"' not in src
