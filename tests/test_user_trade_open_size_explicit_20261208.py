"""Live finding (12:18, WATCH press): user_trades.open_size_percent is NOT NULL with NO server default in the live DB
(migration 20251208_add_user_trade_open_size drops it), but the test DB is built from the model, which still has the default,
so the forward creation path (which did not set the column) passed tests and failed live with IntegrityError.
This test pins that the forward path sets the column itself, by reading the instance before the INSERT."""
import asyncio

import pytest
from sqlalchemy import event

from capitalguard.infrastructure.db.models import UserTrade
from tests.test_watch_first_caller_20261208 import _svc, _review  # noqa: F401
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401


def test_the_forward_path_sets_open_size_before_the_insert(registry, monkeypatch):
    monkeypatch.setenv("WATCH_CREATION_ENABLED", "1")
    s = registry()
    analyst, _ = _analyst(s, 883001)
    seen = []

    def _capture(mapper, connection, target):
        seen.append(target.__dict__.get("open_size_percent"))

    event.listen(UserTrade, "before_insert", _capture)
    try:
        assert _review(_svc(), analyst, s)["success"] is True
    finally:
        event.remove(UserTrade, "before_insert", _capture)
    assert seen and all(v is not None and float(v) == 100.0 for v in seen)
