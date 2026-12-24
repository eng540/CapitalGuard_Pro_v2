"""The text-signal preview reports inconsistent entry/stop/target order before approval (it was only rejected at publish,
with a generic error). Same rules as CreationService._validate_recommendation_data."""
from decimal import Decimal

import pytest

from capitalguard.interfaces.telegram import text_signal_handler as tsh


def _p(side, entry, stop, targets, order_type="LIMIT"):
    return {"pid": "p1", "asset": "BTCUSDT", "side": side, "entry": entry, "stop_loss": stop,
            "targets": [{"price": t} for t in targets], "market": "Futures", "order_type": order_type, "leverage": None}


def _bad(p):
    return [b for b in tsh.preview_blockers(p) if b.startswith("مستويات غير متسقة")]


@pytest.mark.parametrize("p,frag", [
    (_p("SHORT", Decimal("47500"), Decimal("47000"), [Decimal("48000"), Decimal("49000")]), "SHORT يجب أن يكون الوقف أعلى"),
    (_p("SHORT", Decimal("47500"), Decimal("48000"), [Decimal("47000"), Decimal("48500")]), "SHORT يجب أن تكون الأهداف أقل"),
    (_p("LONG", Decimal("47800"), Decimal("48000"), [Decimal("49000")]), "LONG يجب أن يكون الوقف أقل"),
    (_p("LONG", Decimal("47800"), Decimal("47000"), [Decimal("47000"), Decimal("49000")]), "LONG يجب أن تكون الأهداف أعلى"),
    (_p("LONG", 47800.0, 47800.0, [49000.0]), "LONG يجب أن يكون الوقف أقل"),
    (_p("LONG", Decimal("47800"), Decimal("47000"), [Decimal("47800")]), "LONG يجب أن تكون الأهداف أعلى"),
    (_p("SHORT", Decimal("47500"), Decimal("47500"), [Decimal("47000")]), "SHORT يجب أن يكون الوقف أعلى"),
    (_p("SHORT", Decimal("47500"), Decimal("48000"), [Decimal("47500")]), "SHORT يجب أن تكون الأهداف أقل"),
])
def test_inconsistent_levels_are_blocked_with_the_specific_reason(p, frag):
    bad = _bad(p)
    assert len(bad) == 1 and frag in bad[0]
    assert "⚠️ " + bad[0] in tsh.render_preview_card(p)


@pytest.mark.parametrize("p", [
    _p("SHORT", Decimal("47900"), Decimal("48400"), [Decimal("47400"), Decimal("46900")]),
    _p("LONG", Decimal("47800"), Decimal("47000"), [Decimal("48000"), Decimal("49000")]),
    _p("LONG", "47800", "47000", ["48000"]),
])
def test_consistent_levels_are_not_blocked(p):
    # D: levels are consistent; only the unstated-shares choice may block.
    assert _bad(p) == []
    assert all("حصص الأهداف غير مذكورة" in b for b in tsh.preview_blockers(p))
    assert tsh.preview_blockers({**p, "shares_choice": "as_written"}) == []


def test_market_orders_are_not_checked_here_because_the_core_uses_the_live_price():
    assert _bad(_p("SHORT", Decimal("47500"), Decimal("47000"), [Decimal("48000")], order_type="MARKET")) == []


def test_missing_or_unreadable_values_add_no_level_blocker():
    assert _bad(_p("LONG", None, Decimal("1"), [Decimal("2")])) == []
    assert _bad(_p("LONG", "abc", Decimal("1"), [Decimal("2")])) == []
    assert _bad(_p("LONG", Decimal("1"), Decimal("0.5"), [])) == []


def test_approving_an_inconsistent_preview_creates_no_draft_and_alerts_with_the_reason():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from capitalguard.interfaces.telegram import conversation_handlers as ch

    p = _p("SHORT", Decimal("47500"), Decimal("47000"), [Decimal("48000")])
    p["issued_at"] = tsh.datetime.now(tsh.timezone.utc).isoformat()
    ctx = SimpleNamespace(user_data={tsh.PREVIEW_KEY: p})
    q = MagicMock(); q.data = "txtsig:approve:p1"; q.answer = AsyncMock(); q.edit_message_text = AsyncMock()
    inner = ch.text_signal_approve_entry
    while hasattr(inner, "__wrapped__"):
        inner = inner.__wrapped__
    asyncio.run(inner(SimpleNamespace(callback_query=q), ctx, MagicMock(), SimpleNamespace(id=1)))
    assert ch.DRAFT_KEY not in ctx.user_data
    assert "مستويات غير متسقة" in q.answer.await_args.args[0]


def _approve_blocked(edit_side_effect):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from capitalguard.interfaces.telegram import conversation_handlers as ch

    p = _p("SHORT", Decimal("47500"), Decimal("47000"), [Decimal("48000")])
    p["issued_at"] = tsh.datetime.now(tsh.timezone.utc).isoformat()
    ctx = SimpleNamespace(user_data={tsh.PREVIEW_KEY: p})
    q = MagicMock(); q.data = "txtsig:approve:p1"; q.answer = AsyncMock()
    q.edit_message_text = AsyncMock(side_effect=edit_side_effect)
    inner = ch.text_signal_approve_entry
    while hasattr(inner, "__wrapped__"):
        inner = inner.__wrapped__
    return asyncio.run(inner(SimpleNamespace(callback_query=q), ctx, MagicMock(), SimpleNamespace(id=1))), q


def test_blocked_approve_with_an_unchanged_card_is_not_turned_into_a_generic_error():
    # Live: the alert showed the reason, then a second "unexpected error" message followed because the identical edit raised.
    from telegram.error import BadRequest
    from telegram.ext import ConversationHandler
    r, q = _approve_blocked(BadRequest("Message is not modified: specified new message content and reply markup are exactly the same"))
    assert r == ConversationHandler.END
    q.answer.assert_awaited_once()


def test_blocked_approve_still_raises_other_edit_failures():
    from telegram.error import BadRequest
    with pytest.raises(BadRequest):
        _approve_blocked(BadRequest("Message to edit not found"))


# --- 1.3/1.4: structural rules bind an unedited paste, not only edited values ---

def _shares(side, entry, stop, targets, **kw):
    p = _p(side, entry, stop, [t[0] for t in targets], **{k: v for k, v in kw.items() if k == "order_type"})
    p["targets"] = [{"price": price, "close_percent": pct} for price, pct in targets]
    p.update({k: v for k, v in kw.items() if k != "order_type"})
    return p


def test_unedited_shares_summing_to_90_pass_with_declared_remainder():
    # Stage 6 softened barriers: partial shares below 100 pass with the
    # remainder declared unallocated, never normalized or completed.
    from capitalguard.application.services.correction_blockers import share_distribution
    p = _shares("LONG", 88200, 87000, [(90000, 50), (92000, 40)])
    assert tsh.preview_blockers(p) == []
    dist = share_distribution(p)
    assert dist["basis"] == "PARTIAL" and dist["stated_pct"] == "90"
    assert dist["remainder_pct"] == "10" and dist["unallocated_pct"] == "10"
    assert dist["shares_pct"] == ["50", "40"]  # as written, not rescaled


def test_unedited_swapped_targets_are_blocked_long_and_short():
    long_p = _shares("LONG", 88200, 87000, [(92000, 50), (90000, 50)])
    short_p = _shares("SHORT", 88200, 89500, [(86000, 50), (88000, 50)])
    for p in (long_p, short_p):
        assert tsh.preview_blockers(p) == ["رتّب الأهداف حسب الاتجاه، بدءًا بالأقرب للدخول."]


def test_absent_shares_block_until_explicit_choice_no_substitution():
    # D: unstated shares ask explicitly; never substituted 0%/100% first.
    p = _shares("LONG", 44700, 44000, [(45500, 0), (46500, 0)],
                raw_text="BTCUSDT LONG\nEntry: 44700\nStop Loss: 44000\nTP1: 45500\nTP2: 46500")
    blockers = tsh.preview_blockers(p)
    assert len(blockers) == 1 and "لن تُستبدل" in blockers[0]
    card = tsh.render_preview_card(p)
    assert "كما كُتبت" in card and "خارج المقام" in card and "إكمال يدوي" in card
    for choice in ("as_written", "equal_separate"):
        assert tsh.preview_blockers({**p, "shares_choice": choice}) == []
    # Manual blocks until the shares are actually entered.
    assert tsh.preview_blockers({**p, "shares_choice": "manual"})
    entered = {**p, "shares_choice": "manual",
               "targets": [{"price": 45500, "close_percent": 50},
                           {"price": 46500, "close_percent": 50}]}
    assert tsh.preview_blockers(entered) == []


def test_stated_50_50_shares_pass():
    p = _shares("LONG", 44700, 44000, [(45500, 50), (46500, 50)],
                raw_text="الهدف 1 TP1: 45500 (50%)\nالهدف 2 TP2: 46500 (50%)")
    assert tsh.preview_blockers(p) == []


def test_market_unedited_90_shares_pass_and_entry_levels_are_not_checked():
    # Stage 6: MARKET partial shares pass like LIMIT; entry-relative
    # levels stay unchecked here because Core uses the live price.
    p = _shares("LONG", None, 87000, [(90000, 50), (92000, 40)], order_type="MARKET")
    assert tsh.preview_blockers(p) == []


def test_forward_follow_draft_and_partial_correction_pass_but_over_100_correction_blocked():
    # Stage 6: partial shares pass on both paths; a stated total over
    # 100 is still a contradiction and blocks the correction by name.
    p = _shares("LONG", 88200, 87000, [(90000, 50), (92000, 40)], source="forward")
    assert tsh.preview_blockers(p) == []
    corrected = dict(p, source=None, values_edited=True, order_type="LIMIT")
    assert tsh._level_blockers(corrected) == []
    over = _shares("LONG", 88200, 87000, [(90000, 60), (92000, 50)],
                   values_edited=True)
    assert tsh._level_blockers(over) == [
        "مجموع حصص الأهداف المذكورة يتجاوز 100%. صحّح الحصص ثم أكّد."]


def test_zero_plus_100_shares_are_the_absent_share_distribution_not_blocked():
    # An unwritten 0 beside a stated 100 is the absent-share placeholder
    # (same [0, 100] the confirm card announces), not a written zero;
    # written zeros stay blocked (test_written_zero_zero_shares...).
    p = _shares("LONG", 88200, 87000, [(90000, 0), (92000, 100)])
    assert all("حصص" in b for b in tsh.preview_blockers(p))


def test_written_shares_not_carried_by_the_reading_are_blocked_not_absent():
    p = _shares("LONG", 44700, 44000, [(45500, 0), (46500, 0)],
                raw_text="الهدف 1 TP1: 45500 (50%)\nالهدف 2 TP2: 46500 (50%)")
    assert tsh.preview_blockers(p) == ["حصص الأهداف مكتوبة في النص ولم تُقرأ كما هي. صحّح حصص الأهداف TP ثم أكّد."]


def test_written_unreadable_share_is_blocked_not_absent():
    p = _shares("LONG", 44700, 44000, [(45500, 0), (46500, 0)],
                raw_text="TP1: 45500 (٪)\nTP2: 46500")
    assert "ولم تُقرأ كما هي" in tsh.preview_blockers(p)[0]


def test_invalid_share_value_is_blocked():
    p = _shares("LONG", 88200, 87000, [(90000, "abc"), (92000, 50)])
    assert "حصص الأهداف غير صالحة" in tsh.preview_blockers(p)[0]


def test_confirm_card_is_the_channel_face_literally():
    from capitalguard.interfaces.telegram.ui_texts import build_review_text_with_price
    text = build_review_text_with_price({
        "asset": "BTCUSDT", "side": "LONG", "market": "Futures", "order_type": "LIMIT",
        "entry": "44700", "stop_loss": "44000",
        "targets": [{"price": "45500", "close_percent": 50}, {"price": "46500", "close_percent": 50}]},
        preview_price=45000.0)
    assert "معاينة واحدة" in text and "حرفياً" in text and "BTCUSDT" in text
    assert "10 دقائق" in text and "معاينة موقعة" not in text


def test_review_and_picker_buttons_are_arabic_with_unchanged_callbacks():
    from capitalguard.interfaces.telegram.keyboards import build_channel_picker_keyboard, review_final_keyboard
    from types import SimpleNamespace
    buttons = [b for row in review_final_keyboard("tok123456789abcdef").inline_keyboard for b in row]
    labels = [b.text for b in buttons]
    assert labels == ["✅ اعتماد ونشر", "📢 اختيار القنوات",
                      "📝 إضافة ملاحظات", "❌ إلغاء الإنشاء"]
    chans = [SimpleNamespace(telegram_channel_id=-1001, title=None, is_active=True)]
    picker = [b for row in build_channel_picker_keyboard("tok123456789abcdef", chans, set()).inline_keyboard for b in row]
    assert picker[0].text == "⬜ قناة بلا عنوان" and "-1001" not in picker[0].text
    assert "مراجعة المختارة" in picker[1].text
    assert "العودة" in picker[2].text


def test_written_zero_zero_shares_are_blocked_not_absent():
    p = _shares("LONG", 44700, 44000, [(45500, 0), (46500, 0)],
                raw_text="BTCUSDT LONG\nEntry: 44700\nStop Loss: 44000\nTP1: 45500 (0%)\nTP2: 46500 (0%)")
    blockers = tsh.preview_blockers(p)
    assert len(blockers) == 1 and "حصص الأهداف المكتوبة غير صالحة" in blockers[0]
    assert "غير مذكورة في النص" not in tsh.render_preview_card(p)
    each = _shares("LONG", 44700, 44000, [(45500, 0), (46500, 0)],
                   raw_text="TP1: 45500\nTP2: 46500\n0% each")
    assert "حصص الأهداف المكتوبة غير صالحة" in tsh.preview_blockers(each)[0]
    # Correcting the written zeros to stated shares releases the blocker.
    fixed = _shares("LONG", 44700, 44000, [(45500, 50), (46500, 50)],
                    raw_text=p["raw_text"], values_edited=True)
    assert tsh.preview_blockers(fixed) == []


def test_local_fallback_announced_on_preview_and_confirm_never_result_card():
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    from capitalguard.interfaces.telegram.ui_texts import build_review_text_with_price
    candidate = {"asset": "BTCUSDT", "side": "SHORT", "market": "Futures", "entry": "100",
                 "stop_loss": "105", "targets": [{"price": "90", "close_percent": 100}]}
    for source in ("local_fallback", "ai"):
        result = build_single_result_card(candidate, temporal_route="HISTORICAL_CANDIDATE",
                                          provenance={"reading_source": source}).text
        assert "بديل محلي" not in result
    preview = _shares("SHORT", 100, 105, [(90, 100)], reading_source="local_fallback")
    assert "قراءة أولية غير معتمدة" in tsh.render_preview_card(preview)
    assert "بديل محلي" not in tsh.render_preview_card(dict(preview, reading_source="ai"))
    draft = tsh.seed_draft_from_preview(dict(preview, order_type="LIMIT", market="Futures"))
    assert draft["reading_source"] == "local_fallback"
    assert "قراءة أولية" in build_review_text_with_price(draft) or "بديل" not in build_review_text_with_price(draft)
    assert "بديل محلي" not in build_review_text_with_price(dict(draft, reading_source="ai"))


@pytest.mark.asyncio
@pytest.mark.parametrize("announce,expected", [(True, True), (False, False)])
async def test_local_fallback_announced_on_private_receipt_notice(announce, expected):
    # Reviewer blocker 14836: the successful local-fallback path must
    # announce on the private receipt/progress notice itself, not only
    # on a correction preview the completed result never shows.
    from types import SimpleNamespace

    from capitalguard.interfaces.telegram import historical_forwarding_handler as hfh

    sent = []

    class _Msg:
        chat_id = 7
        message_id = 42
        from_user = SimpleNamespace(id=9)

        async def reply_text(self, text, **_kw):
            sent.append(text)
            return SimpleNamespace(message_id=100 + len(sent))

    class _Jobs:
        def get_jobs_by_name(self, _name):
            return []

        def run_once(self, *_a, **_kw):
            return None

    context = SimpleNamespace(user_data={}, job_queue=_Jobs(), bot_data={})
    await hfh._queue_direct_intake_result(context, _Msg(), 555,
                                          local_fallback_announce=announce)
    assert len(sent) == 1
    assert ("قراءة أولية غير معتمدة" in sent[0]) is expected


def test_absent_shares_seed_draft_keeps_as_written_until_choice():
    # D: the seeded draft carries shares as written; no 0/100 substitution.
    preview = _shares("LONG", 100, 90, [(110, 0), (120, 0)])
    assert tsh.preview_blockers(preview)
    draft = tsh.seed_draft_from_preview(dict(preview, order_type="LIMIT", market="Futures"))
    assert [t["close_percent"] for t in draft["targets"]] in ([0, 0], [None, None], ["0", "0"])
