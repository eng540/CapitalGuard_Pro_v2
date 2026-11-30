"""Single-truth reader: verifier, re-ask loop, provider failure. Recorded (synthetic) model replies, no network."""
import asyncio
from decimal import Decimal

import pytest

from capitalguard.application.services import single_truth_extraction as S

TEXT = ("#ABC Spot Setup  Entry 1 - 0.5000 (30%) Limit Entry  Entry 2 - 0.4800 (30%)  Entry 3 - 0.4500 (40%)  "
        "Targets  - 0.5500 - 0.6000 - 0.6500  Stoploss - 0.4000")


def good(**over):
    r = {"message_kind": "SIGNAL", "asset": {"value": "ABCUSDT", "evidence": "#ABC"},
         "side": {"value": "LONG", "source": "INFERRED_FROM_PRICES", "evidence": ""},
         "entries": [{"price": "0.5000", "pct": 30, "evidence": "Entry 1 - 0.5000 (30%)"},
                     {"price": "0.4800", "pct": 30, "evidence": "Entry 2 - 0.4800 (30%)"},
                     {"price": "0.4500", "pct": 40, "evidence": "Entry 3 - 0.4500 (40%)"}],
         "stop_loss": {"value": "0.4000", "evidence": "Stoploss - 0.4000"},
         "targets": [{"price": "0.5500", "evidence": "0.5500"}, {"price": "0.6000", "evidence": "0.6000"}, {"price": "0.6500", "evidence": "0.6500"}],
         "market": {"value": "SPOT", "evidence": "Spot Setup"}}
    r.update(over)
    return r


def run(replies, text=TEXT, **kw):
    seen = []
    it = iter(replies)

    async def call(t, feedback):
        seen.append(feedback)
        r = next(it)
        if isinstance(r, Exception):
            raise r
        return r
    return asyncio.run(S.read_single_truth(text, call, **kw)), seen


def codes(out):
    return [f.code for f in out.failures]


def test_a_clean_reading_is_accepted_without_a_second_ask():
    out, seen = run([good()])
    assert out.status == S.READ and out.attempts == 1 and seen == [None]
    assert [e["price"] for e in out.reading.entries] == [Decimal("0.5000"), Decimal("0.4800"), Decimal("0.4500")]


def test_entry_equal_to_the_ordinal_fails_and_is_reasked_then_accepted():
    bad = good(entries=[{"price": "1", "pct": 30, "evidence": "Entry 1 - 0.5000 (30%)"}] + good()["entries"][1:])
    out, seen = run([bad, good()])
    assert out.status == S.READ and out.attempts == 2
    assert "VALUE_NOT_IN_EVIDENCE" in seen[1] and "ordinal" in seen[1]


def test_short_with_the_stop_below_the_entries_is_a_geometry_failure_and_never_accepted_silently():
    bad = good(side={"value": "SHORT", "source": "STATED", "evidence": "Spot Setup"})
    out, _ = run([bad, bad, bad])
    assert out.status == S.NEEDS_REVIEW and out.attempts == 3
    assert "GEOMETRY" in codes(out) and "SIDE_NOT_STATED" in codes(out)


def test_a_direction_the_text_never_states_cannot_be_marked_stated():
    out, _ = run([good(side={"value": "LONG", "source": "STATED", "evidence": "Spot Setup"})] * 3)
    assert out.status == S.NEEDS_REVIEW and "SIDE_NOT_STATED" in codes(out)


def test_an_invented_number_without_evidence_in_the_text_is_rejected():
    bad = good(targets=[{"price": "0.9000", "evidence": "0.9000"}])
    out, _ = run([bad] * 3)
    assert out.status == S.NEEDS_REVIEW and "NO_EVIDENCE" in codes(out)


def test_evidence_that_exists_but_does_not_contain_the_value_is_rejected():
    bad = good(stop_loss={"value": "0.3000", "evidence": "Stoploss - 0.4000"})
    out, _ = run([bad] * 3)
    assert "VALUE_NOT_IN_EVIDENCE" in codes(out)


def test_market_must_be_stated_in_the_message():
    out, _ = run([good(market={"value": "FUTURES", "evidence": "Limit Entry"})] * 3)
    assert "MARKET_NOT_STATED" in codes(out)


def test_missing_direction_is_asked_for_and_stays_null_if_the_model_keeps_it_null():
    nodir = good(side={"value": None, "source": "NONE", "evidence": ""})
    out, seen = run([nodir] * 3)
    assert out.status == S.NEEDS_REVIEW and codes(out) == ["SIDE_MISSING"] and "INFERRED" not in seen[1] and "only if the message itself states it" in seen[1]
    assert out.reading.side is None                      # never filled by code


def test_percentages_that_do_not_add_to_100_are_a_failure():
    bad = good()
    bad["entries"][0]["pct"] = 50
    out, _ = run([bad] * 3)
    assert "PCT_SUM" in codes(out)


def test_provider_failure_is_pending_not_a_reading():
    out, _ = run([S.AiProviderError("deadline")], provider_retries=0)
    assert out.status == S.PENDING and out.reading is None and out.error == "deadline"
    out, _ = run([good(entries=[]), S.AiProviderError("quota")], provider_retries=0)
    assert out.status == S.PENDING and out.attempts == 2        # fails after a re-ask: still pending, reading kept for review only


def test_provider_failure_is_retried_then_recovers_or_stays_pending():
    out, _ = run([S.AiProviderError("429"), good()], provider_backoff=(0,))
    assert out.status == S.READ                                 # one transient 429 must not lose the item
    out, _ = run([S.AiProviderError("429")] * 3, provider_backoff=(0,))
    assert out.status == S.PENDING and out.error == "429"       # persistent failure: PENDING with the cause recorded


def test_unreadable_reply_is_reasked_with_the_schema_reason():
    out, seen = run([{"message_kind": "MAYBE"}, good()])
    assert out.status == S.READ and "message_kind" in seen[1]


def test_not_a_signal_is_reported_as_such():
    out, _ = run([{"message_kind": "NOT_SIGNAL"}], text="gm everyone, market looks calm")
    assert out.status == S.NOT_SIGNAL and out.failures == []


def test_reask_count_is_bounded():
    out, seen = run([good(entries=[])] * 5, max_reasks=1)
    assert out.attempts == 2 and len(seen) == 2


def test_no_local_parser_value_can_enter_the_result():
    import inspect
    src = inspect.getsource(S)
    assert "historical_parser_service" not in src and "ParsingService" not in src


ZONE = "#SOL Spot Buy Setup  Entry Zone: 76.2 - 66.2  Targets : 81 - 87 - 94.5  Invalidation: 63.67"


def zone(**o):
    r = {"message_kind": "SIGNAL", "asset": {"value": "SOLUSDT", "evidence": "#SOL"}, "entry_kind": "ZONE",
         "side": {"value": "LONG", "source": "STATED", "evidence": "Buy"},
         "entries": [{"price": "66.2", "price_to": "76.2", "evidence": "Entry Zone: 76.2 - 66.2"}],
         "stop_loss": {"value": "63.67", "evidence": "Invalidation: 63.67"},
         "targets": [{"price": "81", "evidence": "81"}, {"price": "87", "evidence": "87"}], "market": {"value": "SPOT", "evidence": "Spot"}}
    r.update(o)
    return r


def test_a_stated_zone_is_kept_as_a_zone_not_collapsed_to_one_bound():
    out, _ = run([zone()], text=ZONE)
    assert out.status == S.READ and out.reading.entry_kind == "ZONE"
    assert (out.reading.entries[0]["price"], out.reading.entries[0]["price_to"]) == (Decimal("66.2"), Decimal("76.2"))


def test_zone_end_not_in_the_text_is_rejected():
    bad = zone(entries=[{"price": "66.2", "price_to": "70.0", "evidence": "Entry Zone: 76.2 - 66.2"}])
    out, _ = run([bad] * 3, text=ZONE)
    assert "VALUE_NOT_IN_EVIDENCE" in codes(out)


def test_geometry_uses_the_whole_zone():
    bad = zone(stop_loss={"value": "70", "evidence": "Invalidation: 63.67 70"})
    out, _ = run([bad] * 3, text=ZONE + " 70")
    assert "GEOMETRY" in codes(out)


def ent(price, evidence, pct=None, price_to=None):
    return {"price": price, "price_to": price_to, "pct": pct, "evidence": evidence}


def test_percent_number_cannot_be_a_price():
    bad = good(entries=[ent("30", "Entry 1 - 0.5000 (30%)", 30)] + good()["entries"][1:])
    out, _ = run([bad] * 3)
    assert "VALUE_NOT_IN_EVIDENCE" in codes(out)


@pytest.mark.parametrize("label", ["TP1) 0.5500", "TP 1 ➜ 0.5500", "TP1: 0.5500", "Target 1 – 0.5500"])
def test_ordinal_labels_with_any_separator_are_not_prices(label):
    out, _ = run([good(targets=[{"price": "1", "evidence": label}] )] * 3, text=TEXT + " " + label)
    assert "VALUE_NOT_IN_EVIDENCE" in codes(out)


def test_evidence_holding_two_numbers_is_not_bound_to_the_role():
    bad = good(stop_loss={"value": "0.4000", "evidence": TEXT})
    out, _ = run([bad] * 3)
    assert {"EVIDENCE_TOO_LONG"} & set(codes(out))
    bad = good(stop_loss={"value": "0.4000", "evidence": "0.6500  Stoploss - 0.4000"})
    out, _ = run([bad] * 3)
    assert "VALUE_NOT_IN_EVIDENCE" not in codes(out) and "EVIDENCE_NOT_BOUND" in codes(out)


@pytest.mark.parametrize("tok,expect", [("0,5000", Decimal("0.5")), ("1,234", Decimal(1234)), ("64,500.5", Decimal("64500.5")), ("5,5", Decimal("5.5")), ("٠٫٥٠٠٠", Decimal("0.5"))])
def test_decimal_and_thousands_separators(tok, expect):
    c = S._candidates("price " + tok)
    assert c == [expect]


def test_comma_decimal_is_not_five_thousand():
    txt = "#ABC Long Entry 0,5000 Targets 0,6 Stop 0,4"
    r = good(entries=[ent("5000", "Entry 0,5000")], stop_loss={"value": "0.4", "evidence": "Stop 0,4"}, targets=[{"price": "0.6", "evidence": "Targets 0,6"}],
             side={"value": "LONG", "source": "STATED", "evidence": "Long"}, market={"value": None, "evidence": ""})
    out, _ = run([r] * 3, text=txt)
    assert "VALUE_NOT_IN_EVIDENCE" in codes(out)


def test_arabic_digits_in_text_match_western_values():
    txt = "#ABC شراء دخول ٠٫٥٠٠٠ هدف ٠٫٦ وقف ٠٫٤"
    r = {"message_kind": "SIGNAL", "asset": {"value": "ABC", "evidence": "#ABC"}, "side": {"value": "LONG", "source": "STATED", "evidence": "شراء"},
         "entries": [ent("0.5", "دخول ٠٫٥٠٠٠")], "stop_loss": {"value": "0.4", "evidence": "وقف ٠٫٤"}, "targets": [{"price": "0.6", "evidence": "هدف ٠٫٦"}]}
    out, _ = run([r], text=txt)
    assert out.status == S.READ, codes(out)


@pytest.mark.parametrize("bad", [{"message_kind": "SIGNAL", "side": "LONG"}, {"message_kind": "SIGNAL", "entries": 5}, {"message_kind": "SIGNAL", "entries": [5]},
                                 {"message_kind": "SIGNAL", "stop_loss": {"value": "NaN"}}, {"message_kind": "SIGNAL", "stop_loss": {"value": "Infinity"}},
                                 {"message_kind": "SIGNAL", "entries": [{"price": "abc"}]}, {"message_kind": "SIGNAL", "leverage": {"value": True}},
                                 {"message_kind": "SIGNAL", "entries": [{"price": "1", "pct": "NaN"}]}, [], "x", None])
def test_malformed_replies_never_crash_and_are_reasked(bad):
    out, seen = run([bad, good()])
    assert out.status == S.READ and seen[1] and "could not be read" in seen[1]


def test_side_word_must_map_to_the_side_and_be_in_the_text():
    out, _ = run([good(side={"value": "SHORT", "source": "STATED", "evidence": "Long"})] * 3, text=TEXT + " Long")
    assert "SIDE_EVIDENCE_MISMATCH" in codes(out)
    out, _ = run([good(side={"value": "LONG", "source": "STATED", "evidence": "Long Short"})] * 3, text=TEXT + " Long Short")
    assert "SIDE_AMBIGUOUS" in codes(out)
    out, _ = run([good(side={"value": "LONG", "source": "STATED", "evidence": "Long"})] * 3)          # word not in text
    assert "SIDE_NOT_STATED" in codes(out)
    out, _ = run([good(side={"value": "LONG", "source": "STATED", "evidence": "belonging"})] * 3, text=TEXT + " belonging")
    assert "SIDE_NOT_STATED" in codes(out)                                                             # no substring matches


def test_market_evidence_must_be_in_the_text_with_word_boundary():
    out, _ = run([good(market={"value": "SPOT", "evidence": "Spot Setup"})] * 3, text=TEXT.replace("Spot", "Hotspot"))
    assert "MARKET_NOT_STATED" in codes(out)


def test_asset_is_required_and_its_base_must_be_in_the_evidence():
    out, _ = run([good(asset={"value": None, "evidence": ""})] * 3)
    assert "MISSING" in codes(out)
    out, _ = run([good(asset={"value": "XYZUSDT", "evidence": "#ABC"})] * 3)
    assert "NO_EVIDENCE" in codes(out)


def test_inferred_side_is_not_activatable():
    out, _ = run([good()])
    assert out.status == S.READ and out.reading.side == "LONG" and out.reading.activatable_side is False


def test_leverage_without_evidence_is_dropped_not_kept():
    out, _ = run([good(leverage={"value": 5, "evidence": ""})])
    assert out.status == S.READ and out.reading.leverage is None
    out, _ = run([good(leverage={"value": 5, "evidence": "Lev - 5x"})], text=TEXT + " Lev - 5x")
    assert out.reading.leverage == 5


def test_a_not_signal_verdict_on_a_message_with_plan_words_goes_to_review():
    out, _ = run([{"message_kind": "NOT_SIGNAL"}] * 3)
    assert out.status == S.NEEDS_REVIEW and "NOT_SIGNAL_SUSPECT" in codes(out)


def test_targets_order_and_duplicate_entries():
    rev = good(targets=list(reversed(good()["targets"])))
    out, _ = run([rev] * 3)
    assert "TARGET_ORDER" in codes(out)
    dup = good(entries=[good()["entries"][0], good()["entries"][0], good()["entries"][2]])
    out, _ = run([dup] * 3)
    assert "DUPLICATE_ENTRY" in codes(out)


def test_direction_word_must_be_a_whole_word_in_the_message_itself():
    out, _ = run([good(side={"value": "LONG", "source": "STATED", "evidence": "long"})] * 3, text=TEXT + " belonging")
    assert "SIDE_NOT_STATED" in codes(out)


def test_partial_target_percentages_reask_then_review_never_fill_remainder():
    reply = good()
    reply['targets'][0]['pct'] = 50
    out, feedback = run([reply] * 3)
    assert out.status == S.NEEDS_REVIEW and 'PARTIAL_TARGET_PCTS' in codes(out)
    assert out.reading.targets[0]['pct'] == Decimal('50')
    assert out.reading.targets[1]['pct'] is None and out.reading.targets[2]['pct'] is None
    assert feedback[1] and 'PARTIAL_TARGET_PCTS' in feedback[1]


def test_invented_target_percentages_are_reasked_not_accepted_even_when_sum_is_100():
    reply = good()
    for level in reply['targets']:
        level['pct'] = 100 / 3
    reply['targets'][0]['pct'] = 50
    reply['targets'][1]['pct'] = 25
    reply['targets'][2]['pct'] = 25
    out, feedback = run([reply] * 3)
    assert out.status == S.NEEDS_REVIEW and 'PCT_NOT_IN_EVIDENCE' in codes(out)
    assert 'PCT_NOT_IN_EVIDENCE' in feedback[1]


def test_stated_percentages_remain_accepted_and_tied_to_their_level_evidence():
    out, _ = run([good()])
    assert out.status == S.READ and 'PCT_NOT_IN_EVIDENCE' not in codes(out)
    bad = good()
    bad['entries'][0]['pct'], bad['entries'][2]['pct'] = 40, 30
    out, _ = run([bad] * 3)
    assert out.status == S.NEEDS_REVIEW and 'PCT_NOT_IN_EVIDENCE' in codes(out)


def test_permanent_provider_errors_are_not_retried():
    for err in (S.AiProviderError("reader_disabled", transient=False), S.AiProviderError("400", transient=False)):
        calls = []

        async def call(t, fb):
            calls.append(fb)
            raise err
        out = asyncio.run(S.read_single_truth(TEXT, call))      # default backoff: a retry would be visible
        assert out.status == S.PENDING and len(calls) == 1 and out.error == str(err)


def test_total_deadline_caps_the_whole_read():
    now = [0.0]

    async def slow(t, fb):
        now[0] += 40.0                                          # every provider call burns 40s
        raise S.AiProviderError("ReadTimeout")
    out = asyncio.run(S.read_single_truth(TEXT, slow, provider_backoff=(0, 0), deadline=75.0, clock=lambda: now[0]))
    assert out.status == S.PENDING and out.error == "deadline"
    now[0] = 0.0

    async def slow_reasks(t, fb):
        now[0] += 40.0
        return good(entries=[])                                 # fails checks, would re-ask forever
    out = asyncio.run(S.read_single_truth(TEXT, slow_reasks, deadline=75.0, clock=lambda: now[0]))
    assert out.status == S.PENDING and out.error == "deadline"  # deadline wins over the re-ask loop too


def test_a_stuck_provider_call_is_cut_at_the_remaining_deadline():
    async def stuck(t, fb):
        await asyncio.sleep(30)
        return good()
    out = asyncio.run(S.read_single_truth(TEXT, stuck, provider_retries=0, deadline=0.05))
    assert out.status == S.PENDING and out.error == "timeout"


def test_leverage_above_exchange_max_is_flagged_review_only_never_clamped():
    r = good()
    r["leverage"] = {"value": 200, "evidence": "200x"}
    out, _ = run([r], text=TEXT + " 200x")
    assert out.status == S.READ                                    # non-blocking: the reading still lands
    assert out.reading.leverage == 200                             # never clamped
    assert any(f.code == "LEVERAGE_UNUSUAL" and not f.blocking for f in out.failures)
    r2 = good()
    r2["leverage"] = {"value": 102, "evidence": "102x"}
    out2, _ = run([r2], text=TEXT + " 102x")
    assert not any(f.code == "LEVERAGE_UNUSUAL" for f in out2.failures)   # 102x is within the BTCUSDT 150x tier


def test_move_percents_as_target_pcts_fail_the_sum_and_go_to_review():
    r = good()
    r["targets"] = [{"price": "0.5500", "pct": 4.0, "evidence": "0.5500 (4.0%)"},
                    {"price": "0.6000", "pct": 4.1, "evidence": "0.6000 (4.1%)"}]
    out, _ = run([r] * 3, text=TEXT + " 0.5500 (4.0%) 0.6000 (4.1%)")
    assert out.status == S.NEEDS_REVIEW and "PCT_SUM" in codes(out)
    r1 = good()
    r1["targets"] = [{"price": "0.5500", "pct": 4.0, "evidence": "0.5500 (4.0%)"}]
    out1, _ = run([r1] * 3, text=TEXT + " 0.5500 (4.0%)")
    assert out1.status == S.NEEDS_REVIEW and "PCT_SUM" in codes(out1)


def test_pct_ambiguous_requires_the_package_sign_or_each_never_a_choice():
    text = TEXT + " TP1: 0.5500 (4.0%) 📦40% TP2: 0.6000 (4.5%) 📦30% TP3: 0.6500 (5.0%) 📦30%"

    def tp(p, move, share, anchor=True):
        tag = f"📦{share}%" if anchor else f"{share}%"
        return {"price": p, "pct": share, "evidence": f"{p} ({move}%) {tag}"}

    ok = good()
    ok["targets"] = [tp("0.5500", 4.0, 40), tp("0.6000", 4.5, 30), tp("0.6500", 5.0, 30)]
    out, _ = run([ok], text=text)
    assert out.status == S.READ                                    # the 📦 figures are the shares
    wrong = good()
    wrong["targets"] = [tp("0.5500", 4.0, 40), tp("0.6000", 4.5, 30), tp("0.6500", 5.0, 30)]
    wrong["targets"][0]["pct"] = 4.0                              # picked the move percent instead of 📦40%
    out2, _ = run([wrong] * 3, text=text)
    assert out2.status == S.NEEDS_REVIEW and "PCT_AMBIGUOUS" in codes(out2)
    unmarked = good()
    unmarked["targets"] = [tp("0.5500", 4.0, 40, anchor=False), tp("0.6000", 4.5, 30, anchor=False), tp("0.6500", 5.0, 30, anchor=False)]
    text3 = TEXT + " TP1: 0.5500 (4.0%) 40% TP2: 0.6000 (4.5%) 30% TP3: 0.6500 (5.0%) 30%"
    out3, _ = run([unmarked] * 3, text=text3)
    assert "PCT_AMBIGUOUS" in codes(out3)                          # two figures, no anchor: never choose


def test_gain_multiples_are_never_target_prices_7598_regression():
    r = good()
    r["targets"] = [{"price": "2", "price_to": "10", "evidence": "Targets - 2x - 10x"}]
    out, _ = run([r] * 3, text=TEXT + " Targets - 2x - 10x")
    assert out.status == S.NEEDS_REVIEW and "X_NOT_PRICE" in codes(out)


def test_unpriced_entry_leg_is_flagged_for_review():
    r = good()
    r["unpriced_entries"] = True
    out, _ = run([r] * 3)
    assert out.status == S.NEEDS_REVIEW and "UNPRICED_ENTRY" in codes(out)


def test_k_suffix_prices_bind_to_their_full_value():
    r = {"message_kind": "SIGNAL", "asset": {"value": "BTC", "evidence": "#BTC"},
         "side": {"value": "LONG", "source": "STATED", "evidence": "Long"},
         "entries": [{"price": "64500", "pct": None, "evidence": "Entry - $64.5k"}],
         "stop_loss": {"value": "62000", "evidence": "Stop - $62k"},
         "targets": [{"price": "67000", "evidence": "Targets - $67k"}],
         "market": {"value": None, "evidence": ""}}
    out, _ = run([r], text="#BTC Long Entry - $64.5k Stop - $62k Targets - $67k")
    assert out.status == S.READ and out.reading.stop_loss == Decimal("62000")


def test_x_not_price_checks_the_message_text_not_only_the_evidence():
    # evidence "2"/"10" are bare substrings of "2x"/"10x"; the message never states 2 or 10 as a price
    r = good()
    r["targets"] = [{"price": "2", "evidence": "2"}, {"price": "10", "evidence": "10"}]
    out, _ = run([r] * 3, text=TEXT + " Targets - 2x - 10x")
    assert out.status == S.NEEDS_REVIEW and "X_NOT_PRICE" in codes(out)


def test_gain_multiple_spellings_upper_times_and_prefix_are_never_prices():
    for spelled in ("Targets - 2X - 10X", "Targets - 2× - 10×", "Targets - x2 - x10"):
        r = good()
        r["targets"] = [{"price": "2", "price_to": "10", "evidence": spelled}]
        out, _ = run([r] * 3, text=TEXT + " " + spelled)
        assert out.status == S.NEEDS_REVIEW and "X_NOT_PRICE" in codes(out), spelled


def test_a_price_equal_to_a_multiple_elsewhere_is_accepted_when_itself_priced():
    text = "#ABC Long Entry - 4.8 Stop - 4 Targets - 5 Lev - 5x"
    r = {"message_kind": "SIGNAL", "asset": {"value": "ABC", "evidence": "#ABC"},
         "side": {"value": "LONG", "source": "STATED", "evidence": "Long"},
         "entries": [{"price": "4.8", "pct": None, "evidence": "Entry - 4.8"}],
         "stop_loss": {"value": "4", "evidence": "Stop - 4"},
         "targets": [{"price": "5", "evidence": "Targets - 5"}],
         "market": {"value": None, "evidence": ""}, "leverage": {"value": 5, "evidence": "Lev - 5x"}}
    out, _ = run([r], text=text)
    assert out.status == S.READ and "X_NOT_PRICE" not in codes(out)


def _celr(entries):
    return {"message_kind": "SIGNAL", "asset": {"value": "CELR", "evidence": "#CELR"},
            "side": {"value": "LONG", "source": "STATED", "evidence": "Long"},
            "entries": entries,
            "stop_loss": {"value": "0.0016", "evidence": "Invalidation - 0.0016"},
            "targets": [{"price": "0.0025", "evidence": "Targets - 0.0025"}],
            "market": {"value": None, "evidence": ""}}


def test_unpriced_entry_backstop_flags_numberless_and_marked_entry_lines():
    entries = [{"price": "0.0019", "pct": None, "evidence": "Dip 0.0019"}]
    for line in ("Entry - right here", "Entry: CMP", "Enter at market", "Entry - first leg"):
        text = f"#CELR Long\n{line}\nDip 0.0019\nInvalidation - 0.0016\nTargets - 0.0025"
        out, _ = run([_celr(entries)] * 3, text=text)
        assert out.status == S.NEEDS_REVIEW and "UNPRICED_ENTRY" in codes(out), line


def test_unpriced_entry_backstop_priced_plus_unpriced_legs():
    text = "#ABC Long\nEntry 1 - 0.5000\nEntry 2 - right here\nStop - 0.4000\nTargets - 0.5500"
    r = {"message_kind": "SIGNAL", "asset": {"value": "ABC", "evidence": "#ABC"},
         "side": {"value": "LONG", "source": "STATED", "evidence": "Long"},
         "entries": [{"price": "0.5000", "pct": None, "evidence": "Entry 1 - 0.5000"}],
         "stop_loss": {"value": "0.4000", "evidence": "Stop - 0.4000"},
         "targets": [{"price": "0.5500", "evidence": "Targets - 0.5500"}],
         "market": {"value": None, "evidence": ""}}
    out, _ = run([r] * 3, text=text)
    assert out.status == S.NEEDS_REVIEW and "UNPRICED_ENTRY" in codes(out)


def test_unpriced_entry_backstop_leaves_a_priced_entry_line_alone():
    text = "#CELR Long\nEntry - 0.0019\nInvalidation - 0.0016\nTargets - 0.0025"
    r = _celr([{"price": "0.0019", "pct": None, "evidence": "Entry - 0.0019"}])
    out, _ = run([r], text=text)
    assert out.status == S.READ and "UNPRICED_ENTRY" not in codes(out)


def test_single_target_share_below_100_is_a_pct_sum_review():
    r = good()
    r["targets"] = [{"price": "0.5500", "pct": 30, "evidence": "TP: 0.5500 (30%)"}]
    out, _ = run([r] * 3, text=TEXT + " TP: 0.5500 (30%)")
    assert out.status == S.NEEDS_REVIEW and "PCT_SUM" in codes(out)


def test_partially_stated_target_shares_are_a_review_never_a_silent_read():
    r = good()
    r["targets"] = [{"price": "0.5500", "pct": 30, "evidence": "TP1: 0.5500 📦30%"},
                    {"price": "0.6000", "evidence": "TP2: 0.6000"}]
    out, _ = run([r] * 3, text=TEXT + " TP1: 0.5500 📦30% TP2: 0.6000")
    assert out.status == S.NEEDS_REVIEW and "PARTIAL_TARGET_PCTS" in codes(out)


def test_entry_header_with_priced_next_line_is_not_flagged():
    text = "#CELR Long\nEntry:\n0.0019\nInvalidation - 0.0016\nTargets - 0.0025"
    r = _celr([{"price": "0.0019", "pct": None, "evidence": "0.0019"}])
    out, _ = run([r], text=text)
    assert out.status == S.READ and "UNPRICED_ENTRY" not in codes(out)


def test_enter_and_arabic_dukhol_lines_join_the_backstop():
    entries = [{"price": "0.0019", "pct": None, "evidence": "Dip 0.0019"}]
    for line in ("Enter right here", "دخول - CMP", "دخول من هنا"):
        text = f"#CELR Long\n{line}\nDip 0.0019\nInvalidation - 0.0016\nTargets - 0.0025"
        out, _ = run([_celr(entries)] * 3, text=text)
        assert out.status == S.NEEDS_REVIEW and "UNPRICED_ENTRY" in codes(out), line
    ok = "#CELR Long\nدخول:\n0.0019\nInvalidation - 0.0016\nTargets - 0.0025"
    r = _celr([{"price": "0.0019", "pct": None, "evidence": "0.0019"}])
    out_ok, _ = run([r], text=ok)
    assert out_ok.status == S.READ and "UNPRICED_ENTRY" not in codes(out_ok)


def test_glossary_definition_lines_are_not_unpriced_entries():
    # "– دخول السيولة = حركة قوية" (glossary line from cohort post 6199) is a definition, not an entry leg
    text = "#CELR Long\n– دخول السيولة = حركة قوية\nEntry - 0.0019\nInvalidation - 0.0016\nTargets - 0.0025"
    r = _celr([{"price": "0.0019", "pct": None, "evidence": "Entry - 0.0019"}])
    out, _ = run([r], text=text)
    assert out.status == S.READ and "UNPRICED_ENTRY" not in codes(out)


def test_number_cut_off_by_an_ellipsis_is_never_a_price_4193_regression():
    text = "#ABC Short Entry - 0.5000 Stop - 0.6000 Targets TP1: 0.4\u2026"
    r = {"message_kind": "RESULT", "asset": {"value": "ABC", "evidence": "#ABC"},
         "side": {"value": "SHORT", "source": "STATED", "evidence": "Short"},
         "entries": [{"price": "0.5000", "evidence": "Entry - 0.5000"}],
         "stop_loss": {"value": "0.6000", "evidence": "Stop - 0.6000"},
         "targets": [{"price": "0.4", "evidence": "TP1: 0.4"}],
         "market": {"value": None, "evidence": ""}}
    out, _ = run([r] * 3, text=text)
    assert out.status == S.NEEDS_REVIEW and "TRUNCATED_VALUE" in codes(out)


def test_message_ending_in_ellipsis_is_review_whatever_the_reader_says():
    for tail in ("TP1: 77,000\u2026", "TP1: 77,000...", "TP1: 77 \u2026", "TP1: 77.\u2026"):
        text = "#ABC Short Entry - 0.5000 Stop - 0.6000 Targets " + tail
        r = {"message_kind": "RESULT", "asset": {"value": "ABC", "evidence": "#ABC"},
             "side": {"value": "SHORT", "source": "STATED", "evidence": "Short"},
             "entries": [{"price": "0.5000", "evidence": "Entry - 0.5000"}],
             "stop_loss": {"value": "0.6000", "evidence": "Stop - 0.6000"},
             "targets": [{"price": "0.4", "evidence": "0.4"}],
             "market": {"value": None, "evidence": ""}}
        out, _ = run([r] * 3, text=text)
        assert out.status == S.NEEDS_REVIEW and "TRUNCATED_MESSAGE" in codes(out), tail
