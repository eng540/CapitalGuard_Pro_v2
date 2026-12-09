"""M3 first WATCH writer (gate (a)/(d)): a SignalCandidate becomes a WATCHLIST row with tracking_kind WATCH through the single
creation hinge. The writer is tested directly; only its (future) caller is gated. Never ACTIVATED, never in the portfolio,
never a second creator."""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from capitalguard.domain.signal_candidate import from_reading
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_leverage_input_20261207 import _FWD_DATA, _forward_service  # noqa: F401
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401

T0 = datetime(2026, 12, 8, 0, 25, 37, tzinfo=timezone.utc)
READING = {"asset": "BTCUSDT", "side": "LONG", "entry": Decimal("60000"), "stop_loss": Decimal("59000"),
           "targets": [{"price": Decimal("62000"), "close_percent": 100.0}]}


def _cand(**kw):
    return from_reading(dict(READING, **kw), original_published_at=T0, channel_info={"id": -100777, "title": "Ch"})


def _watch(s, analyst, cand):
    return asyncio.run(_forward_service().create_watch_from_candidate(str(analyst.telegram_user_id), cand, "fwd", s))


def test_writes_a_watchlist_watch_row(registry):
    s = registry()
    analyst, _ = _analyst(s, 880802)
    assert _watch(s, analyst, _cand(market="Spot")).get("success") is True
    row = s.query(UserTrade).one()
    assert (row.status, row.tracking_kind, row.is_personal) == (UserTradeStatusEnum.WATCHLIST, "WATCH", False)
    assert (row.market, row.market_assumed) == ("Spot", False)
    assert (row.asset, row.side, row.entry, row.stop_loss) == ("BTCUSDT", "LONG", Decimal("60000"), Decimal("59000"))
    assert row.original_published_at.replace(tzinfo=timezone.utc) == T0 and row.activated_at is None
    ev = s.query(UserTradeEvent).filter_by(user_trade_id=row.id).one()
    assert ev.event_type == "FORWARDED" and ev.event_data["tracking_kind"] == "WATCH"


def test_unstated_market_is_futures_assumed(registry):
    s = registry()
    analyst, _ = _analyst(s, 880803)
    assert _watch(s, analyst, _cand()).get("success") is True
    row = s.query(UserTrade).one()
    assert (row.market, row.market_assumed) == ("Futures", True)


def test_the_hinge_dedup_runs_with_the_candidate_channel_and_a_duplicate_writes_nothing(registry):
    """The fixture's dedup is a mock, so this pins the wiring: the candidate's channel reaches the dedup check and a
    duplicate decision stops the write (the ledger itself is covered by the dedup tests)."""
    import types
    s = registry()
    analyst, _ = _analyst(s, 880804)
    svc = _forward_service()
    svc.dedup_service.check_and_record.return_value = types.SimpleNamespace(duplicate=True, fingerprint="fp", ledger=object())
    r = asyncio.run(svc.create_watch_from_candidate(str(analyst.telegram_user_id), _cand(), "fwd", s))
    assert r.get("duplicate") is True and s.query(UserTrade).count() == 0
    kw = svc.dedup_service.check_and_record.call_args.kwargs
    assert kw["source_channel_id"] == -100777 and kw["asset"] == "BTCUSDT" and kw["side"] == "LONG"


def test_watch_row_reaches_the_tracking_index_marked_watch(registry):
    s = registry()
    analyst, _ = _analyst(s, 880805)
    assert _watch(s, analyst, _cand(market="Spot")).get("success") is True     # a STATED market (owner item 1: an assumed one is not indexed until confirmed)
    rows = [d for d in RecommendationRepository().list_all_active_triggers_data(s) if d["item_type"] == "user_trade"]
    assert len(rows) == 1 and rows[0]["tracking_kind"] == "WATCH"


@pytest.mark.parametrize("kind,status,ok", [(None, "WATCHLIST", True), ("PERSONAL", "WATCHLIST", True), ("PERSONAL", "PENDING_ACTIVATION", True),
                                            ("WATCH", "WATCHLIST", True), ("WATCH", "PENDING_ACTIVATION", False), ("WATCH", "ACTIVATED", False),
                                            ("BOGUS", "WATCHLIST", False), ("", "WATCHLIST", False)])
def test_hinge_tracking_kind_rules(registry, kind, status, ok):
    s = registry()
    analyst, _ = _analyst(s, 880810 + len(kind or "n") * 10 + len(status))
    r = asyncio.run(_forward_service().create_trade_from_forwarding_async(
        user_id=str(analyst.telegram_user_id), trade_data=dict(_FWD_DATA), original_text="fwd", db_session=s,
        status_to_set=status, original_published_at=None, channel_info=None, tracking_kind=kind))
    assert bool(r.get("success")) is ok
    assert s.query(UserTrade).count() == (1 if ok else 0)
    if ok:
        assert s.query(UserTrade).one().tracking_kind == kind


def test_existing_callers_leave_tracking_kind_null(registry):
    s = registry()
    analyst, _ = _analyst(s, 880830)
    r = asyncio.run(_forward_service().create_trade_from_forwarding_async(
        user_id=str(analyst.telegram_user_id), trade_data=dict(_FWD_DATA), original_text="fwd", db_session=s,
        status_to_set="WATCHLIST", original_published_at=None, channel_info=None))
    assert r.get("success") is True
    row = s.query(UserTrade).one()
    assert row.tracking_kind is None and row.is_personal is True
    assert "tracking_kind" not in s.query(UserTradeEvent).filter_by(user_trade_id=row.id).one().event_data


def test_status_and_kind_are_constants_not_parameters():
    import inspect
    from capitalguard.application.services.creation_service import CreationService, _WATCH_KIND, _WATCH_STATUS
    params = set(inspect.signature(CreationService.create_watch_from_candidate).parameters)
    assert params == {"self", "user_id", "candidate", "original_text", "db_session"}
    assert (_WATCH_STATUS, _WATCH_KIND) == ("WATCHLIST", "WATCH")


def test_entry_rule_a_zone_candidate_stores_its_numeric_entry(registry):
    s = registry()
    analyst, _ = _analyst(s, 880806)
    c = _cand(entry_kind="ZONE", entry_high=Decimal("60500"))
    assert _watch(s, analyst, c).get("success") is True
    row = s.query(UserTrade).one()
    assert row.entry == Decimal("60000") and row.status == UserTradeStatusEnum.WATCHLIST


def test_a_pending_entry_never_reaches_the_writer():
    from capitalguard.domain.signal_candidate import CandidateError
    with pytest.raises(CandidateError) as e:
        _cand(entry=None, entry_kind="MARKET")
    assert str(e.value) == "ENTRY_PENDING"


def test_unknown_source_creates_a_watch_without_a_channel(registry):
    """v4.1 M3 acceptance: an unknown source (no channel) still creates a WATCH, with no channel link."""
    s = registry()
    analyst, _ = _analyst(s, 880810)
    cand = from_reading(dict(READING), original_published_at=T0, channel_info=None)
    assert _watch(s, analyst, cand).get("success") is True
    row = s.query(UserTrade).one()
    assert (row.status, row.tracking_kind, row.is_personal) == (UserTradeStatusEnum.WATCHLIST, "WATCH", False)
    assert row.watched_channel_id is None


def test_a_known_source_links_its_channel_unlike_an_unknown_one(registry):
    """Pairs with the unknown-source test: the same writer links the channel when one is given, so the null above is a real branch."""
    s = registry()
    analyst, _ = _analyst(s, 880811)
    assert _watch(s, analyst, _cand()).get("success") is True
    assert s.query(UserTrade).one().watched_channel_id is not None


def _real_dedup_service():
    """The forward service with the REAL dedup ledger (the shared helper mocks it)."""
    from capitalguard.application.services.dedup_service import DedupLedgerService
    svc = _forward_service()
    svc.dedup_service = DedupLedgerService(window_seconds=300)
    return svc


def test_two_presses_create_one_watch_with_the_real_ledger(registry):
    """v4.1 M3 acceptance 'two presses do not duplicate', through the real dedup ledger (not a mock)."""
    s = registry()
    analyst, _ = _analyst(s, 880812)
    svc = _real_dedup_service()
    uid = str(analyst.telegram_user_id)
    first = asyncio.run(svc.create_watch_from_candidate(uid, _cand(), "fwd", s))
    second = asyncio.run(svc.create_watch_from_candidate(uid, _cand(), "fwd", s))
    assert first.get("success") is True
    assert second.get("duplicate") is True and second.get("success") is not True
    assert s.query(UserTrade).count() == 1
    assert s.query(UserTradeEvent).count() == 1


def test_unknown_source_creates_no_watched_channel_row(registry):
    """Waffar's note on the unknown-source test: no channel link AND no WatchedChannel row is written."""
    from capitalguard.infrastructure.db.models import WatchedChannel
    s = registry()
    analyst, _ = _analyst(s, 880813)
    before = s.query(WatchedChannel).count()
    cand = from_reading(dict(READING), original_published_at=T0, channel_info=None)
    assert _watch(s, analyst, cand).get("success") is True
    assert s.query(WatchedChannel).count() == before
