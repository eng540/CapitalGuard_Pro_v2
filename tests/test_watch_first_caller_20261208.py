"""M3 PR6: the first caller of the WATCH writer, the review card's WATCH action, behind WATCH_CREATION_ENABLED.
Flag tests use the real environment default (absence = off) and the real writer and the real dedup ledger: nothing of the
writer or the gate is mocked. Rejections carry a stable `code`."""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal as D
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services.dedup_service import DedupLedgerService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatus
from tests.test_leverage_input_20261207 import _FWD_DATA, _forward_service  # noqa: F401
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401

T0 = datetime(2026, 12, 8, 0, 25, 37, tzinfo=timezone.utc)
CH = {"id": -100777, "title": "Ch"}


def _svc():
    svc = _forward_service()
    svc.dedup_service = DedupLedgerService()                  # the real ledger, not the fixture's mock
    return svc


def _review(svc, analyst, s, data=None, published=T0, channel=CH):
    return asyncio.run(svc.create_watch_from_review_async(
        str(analyst.telegram_user_id), dict(data or _FWD_DATA), "fwd", published, channel, s))


@pytest.fixture
def flag_on(monkeypatch):
    monkeypatch.setenv("WATCH_CREATION_ENABLED", "1")


def test_the_environment_default_is_off(registry, monkeypatch):
    monkeypatch.delenv("WATCH_CREATION_ENABLED", raising=False)
    s = registry()
    analyst, _ = _analyst(s, 881001)
    svc = _svc()
    assert svc.watch_creation_enabled() is False
    r = _review(svc, analyst, s)
    assert r["success"] is False and r["code"] == "WATCH_DISABLED" and s.query(UserTrade).count() == 0


@pytest.mark.parametrize("val", ["", "0", "false", "off", "no"])
def test_other_off_values_stay_off(registry, monkeypatch, val):
    monkeypatch.setenv("WATCH_CREATION_ENABLED", val)
    assert _svc().watch_creation_enabled() is False


@pytest.mark.parametrize("val", ["1", "true", "TRUE", "yes", "on"])
def test_on_values(monkeypatch, val):
    monkeypatch.setenv("WATCH_CREATION_ENABLED", val)
    assert _svc().watch_creation_enabled() is True


def test_flag_on_writes_a_watch_row_with_the_real_writer(registry, flag_on):
    s = registry()
    analyst, _ = _analyst(s, 881002)
    r = _review(_svc(), analyst, s)
    assert r["success"] is True
    row = s.query(UserTrade).one()
    assert (row.status, row.tracking_kind, row.is_personal) == (UserTradeStatus.WATCHLIST, "WATCH", False)
    assert row.original_published_at.replace(tzinfo=timezone.utc) == T0 and row.activated_at is None
    assert row.watched_channel_id is not None                       # the card's channel reached the writer


def test_a_missing_publish_time_is_rejected_never_rebased(registry, flag_on):
    s = registry()
    analyst, _ = _analyst(s, 881003)
    r = _review(_svc(), analyst, s, published=None)
    assert r["success"] is False and r["code"] == "PUBLISH_TIME_MISSING" and s.query(UserTrade).count() == 0


@pytest.mark.parametrize("patch,code", [
    ({"entry": None, "entry_kind": "MARKET"}, "ENTRY_PENDING"),
    ({"entry": None, "entry_kind": "ZONE"}, "ENTRY_PENDING"),
    ({"market": "Margin"}, "MARKET_UNKNOWN"),
    ({"side": "SIDEWAYS"}, "SIDE_INVALID"),
])
def test_an_unusable_reading_is_rejected_with_its_code_and_creates_nothing(registry, flag_on, patch, code):
    s = registry()
    analyst, _ = _analyst(s, 881010)
    r = _review(_svc(), analyst, s, data=dict(_FWD_DATA, **patch))
    assert r["success"] is False and r["code"] == code and s.query(UserTrade).count() == 0


def test_an_unknown_source_gives_a_watch_without_a_channel(registry, flag_on):
    s = registry()
    analyst, _ = _analyst(s, 881004)
    assert _review(_svc(), analyst, s, channel=None)["success"] is True
    row = s.query(UserTrade).one()
    assert row.tracking_kind == "WATCH" and row.watched_channel_id is None


def test_the_same_signal_forwarded_again_without_a_channel_reaches_the_dedup_branch(registry, flag_on):
    """(d) the fingerprint works without a channel id; the second watch is a duplicate and writes nothing."""
    s = registry()
    analyst, _ = _analyst(s, 881005)
    svc = _svc()
    assert _review(svc, analyst, s, channel=None)["success"] is True
    r = _review(svc, analyst, s, channel=None)
    assert r["success"] is False and r.get("duplicate") is True and s.query(UserTrade).count() == 1


def test_a_watch_then_the_same_signal_as_a_personal_trade_points_to_the_conversion(registry, flag_on):
    """(c) the #594 branch: the personal forward is refused as a duplicate and names the live watch item."""
    s = registry()
    analyst, _ = _analyst(s, 881006)
    svc = _svc()
    assert _review(svc, analyst, s, channel=None)["success"] is True
    watch = s.query(UserTrade).one()
    r = asyncio.run(svc.create_trade_from_forwarding_async(
        user_id=str(analyst.telegram_user_id), trade_data=dict(_FWD_DATA), original_text="fwd", db_session=s,
        status_to_set="WATCHLIST", original_published_at=T0, channel_info=None))
    assert r["success"] is False and r["duplicate"] is True and r["watch_trade_id"] == watch.id
    assert "watch item" in r["error"] and s.query(UserTrade).count() == 1


# --- the handler: flag off is the old behaviour, flag on routes WATCH to the adapter ---
import types as _types
from tests.test_f48_sites_reached import _ctx, _review as _run_card
from capitalguard.interfaces.telegram.forward_parsing_handler import CallbackAction, CallbackBuilder, CallbackNamespace


class _FakeTrade:
    def __init__(self, watch_result=None):
        self.calls = []
        self.watch_result = watch_result or {"success": True, "trade_id": 7, "asset": "BTC"}

    def _validate_recommendation_data(self, **k):
        return None

    async def create_trade_from_forwarding_async(self, **k):
        self.calls.append(("hinge", k))
        return {"success": True, "trade_id": 5, "asset": "BTC"}

    async def create_watch_from_review_async(self, **k):
        self.calls.append(("watch", k))
        return self.watch_result


def _card_ctx(published=T0):
    c = _ctx()
    c.user_data["forward_audit_data"] = {"channel_info": {"id": -100777, "title": "c"}, "original_published_at": published}
    return c


def _action(a):
    return CallbackBuilder.create(CallbackNamespace.FORWARD_PARSE, a)


@pytest.mark.asyncio
async def test_card_watch_with_the_flag_absent_is_the_old_hinge_call(monkeypatch):
    monkeypatch.delenv("WATCH_CREATION_ENABLED", raising=False)
    ts = _FakeTrade()
    await _run_card(monkeypatch, _action(CallbackAction.WATCH_CHANNEL), ts, _card_ctx())
    assert [c[0] for c in ts.calls] == ["hinge"]
    k = ts.calls[0][1]
    assert k["status_to_set"] == "WATCHLIST" and "tracking_kind" not in k


@pytest.mark.asyncio
async def test_card_watch_with_the_flag_on_goes_to_the_adapter_only(monkeypatch, flag_on):
    ts = _FakeTrade()
    await _run_card(monkeypatch, _action(CallbackAction.WATCH_CHANNEL), ts, _card_ctx())
    assert [c[0] for c in ts.calls] == ["watch"]
    k = ts.calls[0][1]
    assert k["original_published_at"] == T0 and k["channel_info"]["id"] == -100777


@pytest.mark.asyncio
async def test_card_confirm_is_untouched_by_the_flag(monkeypatch, flag_on):
    ts = _FakeTrade()
    await _run_card(monkeypatch, _action(CallbackAction.CONFIRM), ts, _card_ctx())
    assert [c[0] for c in ts.calls] == ["hinge"] and ts.calls[0][1]["status_to_set"] == "PENDING_ACTIVATION"


@pytest.mark.asyncio
async def test_a_rejection_code_reaches_the_user_text(monkeypatch, flag_on):
    from tests.test_f48_sites_reached import _Capture
    ts = _FakeTrade({"success": False, "code": "PUBLISH_TIME_MISSING", "error": "Watch item was not created (PUBLISH_TIME_MISSING)."})
    sent = await _run_card(monkeypatch, _action(CallbackAction.WATCH_CHANNEL), ts, _card_ctx(published=None))
    assert "PUBLISH_TIME_MISSING" in sent[-1]["text"]
