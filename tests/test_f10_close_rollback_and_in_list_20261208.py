"""Pins (tests only): (1) a failing follower mirror inside close_recommendation_async raises and the close is never
committed; (2) the tables in the /db_defaults IN-list are exactly the tables of DB_DEFAULTS_EXPECTED."""
import asyncio
import inspect
import re
from decimal import Decimal
from types import SimpleNamespace

import pytest

from capitalguard.application.services import historical_inspect_service as h
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import RecommendationStatusEnum
from tests.test_financial_trading_reality_regression_matrix import _FakeRepo, _FakeSession


def _rec():
    return SimpleNamespace(id=1, public_ref="REC-1", status=RecommendationStatusEnum.ACTIVE, analyst_id=1,
                           open_size_percent=Decimal("100"), entry=Decimal("100"), side="LONG", asset="BTCUSDT",
                           stop_loss=Decimal("90"), targets=[], events=[], native_order_kind=None, market="Futures", profit_stop_active=False, profit_stop_mode="NONE")


def _svc(sync):
    svc = LifecycleService(_FakeRepo(_rec()), SimpleNamespace())
    committed = []

    async def commit(*a, **k):
        committed.append(1)

    async def noop(*a, **k):
        return None
    svc._sync_tracked_trades_from_recommendation = sync
    svc._commit_and_dispatch = commit
    svc.notify_reply = noop
    return svc, committed


def test_follower_mirror_failure_stops_the_close_before_commit():
    async def boom(*a, **k):
        raise RuntimeError("mirror failed")
    svc, committed = _svc(boom)
    with pytest.raises(RuntimeError, match="mirror failed"):
        asyncio.run(svc.close_recommendation_async(1, None, Decimal("110"), _FakeSession(), "SL_HIT"))
    assert committed == []


def test_without_the_failure_the_same_close_commits():
    async def ok(*a, **k):
        return None
    svc, committed = _svc(ok)
    asyncio.run(svc.close_recommendation_async(1, None, Decimal("110"), _FakeSession(), "SL_HIT"))
    assert committed == [1]


def test_in_list_tables_equal_expected_tables():
    src = inspect.getsource(h.db_defaults)
    listed = set(re.findall(r"'([a-z_]+)'", src.split("table_name IN")[1].split('"))')[0]))
    assert listed == {t for t, _ in h.DB_DEFAULTS_EXPECTED}
