"""Acceptance cases from the owner's own forwarded posts, with SIMULATED AI replies.

These prove the system around the AI (completeness check, re-ask, entry range, review flag); they do not prove what the
real model answers. Texts are verbatim from the collected channel posts."""
import asyncio

from capitalguard.application.services import historical_ai_routing as r
from capitalguard.application.services import historical_ai_first_adapter as adapter
from capitalguard.application.services.historical_reading_completeness import unread_numbers

DUSK = "العملة: DUSKUSDT 1الدخول: 0.12422الدخول: 0.115🟢هدف1:  0.135🟢هدف2:  0.144🟢هدف3:  0.155🟢هدف4:  0.17🟢هدف5:  0.19🟢هدف6:  0.21🔴وقف الخسارة: 0.11 :  %-11.43وقف الخسارة مشروط باغلاق شمعة : 1d"
OXT = "العملة: OXTUSDT 1الدخول: 0.05012الدخول: 0.048🟢هدف1:  0.0535🟢هدف2:  0.059🟢هدف3:  0.065🟢هدف4:  0.0695🟢هدف5:  0.0777🟢هدف6:  0.085🟢هدف7:  0.0935🟢هدف8:  0.1🔴وقف الخسارة: 0.045 :  %-10.18وقف الخسارة مشروط باغلاق شمعة : 1d"
ATOM = "#Atomusdt▫️الدخول : 7.588🔻وقف الخسارة: 7.250 (4H)🟢الاهداف بالاخضر"
SIREN = "$SIREN Buying Setup:\nEntry: CMP till 0.025\nTP: 0.031\nSL: 0.023"
SFX = "SFX/USDT BUY\nEntry zone: 0.03302\nTP1 0.03857\nSL 0.02903\nLeverage: 10x"


def _reply(asset, side, entry, stop, targets, high=None):
    d = {"asset": asset, "side": side, "entry": entry, "stop_loss": stop, "targets": [{"price": t} for t in targets]}
    if high is not None:
        d["entry_high"] = high
    return {"status": "success", "data": d}


class Seq:
    def __init__(self, *items):
        self.items, self.calls = list(items), 0

    async def __call__(self, text):
        self.calls += 1
        return self.items.pop(0) if len(self.items) > 1 else self.items[0]


def run(text, *replies):
    call = Seq(*replies)
    decision, unread = asyncio.run(r.route_text_ai_first_verified(r.NO_LOCAL, text, call))
    return decision, unread, call


DUSK_T = [0.135, 0.144, 0.155, 0.17, 0.19, 0.21]
OXT_T = [0.0535, 0.059, 0.065, 0.0695, 0.0777, 0.085, 0.0935, 0.1]


def test_dusk_dropped_second_entry_is_reasked_and_the_range_is_kept():
    bad = _reply("DUSKUSDT", "LONG", 0.12422, 0.11, DUSK_T)
    good = _reply("DUSKUSDT", "LONG", 0.12422, 0.11, DUSK_T, high=0.115)
    d, unread, call = run(DUSK, bad, good)
    assert call.calls == 2 and unread == []
    assert str(d.data["entry_high"]) == "0.115"


def test_oxt_same_rule():
    bad = _reply("OXTUSDT", "LONG", 0.05012, 0.045, OXT_T)
    good = _reply("OXTUSDT", "LONG", 0.05012, 0.045, OXT_T, high=0.048)
    d, unread, call = run(OXT, bad, good)
    assert call.calls == 2 and unread == [] and str(d.data["entry_high"]) == "0.048"


def test_a_persistently_incomplete_reading_is_flagged_for_review_and_not_consumed():
    bad = _reply("DUSKUSDT", "LONG", 0.12422, 0.11, DUSK_T)
    d, unread, call = run(DUSK, bad)
    assert call.calls == r.READ_ATTEMPTS and unread == ["0.115"]
    rec = {"mode": "AI_FIRST", "unread_numbers": unread}
    # owner 63130801 via main (16:21): an unused number no longer blocks or flags; it is named as information
    assert ("UNREAD", "reading") not in adapter.blockers(rec)
    assert any("0.115" in x for x in adapter.unused_number_lines(rec))


def test_atom_missing_stop_is_reasked():
    bad = _reply("ATOMUSDT", "LONG", 7.588, None, [])
    # no stop and no targets in the first reading: the post's stop 7.250 is not carried
    assert unread_numbers(ATOM, {"entry": 7.588, "stop_loss": None, "targets": []}) == ["7.250"]
    good = _reply("ATOMUSDT", "LONG", 7.588, 7.250, [8.0])
    d, unread, call = run(ATOM, bad, good)
    assert call.calls == 2 and unread == [] and float(d.data["stop_loss"]) == 7.25


def test_complete_reading_is_asked_once():
    d, unread, call = run(SIREN, _reply("SIRENUSDT", "LONG", 0.025, 0.023, [0.031]))
    assert call.calls == 1 and unread == []
    d, unread, call = run(SFX, _reply("SFXUSDT", "LONG", 0.03302, 0.02903, [0.03857]))
    assert call.calls == 1 and unread == []  # leverage 10x is not a price


def test_provider_failure_is_not_treated_as_a_reading_and_not_looped():
    d, unread, call = run(DUSK, {"status": "error", "error_code": "provider_unavailable"})
    assert d.outcome != r.AI_PARSED and call.calls == 1


def test_whole_number_prices_and_false_flag_sources():
    rec = {"entry": 2500, "stop_loss": 2400, "targets": [2600, 2700]}
    assert unread_numbers("ETH 2500 SL 2400 TP 2600 2700 2800", rec) == ["2800"]
    ok = "ETH 2500 SL 2400 TP 2600 2700 R:R 1:3 risk 1.5 on 2024-04-22 at 14:30 x10 TP1"
    assert unread_numbers(ok, rec) == []


def test_shared_deadline_stops_new_attempts_when_time_is_gone(monkeypatch):
    class Slow(Seq):
        async def __call__(self, text):
            self.calls += 1
            await asyncio.sleep(0.05)
            return self.items[0]

    bad = _reply("DUSKUSDT", "LONG", 0.12422, 0.11, DUSK_T)
    call = Slow(bad)
    asyncio.run(r.route_text_ai_first_verified(r.NO_LOCAL, DUSK, call, deadline_seconds=5.0))
    assert call.calls == 1  # remaining time under the minimum: no second attempt


def test_entry_range_is_the_same_in_the_stored_reading_and_the_replay():
    from capitalguard.application.services.entry_zone_overlay import entry_high_from_metadata
    from capitalguard.application.services.historical_ai_routing_record import build_routing_record

    d, unread, call = run(DUSK, _reply("DUSKUSDT", "LONG", 0.12422, 0.11, DUSK_T, high=0.115))
    record = build_routing_record(d, raw_text=DUSK, local_data={}, model_info=None)
    assert str(record["final_reading"]["entry_high"]) == "0.115"
    assert entry_high_from_metadata({"ai_routing": record}, "0.12422", "0.11") == "0.115"
    assert entry_high_from_metadata({"ai_routing": record}, "0.12422", "0.12") is None  # different signal: never borrowed


def test_the_receipt_retry_path_goes_through_the_verified_reader():
    from capitalguard.application.services import historical_ai_shadow as sh

    bad = _reply("DUSKUSDT", "LONG", 0.12422, 0.11, DUSK_T)
    good = _reply("DUSKUSDT", "LONG", 0.12422, 0.11, DUSK_T, high=0.115)
    call = Seq(bad, good)
    record = asyncio.run(sh.run_shadow(r.NO_LOCAL, DUSK, call, retry_delays=(0,)))
    assert call.calls == 2 and not record.get("unread_numbers")
    call2 = Seq(bad)
    record2 = asyncio.run(sh.run_shadow(r.NO_LOCAL, DUSK, call2, retry_delays=(0,)))
    assert record2["unread_numbers"] == ["0.115"]


def test_ftt_truncated_target_is_never_silently_read_as_a_whole_number():
    text = "FTT/USDT\nالدخول: 1.48\nالأهداف: 1.61 1.74 1.87 2. 2.16\nوقف: 1.36"
    rec = {"entry": 1.48, "stop_loss": 1.36, "targets": [1.61, 1.74, 1.87, 2, 2.16]}
    assert unread_numbers(text, rec) == ["2."]
    ok = "الهدف الأول: 1.61\nوقف 1.36. ملاحظة 3. شكراً"
    assert unread_numbers(ok, {"entry": 1.48, "stop_loss": 1.36, "targets": [1.61]}) == []


def test_dot_ordinals_are_not_flagged_as_truncated_prices():
    text = "FTT/USDT\nالدخول: 1.48\nالأهداف:\n1. 1.61\n2. 1.74\nوقف: 1.36"
    rec = {"entry": 1.48, "stop_loss": 1.36, "targets": [1.61, 1.74]}
    assert unread_numbers(text, rec) == []


def test_dot_ordinals_with_a_truncated_last_price_flag_only_the_price():
    text = "FTT/USDT\nالدخول: 1.48\nالأهداف:\n1. 1.61\n2. 1.74\n3. 2.\nوقف: 1.36"
    rec = {"entry": 1.48, "stop_loss": 1.36, "targets": [1.61, 1.74, 2]}
    assert unread_numbers(text, rec) == ["2."]


def _record_for(text, *replies):
    from capitalguard.application.services import historical_ai_shadow as sh
    rec = asyncio.run(sh.run_shadow(r.NO_LOCAL, text, Seq(*replies), retry_delays=(0,)))
    rec["mode"] = "AI_FIRST"
    return rec


def test_unmatched_but_complete_reading_is_simulated_provisionally_not_blocked(monkeypatch):
    from capitalguard.application.services import historical_single_truth as st
    from capitalguard.application.services.historical_single_truth import projection_from_record
    monkeypatch.setattr(st, "assumed_market", lambda default=None: "FUTURES")  # production policy: FUTURES default
    bad = _reply("DUSKUSDT", "LONG", 0.12422, 0.11, DUSK_T)
    bad["data"]["stop_close"] = "1d"  # this test isolates an unused number, not a missing candle-close stop
    rec = _record_for(DUSK, bad)
    assert rec["unread_numbers"] == ["0.115"]
    out = adapter.adapt(rec, DUSK)
    assert out is not None and out["provisional"] is False and out["needs_review"] is False
    assert "0.115" in (out["entry_note"] or "")          # named, not silent
    assert projection_from_record(out, {}, None)["status"] == "SUCCESS"  # the replay gate lets it through


def test_a_reading_missing_a_field_or_with_bad_geometry_still_blocks():
    rec = _record_for(DUSK, _reply("DUSKUSDT", "LONG", 0.12422, 0.13, DUSK_T))  # stop above a long entry
    assert adapter.adapt(rec, DUSK) is None


def test_provisional_never_covers_an_asset_or_side_the_text_does_not_carry():
    assert adapter._provisional_ok("NOT_IN_TEXT", "entry") and adapter._provisional_ok("UNREAD", "reading")
    assert not adapter._provisional_ok("NOT_IN_TEXT", "asset")
    assert not adapter._provisional_ok("SIDE_CONTRADICTS_TEXT", "side")
    assert not adapter._provisional_ok("GATE_REMOVED", "asset")
    assert not adapter._provisional_ok("MISSING", "stop_loss")


def test_card_names_the_unread_price_and_the_result_cannot_appear_without_the_label(monkeypatch):
    from capitalguard.application.services import historical_single_truth as st
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    monkeypatch.setattr(st, "assumed_market", lambda default=None: "FUTURES")
    rec = _record_for(DUSK, _reply("DUSKUSDT", "LONG", 0.12422, 0.11, DUSK_T))
    rec["unread_numbers"] = ["0.115", "2."]            # a cut-off price still flags for review
    reasons = tuple(adapter.review_reason_lines(rec, DUSK))
    assert any("2." in x for x in reasons)
    cand = {"asset": "DUSKUSDT", "side": "LONG", "entry": "0.12422", "stop_loss": "0.11", "market": "FUTURES",
            "targets": [{"price": str(t)} for t in DUSK_T]}
    replay = {"status": "COMPLETED", "replay_status": "COMPLETED", "outcome": {"status": "TP1_HIT"}}
    card = build_single_result_card(cand, temporal_route="HISTORICAL_CANDIDATE", internal_status="PARSED",
                                    replay_result=replay, needs_review=True, review_reasons=reasons)
    t = card.text
    assert "تحتاج مراجعة" in t and "نتيجة المحاكاة أدناه مؤقتة" in t
    assert t.index("نتيجة المحاكاة أدناه مؤقتة") < t.index("نتيجة ما عمله النظام")
    open("/tmp/provisional_card.txt", "w").write(t)


def test_truncated_price_is_named_on_the_card():
    rec = {"mode": "AI_FIRST", "unread_numbers": ["2."]}
    assert any("2." in x for x in adapter.review_reason_lines(rec))


def test_unread_price_reason_is_first():
    rec = {"mode": "AI_FIRST", "unread_numbers": ["2."], "unresolved_reasons": ["x"]}
    lines = adapter.review_reason_lines(rec)
    assert "2." in lines[0]


def test_provisional_record_is_never_rank_eligible():
    import inspect
    from capitalguard.application.services import historical_signal_materialization_service as m
    src = inspect.getsource(m)
    assert 'trust_tier="UNVERIFIED"' in src and "eligible_for_ranking=False" in src


def test_provisional_record_with_an_attached_image_keeps_needs_review_in_the_projection(db_session, monkeypatch):
    from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
    from capitalguard.config import settings
    from tests.test_historical_forwarding_auto_progression import _auto_batch
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", True)
    reading = _reply("DUSKUSDT", "LONG", 0.12422, 0.11, DUSK_T)
    reading["data"]["stop_close"] = "1d"  # the provisional flag is for the unrelated unread number
    rec = _record_for(DUSK, reading)
    rec["unread_numbers"] = ["2."]
    out = adapter.adapt(rec, DUSK)
    assert out is not None and out["provisional"] is True
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text=DUSK)
    receipt.metadata_json = {**(receipt.metadata_json or {}), "ai_routing": out}
    db_session.flush()
    image = {"status": "success", "parser_path_used": "test", "data": {"asset": "DUSKUSDT", "side": "LONG"}}
    projection = HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id, image_result=image)
    assert projection["reading_source"] == "single_truth" and projection["status"] == "SUCCESS"
    assert projection["reading_needs_review"] is True and projection["reading_provisional"] is True
