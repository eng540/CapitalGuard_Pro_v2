"""Check-logic fixes approved by the oversight review: placeholder-zero pcts are not a sum problem (12c instead),
check 11 accepts a bare pct only next to its own target and colliding with no stored level, and new flag-only
geometry (13a/13b) and price-scale (14) checks. verify itself is untouched; alarms only, no data edits."""
from datetime import datetime, timezone
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.historical_signal import HistoricalImportBatch
from capitalguard.infrastructure.db.models.historical_forwarding import HistoricalForwardReceipt
from capitalguard.application.services.historical_inspect_service import verify_gap, verify_sample


def _session():
    e = create_engine("sqlite://")
    Base.metadata.create_all(e)
    return sessionmaker(bind=e)()


def _receipt(s, rid, raw_text, md, created=None):
    b = s.query(HistoricalImportBatch).first()
    if b is None:
        b = HistoricalImportBatch(batch_ref="b1", source_kind="FORWARD", manifest_hash="h")
        s.add(b)
        s.flush()
    r = HistoricalForwardReceipt(
        batch_id=b.id, receiver_chat_id=1, receiver_message_id=rid,
        source_origin_type="CHANNEL", content_hash=f"h{rid}",
        raw_text=raw_text, metadata_json=md,
        created_at=created or datetime.now(timezone.utc),
    )
    s.add(r)
    s.flush()
    return r.id


def _plan(asset="ETHUSDT", side="LONG", entry=100, entry_high=None, sl=90, pcts=(100,), tps=None):
    prices = tps if tps is not None else [110 + 10 * i for i, _ in enumerate(pcts)]
    return {
        "asset": asset, "side": side, "entry": entry, "entry_high": entry_high, "stop_loss": sl,
        "targets": [{"price": p, "close_percent": pc} for p, pc in zip(prices, pcts)],
    }


def _md(final, targets_contract=None):
    rec = {"outcome": "AI_PARSED", "final_reading": final}
    if targets_contract is not None:
        rec["contract"] = {"fields": {"targets": targets_contract}}
    return {"ai_routing": rec}


def _count(out, code):
    for line in out.splitlines():
        if line.split(" ", 1)[0] == code:
            return int(line.split(":")[1].strip().split(" ", 1)[0])
    raise AssertionError("no line for " + code)


def test_zero_pcts_suppress_sum_and_partial_alarms():
    s = _session()
    _receipt(s, 1, "eth long 100 90 110 120", _md(_plan(pcts=(0, 0))))
    _receipt(s, 2, "eth long 100 90 110 120", _md(_plan(pcts=(0, None))))
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "12a") == 0
    assert _count(out, "12b") == 0
    assert _count(out, "12c") == 0  # no share-like numbers near the targets


def test_12c_unspecified_pcts_with_share_numbers_near_targets():
    s = _session()
    _receipt(s, 1, "eth long 100 90 110 30 120 40", _md(_plan(pcts=(0, 0))))
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "12c") == 1
    assert _count(out, "12a") == 0


def test_12a_real_bad_sum_still_flags():
    s = _session()
    _receipt(s, 1, "eth long 100 90 110 120", _md(_plan(pcts=(40, 40))))
    _receipt(s, 2, "eth long 100 90 110 120", _md(_plan(pcts=(50, None))))
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "12a") == 1
    assert _count(out, "12b") == 1


def test_11_bare_pct_next_to_own_target_accepted():
    s = _session()
    contract = [{"price": {"value": "110"}, "close_percent": {"value": "30", "status": "INFERRED"}}]
    _receipt(s, 1, "eth long 100 90 110 30", _md(_plan(pcts=(30,)), contract))
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "11") == 0


def test_11_invented_pct_still_flags():
    s = _session()
    contract = [{"price": {"value": "110"}, "close_percent": {"value": "30", "status": "INFERRED"}}]
    _receipt(s, 1, "eth long 100 90 110", _md(_plan(pcts=(30,)), contract))
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "11") == 1


def test_11_chance_coincidence_still_flags():
    """The pct number appears in the text but nowhere near its target: a coincidence, not an observation."""
    s = _session()
    contract = [{"price": {"value": "110"}, "close_percent": {"value": "30", "status": "INFERRED"}}]
    _receipt(s, 1, "risk 30 eth long 100 90 110", _md(_plan(pcts=(30,)), contract))
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "11") == 1


def test_11_pct_colliding_with_another_level_still_flags():
    """The bare number sits next to the target but equals the stop price: ambiguous, stays an alarm."""
    s = _session()
    contract = [{"price": {"value": "110"}, "close_percent": {"value": "90", "status": "INFERRED"}}]
    _receipt(s, 1, "eth long 100 90 110", _md(_plan(pcts=(90,)), contract))
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "11") == 1


def test_13a_entry_equals_stop():
    s = _session()
    _receipt(s, 1, "eth long 100 110", _md(_plan(entry=100, sl=100)))
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "13a") == 1
    assert _count(out, "13b") == 0


def test_13b_wrong_side_both_directions_and_clean_sides():
    s = _session()
    _receipt(s, 1, "eth long 100 110 120", _md(_plan(entry=100, sl=110)))                    # LONG stop above entry
    _receipt(s, 2, "eth short 100 90 80", _md(_plan(side="SHORT", entry=100, sl=90, pcts=(100,), tps=[80])))   # SHORT stop below entry
    _receipt(s, 3, "eth long 100 90 110", _md(_plan()))                                       # clean LONG
    _receipt(s, 4, "eth short 100 110 90", _md(_plan(side="SHORT", entry=100, sl=110, pcts=(100,), tps=[90])))  # clean SHORT
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "13b") == 2
    assert _count(out, "13a") == 0


def test_13b_entry_range_both_directions():
    """With an entry range, a LONG stop is judged against min(entry, entry_high), a SHORT stop against the max."""
    s = _session()
    # LONG range [100,110]: stop 105 sits inside/above the zone bottom -> wrong side
    _receipt(s, 1, "eth long 100 110 105 120", _md(_plan(entry=100, entry_high=110, sl=105, pcts=(100,), tps=[120])))
    # LONG range [100,110]: stop 95 below the whole zone -> clean
    _receipt(s, 2, "eth long 100 110 95 120", _md(_plan(entry=100, entry_high=110, sl=95, pcts=(100,), tps=[120])))
    # SHORT range [100,110]: stop 105 inside/below the zone top -> wrong side
    _receipt(s, 3, "eth short 100 110 105 90", _md(_plan(side="SHORT", entry=100, entry_high=110, sl=105, pcts=(100,), tps=[90])))
    # SHORT range [100,110]: stop 115 above the whole zone -> clean
    _receipt(s, 4, "eth short 100 110 115 90", _md(_plan(side="SHORT", entry=100, entry_high=110, sl=115, pcts=(100,), tps=[90])))
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "13b") == 2


def test_13c_target_wrong_side_both_directions():
    s = _session()
    _receipt(s, 1, "eth long 100 90 80", _md(_plan(entry=100, sl=90, pcts=(100,), tps=[80])))                    # LONG target below entry
    _receipt(s, 2, "eth short 100 110 120", _md(_plan(side="SHORT", entry=100, sl=110, pcts=(100,), tps=[120])))  # SHORT target above entry
    _receipt(s, 3, "eth long 100 90 110", _md(_plan()))                                                            # clean LONG
    _receipt(s, 4, "eth short 100 110 90", _md(_plan(side="SHORT", entry=100, sl=110, pcts=(100,), tps=[90])))     # clean SHORT
    # LONG range [100,110] with a target inside the zone: not flagged (alarm stays conservative)
    _receipt(s, 5, "eth long 100 110 95 105", _md(_plan(entry=100, entry_high=110, sl=95, pcts=(100,), tps=[105])))
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "13c") == 2
    assert _count(out, "13b") == 0


def test_14_thousands_separator_read_as_decimal():
    s = _session()
    misread = _plan(entry=6.971, sl=6.5, pcts=(100,), tps=[7.0])
    _receipt(s, 1, "eth long 6,971 7,000 6,500", _md(misread))                                # stored 1000x smaller
    correct = _plan(entry=6971, sl=6500, pcts=(100,), tps=[7000])
    _receipt(s, 2, "eth long 6,971 7,000 6,500", _md(correct))                                # stored matches the grouping
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "14") == 1


def test_new_checks_sampleable_and_no_text_leak():
    s = _session()
    _receipt(s, 1, "eth long ZZLEAK 100 110 120", _md(_plan(entry=100, sl=110)))
    s.commit()
    out = verify_sample(s, "13b", n=5, days=7)
    assert "إيصال 1 |" in out and "السبب: 13b" in out
    assert "ZZLEAK" not in out
    for code in ("12c", "13a", "14"):
        out = verify_sample(s, code, n=5, days=7)
        assert "عينة فحص " + code in out
    out = verify_gap(s, days=7, limit=200)
    for code in ("12c", "13a", "13b", "14"):
        _count(out, code)  # every new check has its own output line


def test_11z_zero_pct_is_informational_and_counted_apart_from_11():
    """A placeholder-zero pct (shares never set) is not an unobserved-pct alarm: 11z, never 11."""
    s = _session()
    contract = [{"price": {"value": "110"}, "close_percent": {"value": "0", "status": "INFERRED"}},
                {"price": {"value": "120"}, "close_percent": {"value": "0", "status": "INFERRED"}}]
    _receipt(s, 1, "eth long 100 90 110 120", _md(_plan(pcts=(0, 0)), contract))
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "11z") == 1
    assert _count(out, "11") == 0


def test_11_and_11z_per_class_on_mixed_receipts():
    """A genuine unstated non-zero pct still flags 11; zeros on the same receipt add only 11z."""
    s = _session()
    zero_only = [{"price": {"value": "110"}, "close_percent": {"value": "0", "status": "INFERRED"}}]
    _receipt(s, 1, "eth long 100 90 110", _md(_plan(pcts=(0,)), zero_only))
    mixed = [{"price": {"value": "110"}, "close_percent": {"value": "0", "status": "INFERRED"}},
             {"price": {"value": "120"}, "close_percent": {"value": "30", "status": "INFERRED"}}]
    _receipt(s, 2, "eth long 100 90 110 120", _md(_plan(pcts=(0, 30)), mixed))
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "11") == 1   # only receipt 2's unstated 30
    assert _count(out, "11z") == 2  # the zeros on both receipts


def test_11z_zero_next_to_bare_zero_token_still_counts_apart():
    """Even when a bare 0 sits near the target, a placeholder zero stays in the informational class, not 11."""
    s = _session()
    contract = [{"price": {"value": "110"}, "close_percent": {"value": "0", "status": "INFERRED"}}]
    _receipt(s, 1, "eth long 100 90 110 0", _md(_plan(pcts=(0,)), contract))
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "11") == 0
    assert _count(out, "11z") == 1


def test_zero_stored_with_real_pct_in_text_is_11z_and_12c_still_catches_it():
    """Trade-off: a stored 0 with a real share number beside its target is informational (11z) and never 11,
    and 12c (unspecified pcts with share numbers near the targets) must still catch exactly this shape."""
    s = _session()
    contract = [{"price": {"value": "110"}, "close_percent": {"value": "0", "status": "INFERRED"}},
                {"price": {"value": "120"}, "close_percent": {"value": "0", "status": "INFERRED"}}]
    _receipt(s, 1, "eth long 100 90 110 30 120 40", _md(_plan(pcts=(0, 0)), contract))
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "11z") == 1
    assert _count(out, "11") == 0
    assert _count(out, "12c") == 1


def test_15_plain_text_number_scaled_1000_from_stored_price():
    """Check 15 (flag-only): stored price is x1000 or /1000 of a plain no-comma text number."""
    s = _session()
    _receipt(s, 1, "eth long 65000 64000 66000", _md(_plan(entry=65, sl=64, pcts=(100,), tps=[66])))            # stored /1000
    _receipt(s, 2, "eth long 65 64 66", _md(_plan(entry=65000, sl=64000, pcts=(100,), tps=[66000])))            # stored x1000
    _receipt(s, 3, "eth long 65000 64000 66000", _md(_plan(entry=65000, sl=64000, pcts=(100,), tps=[66000])))   # correct
    _receipt(s, 4, "eth long 100 90 110 20x 5%", _md(_plan(entry=100, sl=90, pcts=(100,), tps=[110])))          # leverage / pct, nothing scaled
    _receipt(s, 5, "eth long tp1 100 sl 90 tp2 110 1100%", _md(_plan(entry=100, sl=90, pcts=(100,), tps=[110])))  # pct figure skipped
    _receipt(s, 6, "eth long 65k 64k 66k", _md(_plan(entry=65000, sl=64000, pcts=(100,), tps=[66000])))         # k figures skipped, match anyway
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "15") == 2
    assert "15 PRICE_SCALE_PLAIN" in out
    sample = verify_sample(s, "15", n=5, days=7)
    assert "عينة فحص 15" in sample and "إيصال 1 |" in sample


def _flag15(text, **plan):
    """Check 15 count for one receipt: every guard test uses a stored price the skipped token WOULD match."""
    s = _session()
    _receipt(s, 1, text, _md(_plan(**plan)))
    s.commit()
    return _count(verify_gap(s, days=7, limit=200), "15")


def test_15_each_guard_is_proven_by_a_token_that_would_match():
    base = dict(entry=20000, sl=19000, pcts=(100,), tps=[21000])
    assert _flag15("eth long 20000 19000 21000 20 foo", **base) == 1               # control: bare 20 matches 20000/1000
    assert _flag15("eth long 20000 19000 21000 20x", **base) == 0                  # leverage guard
    assert _flag15("eth long 20000 19000 21000 20 x", **base) == 0                 # leverage with a space
    assert _flag15("eth long 20000 19000 21000 20%", **base) == 0                  # percent guard
    assert _flag15("eth long 20000 19000 21000 20k", **base) == 0                  # k guard
    assert _flag15("eth long 20000 19000 21000 20 k", **base) == 0                 # k with a space
    assert _flag15("eth long 20000 19000 21000 20m", **base) == 0                  # m guard
    assert _flag15("eth long 20000 19000 21000 tp 20", **base) == 0                # label guard (tp 20)
    assert _flag15("eth long 20000 19000 21000 entry 20", **base) == 0             # label guard (entry 20)
    # comma guard: "65,000" with stored 65 is check 14, not check 15
    s = _session()
    _receipt(s, 1, "eth long 65,000 64,000 66,000", _md(_plan(entry=65, sl=64, pcts=(100,), tps=[66])))
    s.commit()
    out = verify_gap(s, days=7, limit=200)
    assert _count(out, "14") == 1 and _count(out, "15") == 0
    # self-price guard: 65000 and 65 are both stored, so neither text number is a scale error
    assert _flag15("eth long 65000 65 66000", entry=65000, sl=65, pcts=(100,), tps=[66000]) == 0
    assert _flag15("eth long 65000 64000", entry=65, sl=64, pcts=(100,), tps=[66]) == 1   # control for the same shape
