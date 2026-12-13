"""Analyst-recommendation journeys on real PostgreSQL through the real AlertService worker and LifecycleService.

Same isolation as test_pg_trade_scenarios: synthetic TEST* assets, fake candles (NOT live market data), fake Telegram,
disposable cg_test* database. Observed policy-open behavior (D1 entry rule, D2 PnL, exit strategy) is pinned as
observed, not as validated.
"""
import asyncio
from decimal import Decimal

import pytest

from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_pg_trade_scenarios import _Harness

D = Decimal


@pytest.fixture
def h(factory, monkeypatch):
    hh = _Harness(factory, monkeypatch)
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    hh.life.repo = RecommendationRepository()

    async def noop(*a, **k):
        return None

    for name in ("notify_reply",):
        monkeypatch.setattr(hh.life, name, noop)
    return hh


def seed_rec(h, asset="TESTBTCUSDT", side="LONG", entry="100", sl="90", targets=None, status="ACTIVE", ref="REC-TESTSCEN01", tg=9100001, shadow=False):
    from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum, User

    s = h.factory()
    u = s.query(User).filter_by(telegram_user_id=tg).first()
    if not u:
        u = User(telegram_user_id=tg, user_type="ANALYST", is_active=True)
        s.add(u)
        s.flush()
    r = Recommendation(analyst_id=u.id, asset=asset, side=side, entry=D(entry), stop_loss=D(sl),
                       targets=targets or [{"price": "110", "close_percent": 50}, {"price": "120", "close_percent": 50}],
                       status=RecommendationStatusEnum[status], public_ref=ref, open_size_percent=D("100"), is_shadow=shadow)
    s.add(r)
    s.commit()
    i = r.id
    s.close()
    return i


def rec_state(h, rid):
    from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent

    s = h.factory()
    try:
        r = s.query(Recommendation).get(rid)
        ev = [e.event_type for e in s.query(RecommendationEvent).filter_by(recommendation_id=rid).order_by(RecommendationEvent.id)]
        return {"status": r.status.value, "open": str(r.open_size_percent), "exit": None if r.exit_price is None else str(r.exit_price), "events": ev}
    finally:
        s.close()


def _ref(n):
    return f"REC-TESTSCEN{n:04d}"


def test_01_long_ladder_records_hits_partials_and_final_close(h):
    a = seed_rec(h, ref=_ref(1))
    h.tick("TESTBTCUSDT", 104, 111)
    assert rec_state(h, a) == {"status": "ACTIVE", "open": "50.00", "exit": None, "events": ["TP1_HIT", "PARTIAL"]}
    h.tick("TESTBTCUSDT", 108, 121)
    st = rec_state(h, a)
    assert st["status"] == "CLOSED" and st["open"] == "0.00" and st["exit"] == "120.00000000"
    assert st["events"] == ["TP1_HIT", "PARTIAL", "TP2_HIT", "PARTIAL", "FINAL_CLOSE"]
    h.tick("TESTBTCUSDT", 50, 200)
    assert rec_state(h, a) == st


def test_02_stop_loss_closes_at_the_stop_price(h):
    a = seed_rec(h, asset="TESTETHUSDT", ref=_ref(2))
    h.tick("TESTETHUSDT", 89, 95)
    st = rec_state(h, a)
    # OBSERVED: a stop close is recorded as FINAL_CLOSE only (no SL_HIT event on the recommendation path).
    assert st["status"] == "CLOSED" and st["exit"] == "90.00000000" and st["events"] == ["FINAL_CLOSE"]


def test_03_short_target_and_short_stop(h):
    a = seed_rec(h, asset="TESTXRPUSDT", side="SHORT", entry="100", sl="110", targets=[{"price": "90", "close_percent": 100}], ref=_ref(3))
    b = seed_rec(h, asset="TESTLTCUSDT", side="SHORT", entry="100", sl="110", targets=[{"price": "90", "close_percent": 100}], ref=_ref(4))
    h.tick("TESTXRPUSDT", 89, 95)
    assert rec_state(h, a)["status"] == "CLOSED" and rec_state(h, a)["exit"] == "90.00000000"
    h.tick("TESTLTCUSDT", 95, 111)
    assert rec_state(h, b)["status"] == "CLOSED" and rec_state(h, b)["exit"] == "110.00000000"


def test_04_pending_activates_on_touch_and_not_before(h):
    c = seed_rec(h, asset="TESTSOLUSDT", status="PENDING", ref=_ref(5))
    h.tick("TESTSOLUSDT", 101, 105)
    assert rec_state(h, c)["status"] == "PENDING" and rec_state(h, c)["events"] == []
    h.tick("TESTSOLUSDT", 99, 105)  # OBSERVED, D1 open: a touch (low <= entry) activates a LONG
    assert rec_state(h, c)["status"] == "ACTIVE" and rec_state(h, c)["events"] == ["ACTIVATED"]


def test_05_pending_whose_stop_is_hit_first_is_invalidated_not_activated(h):
    c = seed_rec(h, asset="TESTDOTUSDT", status="PENDING", ref=_ref(6))
    h.tick("TESTDOTUSDT", 85, 95)  # touches the stop level (90) and the entry (100) side: stop is checked first
    st = rec_state(h, c)
    # OBSERVED: the stop is checked first, so the recommendation is INVALIDATED and closed with no exit price.
    assert st == {"status": "CLOSED", "open": "100.00", "exit": None, "events": ["INVALIDATED"]}


def test_06_shadow_recommendation_is_never_monitored(h):
    e = seed_rec(h, asset="TESTADAUSDT", ref=_ref(7), shadow=True)
    h.tick("TESTADAUSDT", 104, 111)
    assert rec_state(h, e) == {"status": "ACTIVE", "open": "100.00", "exit": None, "events": []}


def test_07_duplicate_event_and_closed_recommendation_are_noops(h):
    a = seed_rec(h, asset="TESTATOMUSDT", ref=_ref(8))
    asyncio.run(h.life.process_tp_hit_event(a, 1, D("110")))
    asyncio.run(h.life.process_tp_hit_event(a, 1, D("110")))
    assert rec_state(h, a)["events"].count("TP1_HIT") == 1 and rec_state(h, a)["open"] == "50.00"
    h.tick("TESTATOMUSDT", 85, 95)
    closed = rec_state(h, a)
    assert closed["status"] == "CLOSED"
    asyncio.run(h.life.process_tp_hit_event(a, 2, D("120")))
    assert rec_state(h, a) == closed


def test_08_bad_trigger_price_is_refused_with_no_write(h):
    a = seed_rec(h, asset="TESTLINKUSDT", ref=_ref(9))
    for bad in (D("0"), D("-1"), D("NaN")):
        with pytest.raises(ValueError):
            asyncio.run(h.life.process_tp_hit_event(a, 1, bad))
    assert rec_state(h, a) == {"status": "ACTIVE", "open": "100.00", "exit": None, "events": []}


def test_09_gap_candle_and_same_candle_stop_and_target(h):
    g = seed_rec(h, asset="TESTNEARUSDT", ref=_ref(10))
    x = seed_rec(h, asset="TESTAVAXUSDT", ref=_ref(11))
    h.tick("TESTNEARUSDT", 100, 125)
    assert rec_state(h, g)["status"] == "CLOSED" and "TP2_HIT" in rec_state(h, g)["events"]
    h.tick("TESTAVAXUSDT", 85, 115)
    st = rec_state(h, x)
    assert st["status"] == "CLOSED" and st["exit"] == "90.00000000" and "TP1_HIT" not in st["events"]  # stop wins


def test_10_one_analyst_two_assets_progress_independently(h):
    a = seed_rec(h, asset="TESTBNBUSDT", ref=_ref(12))
    b = seed_rec(h, asset="TESTTRXUSDT", ref=_ref(13))
    h.tick("TESTBNBUSDT", 104, 111)
    assert rec_state(h, a)["events"][0] == "TP1_HIT" and rec_state(h, b)["events"] == []


def test_11_each_lifecycle_event_sends_exactly_one_reply_notice(h, monkeypatch):
    """notify_reply is stubbed in the fixture for isolation; here it records, so the notice path is covered."""
    notes = []

    async def rec_notify(rec_id, text, db_session=None, operation="REPLY"):
        notes.append((rec_id, text))

    monkeypatch.setattr(h.life, "notify_reply", rec_notify)
    a = seed_rec(h, asset="TESTSUIUSDT", ref=_ref(14))
    h.tick("TESTSUIUSDT", 104, 111)
    tp1 = [t for r, t in notes if r == a and "Hit TP1" in t]
    assert len(tp1) == 1 and "110" in tp1[0], notes
    h.tick("TESTSUIUSDT", 108, 121)
    assert len([t for r, t in notes if r == a and "Hit TP2" in t]) == 1, notes
    before = len(notes)
    h.tick("TESTSUIUSDT", 50, 200)  # closed: no further notices
    assert len(notes) == before


def test_12_duplicate_tp_event_sends_no_second_notice(h, monkeypatch):
    notes = []

    async def rec_notify(rec_id, text, db_session=None, operation="REPLY"):
        notes.append(text)

    monkeypatch.setattr(h.life, "notify_reply", rec_notify)
    a = seed_rec(h, asset="TESTAPTUSDT", ref=_ref(15))
    asyncio.run(h.life.process_tp_hit_event(a, 1, D("110")))
    asyncio.run(h.life.process_tp_hit_event(a, 1, D("110")))
    assert len([t for t in notes if "Hit TP1" in t]) == 1, notes
