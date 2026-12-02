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
    assert ("UNREAD", "reading") in adapter.blockers(rec)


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
