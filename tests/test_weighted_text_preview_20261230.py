"""Weighted text preview observations 2026-12-30 (preview only, no creation).

1. A stated average line between two weighted legs is derived from the
   carried legs, not an unread number demanding confirmation.
3. Target shares written ``@50.0`` bind as share evidence exactly like
   ``50%``; a gain percent beside them never wins over the @ share.
4. The evidence-source label never stands in for a named unread blocker:
   free text and the structured template name the same specific reason.
"""
from decimal import Decimal

import pytest

from capitalguard.application.services.correction_blockers import _written_target_shares
from capitalguard.application.services.historical_ai_routing import _mark_stated_splits
from capitalguard.application.services.historical_reading_completeness import unread_numbers
from capitalguard.application.services.historical_structured_review import _target_share_evidence
from capitalguard.interfaces.telegram import text_signal_handler as tsh

TEXT = (
    "BTCUSDT LONG Futures\n"
    "Entry: 48500 @50, 48400 @50\n"
    "Average: 48450\n"
    "Stop: 47800\n"
    "TP1: 49400 @50.0\n"
    "TP2: 49900 @50.0"
)
READING = {
    "asset": "BTCUSDT", "side": "LONG", "entry": 48500, "stop_loss": 47800,
    "targets": [{"price": 49400, "close_percent": 50.0},
                {"price": 49900, "close_percent": 50.0}],
    "entry_levels": [{"price": 48500, "weight_pct": 50},
                     {"price": 48400, "weight_pct": 50}],
}


def test_stated_average_of_carried_legs_is_not_unread():
    assert unread_numbers(TEXT, READING) == []


def test_average_line_with_wrong_value_still_flags():
    wrong = TEXT.replace("Average: 48450", "Average: 48460")
    assert unread_numbers(wrong, READING) == ["48460"]


def test_unlabelled_midpoint_level_still_flags():
    # Only a labelled average is derived; a bare midpoint could be a leg.
    bare = TEXT.replace("Average: 48450", "48450")
    assert unread_numbers(bare, READING) == ["48450"]


def test_at_shares_bind_as_target_share_evidence():
    info = _target_share_evidence(TEXT, READING)
    assert info["bound"] == [Decimal("50.0"), Decimal("50.0")]
    assert info["conflicting"] is False
    assert info["share_explicit"] is True


def test_at_shares_are_observed_printed_shares():
    marked = _mark_stated_splits(dict(READING), TEXT)
    assert [t["pct_observed"] for t in marked["targets"]] == [True, True]


def test_at_share_wins_over_gain_percent_beside_it():
    text = "TP1: 49400 (2.06%) @50.0\nTP2: 49900 (3.09%) @50.0"
    assert _written_target_shares({"raw_text": text},
                                   [Decimal(49400), Decimal(49900)]) == [Decimal("50.0")] * 2


def _preview(**kw):
    preview = {
        "pid": "p", "asset": "BTCUSDT", "side": "LONG", "market": "Futures",
        "entry": 48500, "stop_loss": 47800, "order_type": "LIMIT",
        "targets": [{"price": 49400, "close_percent": 50},
                    {"price": 49900, "close_percent": 50}],
        "entry_terms": [{"price": 48500, "weight": 50},
                        {"price": 48400, "weight": 50}],
        "entry_kind": "LADDER", "raw_text": TEXT,
    }
    preview.update(kw)
    return preview


def test_weighted_preview_has_no_blockers():
    assert tsh.preview_blockers(_preview()) == []


def test_unread_number_names_itself_without_evidence_label():
    blockers = tsh.preview_blockers(_preview(unread_numbers=["48450"]))
    assert any("لم تحملها القراءة" in b for b in blockers)
    assert not any("مصدر الأدلة غير متاح" in b for b in blockers)


# --- HOLD 19168: @ share equal to the price move; partial-weight average;
# explicit MARKET (= form) with multiple levels ---

EQ_TEXT = "BTCUSDT LONG Futures\nEntry: 100\nStop: 90\nTP1: 150 @50.0\nTP2: 200 @50.0"
EQ_READING = {
    "asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 90,
    "targets": [{"price": 150, "close_percent": 50.0},
                {"price": 200, "close_percent": 50.0}],
}


def test_at_share_equal_to_price_move_still_binds():
    # TP1 move 100->150 is exactly 50%; @50.0 is an explicit share marker,
    # never erased as a gain percent.
    info = _target_share_evidence(EQ_TEXT, EQ_READING)
    assert info["bound"] == [Decimal("50.0"), Decimal("50.0")]
    marked = _mark_stated_splits(dict(EQ_READING), EQ_TEXT)
    assert [t["pct_observed"] for t in marked["targets"]] == [True, True]


def test_at_percent_share_equal_to_price_move_still_binds():
    # HOLD 19179: "@50%" is the same explicit share marker as "@50.0"
    # (the target-row parser accepts both); at equality with the move
    # (100->150 = 50%) it must not be erased as a gain percent.
    text = EQ_TEXT.replace("@50.0", "@50%")
    info = _target_share_evidence(text, EQ_READING)
    assert info["bound"] == [Decimal("50"), Decimal("50")]
    marked = _mark_stated_splits(dict(EQ_READING), text)
    assert [t["pct_observed"] for t in marked["targets"]] == [True, True]


def test_single_at_percent_share_is_not_double_counted():
    # One printed "@50%" is one printed share: it never satisfies a
    # two-target 50/50 split on its own.
    text = "BTCUSDT LONG Futures\nEntry: 100\nStop: 90\nTP1: 150 @50%\nTP2: 200"
    marked = _mark_stated_splits(dict(EQ_READING), text)
    assert [t["pct_observed"] for t in marked["targets"]] == [False, False]


def test_unmarked_percent_equal_to_move_stays_gain_not_share():
    text = EQ_TEXT.replace("@50.0", "(50%)")
    info = _target_share_evidence(text, EQ_READING)
    assert info["bound"][0] is None
    marked = _mark_stated_splits(dict(EQ_READING), text)
    assert [t["pct_observed"] for t in marked["targets"]] == [False, False]


def test_partial_weights_average_is_not_derived_simple_mean():
    reading = dict(READING)
    reading["entry_levels"] = [{"price": 48500, "weight_pct": 60},
                               {"price": 48400, "weight_pct": None}]
    assert unread_numbers(TEXT, reading) == ["48450"]


def test_order_type_equals_form_is_recognised():
    from capitalguard.application.services.signal_text_facts import (
        draft_order_type_mentioned, explicit_market_and_order_type)
    assert draft_order_type_mentioned("order_type=MARKET") is True
    assert explicit_market_and_order_type("order_type=MARKET")[1] == "MARKET"


def test_explicit_market_with_multiple_levels_blocked_named():
    blockers = tsh.preview_blockers(_preview(
        order_type="LIMIT",
        raw_text="BTCUSDT LONG Futures\norder_type=MARKET\n"
                 "Entry: 48500 @50, 48400 @50\nStop: 47800\n"
                 "TP1: 49400 @50.0\nTP2: 49900 @50.0"))
    assert any("MARKET" in b and "مستوى" in b for b in blockers)


def test_reading_market_with_multiple_levels_blocked_named():
    blockers = tsh.preview_blockers(_preview(order_type="MARKET"))
    assert any("MARKET" in b and "مستوى" in b for b in blockers)

PIPE_TEXT = (
    "BTCUSDT LONG Futures order_type=MARKET | Entry: 48500 @50, 48400 @50 | "
    "Average: 48450 | Stop: 47800 | TP1: 49400 @50% | TP2: 49900 @50%"
)


def test_pipe_headline_explicit_market_is_logic_gate_not_silent_limit():
    from capitalguard.application.services.signal_text_facts import (
        explicit_market_and_order_type)
    assert explicit_market_and_order_type(PIPE_TEXT) == ("Futures", "MARKET")
    blockers = tsh.preview_blockers(_preview(raw_text=PIPE_TEXT))
    # Held for the owner's MARKET-first + LIMIT-additions decision, named
    # in both paths; never silently shown as plain LIMIT, never a final
    # rejection of that design.
    assert any("MARKET" in b and "مستوى" in b for b in blockers)
    assert not any("مصدر الأدلة غير متاح" in b for b in blockers)


def test_pipe_segment_explicit_market_same_as_multiline():
    from capitalguard.application.services.signal_text_facts import (
        explicit_market_and_order_type)
    segment = PIPE_TEXT.replace("Futures order_type=MARKET |", "Futures | order_type=MARKET |")
    assert explicit_market_and_order_type(segment) == ("Futures", "MARKET")


def test_weighted_average_shown_on_preview_card():
    card = tsh.render_preview_card(_preview(raw_text=PIPE_TEXT))
    assert "متوسط الدخول الموزون" in card and "48450" in card


def test_edit_confirmation_of_unchanged_entry_and_targets_clears_stale_warnings():
    preview = _preview(
        raw_text=PIPE_TEXT, unread_numbers=["48450"],
        targets=[{"price": 49400, "close_percent": None, "pct_observed": True},
                 {"price": 49900, "close_percent": None, "pct_observed": True}])
    edited = tsh.apply_preview_value_fields(preview, {
        "entry": "48500@50 48400@50", "targets": "49400@50% 49900@50%"})
    blockers = tsh.preview_blockers(edited)
    assert not any("لم تحملها القراءة" in b for b in blockers)
    assert not any("حصص الأهداف مكتوبة" in b for b in blockers)
    assert not any("مصدر الأدلة غير متاح" in b for b in blockers)


def _observed_preview(side, order_type, level, **kw):
    long = side == "LONG"
    preview = _preview(
        side=side, order_type=order_type, entry=level,
        entry_terms=[{"price": level, "weight": 100}],
        stop_loss=47000 if long else 51000,
        targets=[{"price": 51000 if long else 47000, "close_percent": 100}],
        entry_market_source={"price": 48600, "source": "Binance",
                             "asset": "BTCUSDT", "market": "Futures",
                             "candle_at": "2026-12-20T10:00:00+00:00"})
    preview.update(kw)
    return preview


@pytest.mark.parametrize("side,level", [("LONG", 49500), ("SHORT", 47800)])
def test_stop_market_breakout_level_is_not_warned_or_blocked(side, level):
    # A breakout entry sits ahead of the observed price by design:
    # LONG above it, SHORT below it. The LIMIT comparison must not
    # be applied to STOP_MARKET (creation logic: entry_side_valid).
    preview = _observed_preview(side, "STOP_MARKET", level)
    assert tsh.preview_warnings(preview) == []
    assert not any("المرصود" in b for b in tsh.preview_blockers(preview))


@pytest.mark.parametrize("side,level", [("LONG", 47800), ("SHORT", 49500)])
def test_stop_market_wrong_side_warns_nonblocking(side, level):
    preview = _observed_preview(side, "STOP_MARKET", level)
    warnings = tsh.preview_warnings(preview)
    assert any("STOP_MARKET" in w and "48600" in w for w in warnings)
    assert not any("المرصود" in b for b in tsh.preview_blockers(preview))


@pytest.mark.parametrize("side,level", [("LONG", 49500), ("SHORT", 47800)])
def test_limit_wrong_side_warns_nonblocking_with_price_time(side, level):
    # entry_market_source is a candle price at its own time, possibly
    # stale for an old post: it warns with its time shown, never
    # blocks; creation re-checks against the live price.
    preview = _observed_preview(side, "LIMIT", level)
    warnings = tsh.preview_warnings(preview)
    assert any("48600" in w and "2026-12-20 13:00" in w for w in warnings)
    assert not any("المرصود" in b for b in tsh.preview_blockers(preview))
    assert any(w in tsh.render_preview_card(preview) for w in warnings)


def test_entry_edit_clears_only_resolved_unread_numbers():
    # Confirming the entry legs resolves their derived average only;
    # an unresolved stop/target number stays named and blocking.
    preview = _preview(unread_numbers=["48450", "47000", "51000"])
    edited = tsh.apply_preview_value_fields(
        preview, {"entry": "48500@50 48400@50"})
    assert edited["unread_numbers"] == ["47000", "51000"]
    blockers = tsh.preview_blockers(edited)
    assert any("47000" in b and "51000" in b for b in blockers)


def test_stop_and_targets_edit_clear_only_their_unread_numbers():
    preview = _preview(unread_numbers=["47000", "51000", "48450"])
    edited = tsh.apply_preview_value_fields(preview, {
        "stop": "47000", "targets": "49400@50% 51000@50%"})
    assert edited["unread_numbers"] == ["48450"]


# --- reviewer live re-check on cc524792: one-line MARKET silent LIMIT ---

def test_one_line_labelled_market_reaches_reader_as_multiline():
    # The multiline form was held by the blocker live; the one-line pipe
    # form was not canonicalised (labelled selector in the headline and
    # the Average field are outside the typed-draft grammar), so the AI
    # read a different layout and the gate depended on that reading.
    # Formatting only: every segment survives verbatim, one per line.
    from capitalguard.application.services.signal_text_facts import (
        typed_draft_reader_text)
    out = typed_draft_reader_text(PIPE_TEXT)
    assert out.splitlines() == [
        "BTCUSDT LONG Futures order_type=MARKET",
        "Entry: 48500 @50, 48400 @50",
        "Average: 48450",
        "Stop: 47800",
        "TP1: 49400 @50%",
        "TP2: 49900 @50%",
    ]
    segment = PIPE_TEXT.replace("Futures order_type=MARKET |",
                                "Futures | order_type=MARKET |")
    assert "order_type=MARKET" in typed_draft_reader_text(segment).splitlines()


def test_explicit_market_vs_limit_reading_blocked_even_if_legs_collapsed():
    # Determinant gate must not depend on the AI carrying both legs:
    # stated MARKET read as LIMIT is a named conflict on its own, never
    # a silent LIMIT card. The gate names it; it never rewrites the
    # reading's order_type.
    preview = _preview(raw_text=PIPE_TEXT,
                       entry_terms=[{"price": 48500, "weight": 100}])
    blockers = tsh.preview_blockers(preview)
    assert any("MARKET" in b and "LIMIT" in b for b in blockers)
    assert preview["order_type"] == "LIMIT"


def test_no_approve_button_while_order_conflict_stands():
    # Narrowed after CI run 52865008875: hiding approve under every
    # blocker broke five older creation contracts; only the stated-order
    # conflict hides it, ordinary missing fields keep the button.
    preview = _preview(raw_text=PIPE_TEXT)
    assert tsh.preview_blockers(preview)
    buttons = [b.text for row in tsh.preview_keyboard(preview).inline_keyboard
               for b in row]
    assert not any("اعتماد واختيار القنوات" in t for t in buttons)
    clean = _preview()
    buttons = [b.text for row in tsh.preview_keyboard(clean).inline_keyboard
               for b in row]
    assert any("اعتماد واختيار القنوات" in t for t in buttons)


def test_replacement_card_strips_old_card_buttons():
    # After a text edit whose card edit fails, the replacement card is
    # sent but the old card kept its approve/edit buttons live; pressing
    # them answered with no instructions. The old card must be stripped.
    import asyncio
    from types import SimpleNamespace

    preview = _preview(card_message_id=111)
    changed = _preview()
    calls = []

    class Bot:
        async def edit_message_text(self, **kw):
            raise RuntimeError("card cannot be edited")

        async def edit_message_reply_markup(self, **kw):
            calls.append(kw)

    async def replacement(body, reply_markup=None):
        return SimpleNamespace(message_id=222)

    user_data = {tsh.PREVIEW_KEY: preview}
    ok = asyncio.run(tsh.save_preview_values(
        user_data, Bot(), 999, preview, changed, replacement=replacement))
    assert ok is True
    assert preview["card_message_id"] == 222
    assert calls == [{"chat_id": 999, "message_id": 111, "reply_markup": None}]


def test_analyst_chosen_order_type_settles_stated_conflict():
    preview = _preview(raw_text=PIPE_TEXT,
                       entry_terms=[{"price": 48500, "weight": 100}])
    # The written levels make this the named structure blocker now,
    # not the generic stated-vs-reading conflict.
    assert any("يحتاج حسم بنية الدخول" in b for b in tsh.preview_blockers(preview))
    edited = tsh.apply_preview_value_fields(preview, {"order_type": "LIMIT"})
    assert not any("يخالف" in b or "يحتاج حسم بنية الدخول" in b
                   for b in tsh.preview_blockers(edited))


def test_chosen_limit_settles_market_multi_level_blocker():
    # HOLD 19279 on 48878624: the MARKET multi-level blocker re-read the
    # raw text, so it survived the analyst explicitly choosing LIMIT;
    # the only exits were editing the text or deleting a level. The
    # explicit choice settles the conflict in both cases — with both
    # levels kept and the approve action back. Choosing MARKET itself
    # keeps the incompatibility named (mixed design still undecided).
    preview = _preview(raw_text=PIPE_TEXT)
    assert len(preview["entry_terms"]) == 2
    assert any("MARKET مع أكثر من مستوى" in b
               for b in tsh.preview_blockers(preview))
    edited = tsh.apply_preview_value_fields(preview, {"order_type": "LIMIT"})
    assert edited["order_type"] == "LIMIT"
    assert edited["order_type_chosen"] is True
    assert edited["entry_terms"] == preview["entry_terms"]
    assert tsh.preview_blockers(edited) == []
    buttons = [b.text for row in tsh.preview_keyboard(edited).inline_keyboard
               for b in row]
    assert any("اعتماد واختيار القنوات" in t for t in buttons)
    still_market = tsh.apply_preview_value_fields(
        preview, {"order_type": "MARKET"})
    assert any("MARKET مع أكثر من مستوى" in b
               for b in tsh.preview_blockers(still_market))


# --- reviewer HOLD on e08ed932: stated MARKET + two written levels must
# impose the named blocker whatever the AI returns, even when the
# reading collapses the levels to one term and drops order_type ---

def _approve_shown(preview):
    buttons = [b.text for row in tsh.preview_keyboard(preview).inline_keyboard
               for b in row]
    return any("اعتماد واختيار القنوات" in t for t in buttons)


@pytest.mark.parametrize("reading_order", ["LIMIT", None, "MARKET"])
def test_stated_market_two_written_levels_blocks_whatever_ai_returns(reading_order):
    # LIMIT = silent conversion, None = order_type dropped, MARKET =
    # agreement: in every case the written MARKET + two written levels
    # is held by the named structure blocker and approve stays hidden,
    # although the reading collapsed the levels to a single term.
    preview = _preview(raw_text=PIPE_TEXT, order_type=reading_order,
                       entry_terms=[{"price": 48500, "weight": 100}])
    blockers = tsh.preview_blockers(preview)
    assert any("MARKET مع أكثر من مستوى" in b for b in blockers)
    assert not _approve_shown(preview)
    assert preview["order_type"] == reading_order  # gate never rewrites


@pytest.mark.parametrize("reading_order", ["LIMIT", None, "MARKET"])
def test_stated_market_two_written_levels_multiline_same_gate(reading_order):
    text = ("BTCUSDT LONG Futures\norder_type=MARKET\n"
            "Entry: 48500 @50, 48400 @50\nStop: 47800\n"
            "TP1: 49400 @50.0\nTP2: 49900 @50.0")
    preview = _preview(raw_text=text, order_type=reading_order,
                       entry_terms=[{"price": 48500, "weight": 100}])
    assert any("MARKET مع أكثر من مستوى" in b
               for b in tsh.preview_blockers(preview))
    assert not _approve_shown(preview)


def test_stated_limit_two_levels_agreement_and_absence_not_market_blocked():
    # No inference from the level count: stated LIMIT carried as LIMIT
    # is clean, and stated LIMIT with order_type dropped only asks the
    # analyst to choose — the MARKET structure blocker never fires.
    text = PIPE_TEXT.replace("order_type=MARKET", "order_type=LIMIT")
    agree = _preview(raw_text=text, order_type="LIMIT",
                     entry_terms=[{"price": 48500, "weight": 100}])
    assert not any("MARKET مع أكثر من مستوى" in b
                   for b in tsh.preview_blockers(agree))
    absent = _preview(raw_text=text, order_type=None,
                      entry_terms=[{"price": 48500, "weight": 100}])
    blockers = tsh.preview_blockers(absent)
    assert any("اختر نوع الطلب" in b for b in blockers)
    assert not any("MARKET مع أكثر من مستوى" in b for b in blockers)


def test_no_stated_order_two_levels_absence_not_market_blocked():
    text = PIPE_TEXT.replace(" order_type=MARKET", "")
    preview = _preview(raw_text=text, order_type=None,
                       entry_terms=[{"price": 48500, "weight": 100}])
    blockers = tsh.preview_blockers(preview)
    assert any("اختر نوع الطلب" in b for b in blockers)
    assert not any("MARKET مع أكثر من مستوى" in b for b in blockers)


def test_stated_market_single_or_zone_entry_not_multi_blocked():
    # Scope pin: one written level, or one zone range, is not two
    # levels — the structure blocker must not fire on either.
    single = PIPE_TEXT.replace("Entry: 48500 @50, 48400 @50", "Entry: 48500")
    zone = PIPE_TEXT.replace("Entry: 48500 @50, 48400 @50",
                             "Entry: 48500-48000")
    for text in (single, zone):
        preview = _preview(raw_text=text, order_type=None,
                           entry_terms=[{"price": 48500, "weight": 100}])
        assert not any("MARKET مع أكثر من مستوى" in b
                       for b in tsh.preview_blockers(preview))


def test_chosen_limit_settles_collapsed_stated_market_levels():
    preview = _preview(raw_text=PIPE_TEXT, order_type=None,
                       entry_terms=[{"price": 48500, "weight": 100}])
    assert any("MARKET مع أكثر من مستوى" in b
               for b in tsh.preview_blockers(preview))
    edited = tsh.apply_preview_value_fields(preview, {"order_type": "LIMIT"})
    assert not any("MARKET مع أكثر من مستوى" in b
                   for b in tsh.preview_blockers(edited))
    # Choosing LIMIT settles the structure; the collapsed reading still
    # needs the analyst to confirm both written levels before approve
    # returns — the gate never restores them from the text itself.
    settled = tsh.apply_preview_value_fields(
        edited, {"entry": "48500@50 48400@50"})
    assert tsh.preview_blockers(settled) == []
    assert _approve_shown(settled)
    still_market = tsh.apply_preview_value_fields(
        preview, {"order_type": "MARKET"})
    assert any("MARKET مع أكثر من مستوى" in b
               for b in tsh.preview_blockers(still_market))
    assert not _approve_shown(still_market)


def test_stated_market_indexed_entry_lines_block_when_collapsed():
    text = ("BTCUSDT LONG Futures\norder_type=MARKET\n"
            "Entry1: 48500 @50\nEntry2: 48400 @50\nStop: 47800\n"
            "TP1: 49400 @50.0\nTP2: 49900 @50.0")
    preview = _preview(raw_text=text, order_type=None,
                       entry_terms=[{"price": 48500, "weight": 100}])
    assert any("MARKET مع أكثر من مستوى" in b
               for b in tsh.preview_blockers(preview))
    assert not _approve_shown(preview)


# --- live recurrence 2026-12-31 on 934be3db: the literal one-line form
# "BTCUSDT Futures LONG order_type=MARKET | Entry: ... | Entry: ..."
# slipped both gates (headline order symbol/market/side, and repeated
# unnumbered Entry fields one level per segment) and showed silent
# LIMIT with an approve button ---

LITERAL_PIPE_TEXT = (
    "BTCUSDT Futures LONG order_type=MARKET | Entry: 49500 @60% | "
    "Entry: 49200 @40% | Average: 49380 | Stop: 48800 | "
    "TP1: 50500 @50% | TP2: 51500 @50%"
)


@pytest.mark.parametrize("reading_order", ["LIMIT", None, "MARKET"])
def test_literal_market_first_headline_repeated_entry_blocked(reading_order):
    from capitalguard.application.services.signal_text_facts import (
        explicit_market_and_order_type, stated_multiple_entry_levels)
    assert explicit_market_and_order_type(LITERAL_PIPE_TEXT) == (
        "Futures", "MARKET")
    assert stated_multiple_entry_levels(LITERAL_PIPE_TEXT) is True
    preview = _preview(raw_text=LITERAL_PIPE_TEXT, order_type=reading_order,
                       entry_terms=[{"price": 49500, "weight": 100}])
    assert any("MARKET مع أكثر من مستوى" in b
               for b in tsh.preview_blockers(preview))
    assert not _approve_shown(preview)
    assert preview["order_type"] == reading_order  # gate never rewrites


def test_literal_stop_market_headline_captured_and_conflict_named():
    from capitalguard.application.services.signal_text_facts import (
        explicit_market_and_order_type)
    text = LITERAL_PIPE_TEXT.replace("order_type=MARKET",
                                     "order_type=STOP_MARKET")
    assert explicit_market_and_order_type(text) == ("Futures", "STOP_MARKET")
    preview = _preview(raw_text=text, order_type="LIMIT",
                       entry_terms=[{"price": 49500, "weight": 100}])
    blockers = tsh.preview_blockers(preview)
    assert any("STOP_MARKET" in b and "يخالف" in b for b in blockers)
    assert not _approve_shown(preview)


def test_repeated_unnumbered_entry_lines_count_levels():
    from capitalguard.application.services.signal_text_facts import (
        stated_multiple_entry_levels)
    multiline = ("BTCUSDT Futures LONG\norder_type=MARKET\n"
                 "Entry: 49500 @60%\nEntry: 49200 @40%\nStop: 48800\n"
                 "TP1: 50500 @50%\nTP2: 51500 @50%")
    assert stated_multiple_entry_levels(multiline) is True
    single = LITERAL_PIPE_TEXT.replace(" | Entry: 49200 @40%", "")
    assert stated_multiple_entry_levels(single) is False


def test_unresolved_order_type_hides_approve_until_chosen():
    # ن2 literal: single-entry STOP_MARKET stated in text, AI reading
    # dropped it — the choose-order-type blocker stands alone and the
    # approve button must stay hidden until the analyst chooses.
    text = ("BTCUSDT Futures LONG order_type=STOP_MARKET | Entry: 51200 | "
            "Stop: 50500 | TP1: 52200 @50% | TP2: 53200 @50%")
    preview = _preview(raw_text=text, order_type=None, entry=51200,
                       stop_loss=50500,
                       targets=[{"price": 52200, "close_percent": 50},
                                {"price": 53200, "close_percent": 50}],
                       entry_kind=None,
                       entry_terms=[])
    blockers = tsh.preview_blockers(preview)
    assert any("اختر نوع الطلب" in b for b in blockers)
    assert not _approve_shown(preview)
    chosen = tsh.apply_preview_value_fields(preview, {"order_type": "STOP_MARKET"})
    assert not any("اختر نوع الطلب" in b for b in tsh.preview_blockers(chosen))
    assert _approve_shown(chosen)
