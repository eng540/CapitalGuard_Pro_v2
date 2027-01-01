"""Phase-4 live wiring acceptance (owner order 2026-12-31).

The crossed-level index now selects live-tick candidates inside
AlertService; the existing evaluation loop remains the one decision
writer.  These tests prove: exact range-touch semantics against the
governing predicates, candidate selection is a superset of every
trigger that can produce an effect (results identical to evaluating
all), boundary/gap cases, trailing/BE ratchet visibility, duplicate
re-processing, concurrency, and scale.
"""
import logging
import threading
from decimal import Decimal

import pytest

from capitalguard.application.services.activation_contract import (
    entry_touched, level_touched)
from capitalguard.application.services.alert_service import AlertService
from capitalguard.domain.crossed_level_index import CrossedLevelIndex, IndexedLevel
from capitalguard.infrastructure.db.models import (
    RecommendationStatusEnum, UserTradeStatusEnum)

D = Decimal
KEY = "BTCUSDT:Futures"


def level(rec, kind, price, side="LONG", **kw):
    return IndexedLevel(rec, "Futures", "BTCUSDT", side, kind, D(price), **kw)


def touched_ids(index, low, high):
    return [(c.level.recommendation_id, c.level.kind)
            for c in index.touched(market="Futures", symbol="BTCUSDT",
                                   low_price=D(low), high_price=D(high))]


# -- Exact touch semantics vs governing predicates -------------------------
@pytest.mark.parametrize("side,entry,ref,order,low,high", [
    ("LONG", "90", "100", "LIMIT", "95", "96"),      # not reached
    ("LONG", "90", "100", "LIMIT", "89", "96"),      # reached
    ("LONG", "90", "100", "LIMIT", "85", "89"),      # gap below: reached
    ("LONG", "110", "100", "LIMIT", "95", "96"),     # wrong side, beyond tick
    ("LONG", "110", "100", "LIMIT", "95", "111"),    # wrong side travelled to
    ("LONG", "110", "100", "STOP_MARKET", "95", "109"),
    ("LONG", "110", "100", "STOP_MARKET", "95", "110"),  # boundary equality
    ("SHORT", "110", "100", "LIMIT", "104", "105"),
    ("SHORT", "110", "100", "LIMIT", "104", "111"),  # gap above
    ("SHORT", "90", "100", "LIMIT", "104", "105"),   # wrong side
    ("SHORT", "90", "100", "LIMIT", "89", "105"),
    ("SHORT", "90", "100", "STOP_MARKET", "90", "105"),
    ("LONG", "90", None, "LIMIT", "85", "89"),       # no ref: containment only
    ("LONG", "90", None, "LIMIT", "85", "95"),
    ("LONG", "90", "100", "MARKET", "200", "201"),   # market always
])
def test_entry_touch_matches_activation_contract(side, entry, ref, order, low, high):
    index = CrossedLevelIndex()
    index.add(level("r", "ENTRY", entry, side=side, state="PENDING", leg=0,
                    order_type=order,
                    reference_price=D(ref) if ref else None))
    expected = entry_touched(side, order, D(entry), low=D(low), high=D(high),
                             reference_price=D(ref) if ref else None)
    assert bool(touched_ids(index, low, high)) is expected


@pytest.mark.parametrize("side,kind,price,low,high", [
    ("LONG", "TARGET", "110", "100", "109"),
    ("LONG", "TARGET", "110", "100", "110"),
    ("LONG", "TARGET", "110", "111", "112"),   # already beyond: still a touch
    ("LONG", "STOP", "90", "91", "100"),
    ("LONG", "STOP", "90", "90", "100"),
    ("LONG", "TRAILING_STOP", "95", "94", "100"),
    ("LONG", "BREAK_EVEN", "100", "99", "101"),
    ("SHORT", "TARGET", "90", "91", "100"),
    ("SHORT", "TARGET", "90", "89", "100"),
    ("SHORT", "STOP", "110", "100", "109"),
    ("SHORT", "STOP", "110", "100", "115"),    # gap beyond stop
    ("SHORT", "TRAILING_STOP", "105", "100", "106"),
    ("SHORT", "BREAK_EVEN", "100", "99", "101"),
])
def test_level_touch_matches_activation_contract(side, kind, price, low, high):
    index = CrossedLevelIndex()
    index.add(level("r", kind, price, side=side,
                    share=D(50) if kind == "TARGET" else None,
                    target=1 if kind == "TARGET" else None))
    predicate_kind = "TP" if kind == "TARGET" else "SL"
    expected = level_touched(side, D(price), low=D(low), high=D(high),
                             kind=predicate_kind)
    assert bool(touched_ids(index, low, high)) is expected


def test_touched_is_pure_and_isolated():
    index = CrossedLevelIndex()
    index.add(level("live", "TARGET", "110", share=D(100), target=1))
    index.add(level("held", "TARGET", "110", state="HELD", share=D(100), target=1))
    index.add(IndexedLevel("spot", "Spot", "BTCUSDT", "LONG", "TARGET",
                           D("110"), share=D(100), target=1))
    index.add(IndexedLevel("eth", "Futures", "ETHUSDT", "LONG", "TARGET",
                           D("110"), share=D(100), target=1))
    first = touched_ids(index, "100", "115")
    again = touched_ids(index, "100", "115")  # re-processing: same, no consume
    assert first == again == [("live", "TARGET")]
    assert len(index) == 4


def test_move_stop_ratchet_visible_to_touched_and_never_loosens():
    index = CrossedLevelIndex()
    index.add(level("r", "STOP", "90"))
    assert touched_ids(index, "94", "100") == []
    index.move_stop("r", market="Futures", symbol="BTCUSDT",
                    new_price=D("95"), kind="TRAILING_STOP")
    assert touched_ids(index, "94", "100") == [("r", "TRAILING_STOP")]
    index.move_stop("r", market="Futures", symbol="BTCUSDT",
                    new_price=D("100"), kind="BREAK_EVEN")
    assert touched_ids(index, "99", "101") == [("r", "BREAK_EVEN")]
    with pytest.raises(ValueError):
        index.move_stop("r", market="Futures", symbol="BTCUSDT",
                        new_price=D("98"), kind="TRAILING_STOP")


def test_touched_at_scale_returns_only_hits():
    # Realistic geometry: LONG targets above price, stops below it.
    index = CrossedLevelIndex()
    index.bulk_add(level(f"r{i}", "TARGET", str(30000 + i),
                         share=D(100), target=1) for i in range(50000))
    index.bulk_add(level(f"s{i}", "STOP", str(29994 - i) if i < 20000 else str(9994 - (i % 9000)))
                   for i in range(50000))
    quiet = index.touched(market="Futures", symbol="BTCUSDT",
                          low_price=D("29995"), high_price=D("29999"))
    assert quiet == ()
    hits = index.touched(market="Futures", symbol="BTCUSDT",
                         low_price=D("29995"), high_price=D("30010"))
    assert [str(c.execution_price) for c in hits] == [
        str(30000 + i) for i in range(11)]


# -- AlertService candidate selection equivalence --------------------------
def make_service():
    svc = AlertService.__new__(AlertService)
    svc.active_triggers = {}
    svc._diag_lock = threading.Lock()
    svc._index_generation = 0
    svc._trigger_loaded = {}
    svc._stop_edits = {}
    svc._first_eval_done = set()
    svc._entry_references = {}
    return svc


def trigger(tid, *, side="LONG", status=RecommendationStatusEnum.ACTIVE,
            entry="100", stop="90", targets=(("110", 50), ("120", 50)),
            order="LIMIT", item_type="recommendation", **kw):
    base = {
        "id": tid, "item_type": item_type, "asset": "BTCUSDT", "side": side,
        "entry": D(entry), "stop_loss": D(stop),
        "targets": [{"price": D(p), "close_percent": s} for p, s in targets],
        "status": status, "order_type": order, "market": "Futures",
        "native_order_kind": None, "processed_events": set(),
        "open_size_percent": D("100"),
    }
    base.update(kw)
    return base


def effects(svc, trig, low, high):
    return list(svc._plan_core_effects(
        trig, D(high), D(low), D(high), first_eval=False, venue_crossing=None))


def test_candidates_superset_of_effects_and_results_identical():
    svc = make_service()
    triggers = [
        trigger(1),                                            # active LONG
        trigger(2, side="SHORT", entry="100", stop="110",
                targets=(("90", 50), ("80", 50))),             # active SHORT
        trigger(3, status=RecommendationStatusEnum.PENDING,
                entry="95", reference_price=D("100")),         # pending LIMIT
        trigger(4, status=RecommendationStatusEnum.PENDING,
                entry="105", reference_price=D("100")),        # wrong-side LIMIT
        trigger(5, status=RecommendationStatusEnum.PENDING,
                entry="105", order="STOP_MARKET"),             # stop-market
        trigger(6, entry="100", stop="98", profit_stop_active=True,
                profit_stop_mode="TRAILING"),                  # trailing stop
        trigger(7, entry="100", stop="100", profit_stop_active=True,
                profit_stop_mode="BREAK_EVEN"),                # break-even stop
        trigger(8, native_order_kind="PLAN"),                  # native: always
        trigger(9, item_type="user_trade",
                status=UserTradeStatusEnum.ACTIVATED),         # user trade
        trigger(10, processed_events={"TP1_HIT"}),             # TP1 done
    ]
    svc.active_triggers = {KEY: triggers}
    # Discharge first-evaluation duty as the live loop would have.
    svc._first_eval_done = {(t["item_type"], t["id"]) for t in triggers}
    svc._crossed_sync_all(svc.active_triggers)
    for low, high in [("99", "101"), ("89", "101"), ("99", "111"),
                      ("94", "106"), ("79", "121"), ("96", "104"),
                      ("104", "106"), ("97", "99"), ("100", "100")]:
        candidates = svc._crossed_candidates(KEY, triggers, D(low), D(high))
        candidate_ids = {t["id"] for t in candidates}
        for trig in triggers:
            planned = effects(svc, trig, low, high)
            if planned:
                assert trig["id"] in candidate_ids, (low, high, trig["id"], planned)
        # Order preserved, no duplicates, native always present.
        assert [t["id"] for t in candidates] == sorted(
            candidate_ids, key=[t["id"] for t in triggers].index)
        assert 8 in candidate_ids
    # A quiet tick selects only the always-duty native trigger.
    quiet = svc._crossed_candidates(KEY, triggers, D("101"), D("102"))
    assert [t["id"] for t in quiet] == [8]
    diag = svc._crossed_diagnostics()
    assert diag["known_triggers"] == len(triggers) and diag["levels"] > 0


def test_first_evaluation_and_reference_establishment_always_selected():
    svc = make_service()
    trig = trigger(1, status=RecommendationStatusEnum.PENDING, entry="90")
    svc.active_triggers = {KEY: [trig]}
    svc._crossed_sync_all(svc.active_triggers)
    # First tick far from every level: still evaluated (reference duty).
    assert svc._crossed_candidates(KEY, [trig], D("100"), D("101")) == [trig]
    # Simulate the loop: first evaluation done, reference observed 100.
    svc._first_eval_done.add(("recommendation", 1))
    svc._entry_references[("recommendation", 1)] = D("100")
    svc._crossed_note_evaluated(KEY, [trig])
    assert svc._crossed_candidates(KEY, [trig], D("95"), D("96")) == []
    # Gap below the entry activates under the reference predicate and
    # must be selected even though the range does not contain 90.
    assert svc._crossed_candidates(KEY, [trig], D("85"), D("89")) == [trig]


def test_sync_points_add_remove_stop_patch_rebuild():
    svc = make_service()
    trig = trigger(1)
    svc._first_eval_done = {("recommendation", 1)}
    svc.active_triggers = {KEY: [trig]}
    svc._crossed_sync_all(svc.active_triggers)
    assert svc._crossed_candidates(KEY, [trig], D("95"), D("96")) == []
    # Committed trailing ratchet: stop 90 -> 95, visible immediately.
    svc._inflight_reads = []
    svc._patch_seq = 0
    svc._recent_patches = {}
    assert svc.apply_committed_stop("recommendation", 1, D("95"), mode="TRAILING")
    assert svc._crossed_candidates(KEY, [trig], D("94"), D("96")) == [trig]
    # Removal: no longer selected even on a touching tick.
    svc._crossed_sync_remove("recommendation", 1)
    # Unknown identity (missed sync) fails open: evaluated, never skipped.
    assert svc._crossed_candidates(KEY, [trig], D("80"), D("130")) == [trig]
    svc._crossed_sync_all({KEY: []})
    assert svc._crossed_candidates(KEY, [], D("80"), D("130")) == []
    # Corrupt level: always selected, today's failure semantics kept.
    bad = trigger(2)
    bad["targets"] = [{"price": "not-a-price", "close_percent": 50}]
    svc._first_eval_done.add(("recommendation", 2))
    svc._crossed_sync_all({KEY: [bad]})
    assert svc._crossed_candidates(KEY, [bad], D("95"), D("96")) == [bad]


def test_concurrent_sync_and_selection():
    svc = make_service()
    triggers = [trigger(i, entry="100", stop=str(50 + i % 40),
                        targets=((str(150 + i % 40), 100),))
                for i in range(1, 201)]
    svc._first_eval_done = {("recommendation", t["id"]) for t in triggers}
    svc.active_triggers = {KEY: triggers}
    svc._crossed_sync_all(svc.active_triggers)
    errors = []

    def select():
        try:
            for _ in range(200):
                svc._crossed_candidates(KEY, triggers, D("95"), D("105"))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def resync():
        try:
            for _ in range(50):
                svc._crossed_sync_trigger(KEY, triggers[0])
                svc._crossed_diagnostics()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=select) for _ in range(4)] + \
              [threading.Thread(target=resync) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors
    assert all(not t.is_alive() for t in threads)


def test_secondary_recovery_failures_are_logged_and_fail_open(caplog):
    # HOLD 19713: the fail-open recovery handlers must log their own
    # (secondary) failure instead of swallowing it silently, while the
    # fail-open behaviour itself is unchanged: no raise, and candidate
    # selection still returns every trigger for evaluation.
    trig = trigger(1)

    svc = make_service()
    svc._crossed_sync_trigger_locked = (
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("primary")))
    svc._crossed_identity = (
        lambda t: (_ for _ in ()).throw(ValueError("secondary")))
    with caplog.at_level(logging.WARNING):
        svc._crossed_sync_trigger(KEY, trig)  # must not raise
    assert "alert_service:crossed_sync_trigger_recovery" in caplog.text
    assert "ValueError" in caplog.text
    assert svc._crossed_candidates(KEY, [trig], D("95"), D("96")) == [trig]

    caplog.clear()
    svc = make_service()
    svc._crossed_sync_trigger_locked = (
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("primary")))
    real_state = svc._crossed_state
    calls = {"n": 0}

    def flaky_state():
        calls["n"] += 1
        if calls["n"] == 2:  # the recovery attempt itself fails
            raise KeyError("secondary")
        return real_state()

    svc._crossed_state = flaky_state
    with caplog.at_level(logging.WARNING):
        svc._crossed_sync_all({KEY: [trig]})  # must not raise
    assert "alert_service:crossed_sync_all_recovery" in caplog.text
    assert "KeyError" in caplog.text
    assert svc._crossed_candidates(KEY, [trig], D("95"), D("96")) == [trig]
