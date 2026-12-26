"""Face 2k acceptance: the 44 owner-approved models, literal.

Model prices are the approved face examples (entry 100,000); a separate
realistic-price case uses BTCUSDT near the live market at test authoring
(46,307 USDT, Finnhub/Binance snapshot 2026-12-23 15:40 UTC). Face times
are UTC (owner decision 2026-12-23): model Aden times render minus 3h.
The channel line is an HTML link in production; tests normalize it to the
model's markdown form. Buttons are the keyboard, tested separately.
"""
import pytest
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

from capitalguard.interfaces.formatting.channel_lifecycle import (
    append_display_number, event_line)
from capitalguard.interfaces.telegram.keyboards import public_channel_keyboard
from capitalguard.interfaces.telegram.ui_texts import build_channel_face_text

CHANNEL = "CG Test Lab Channel"
URL = "https://t.me/c/1234567890/45"


def ev(kind, data=None):
    return NS(event_type=kind, event_data=data or {}, event_timestamp=None, id=0)


def rec(**over):
    base = dict(
        asset="BTCUSDT", side="LONG", status="ACTIVE", order_type="LIMIT",
        market="Futures", leverage_x=20, entry=Decimal(100000),
        stop_loss=Decimal(95000),
        targets=NS(values=[NS(price=Decimal(110000), close_percent=50),
                           NS(price=Decimal(120000), close_percent=50)]),
        events=[], open_size_percent=Decimal(100), exit_price=None,
        closed_at=None, activated_at=None, created_at=None,
        native_order_kind=None, native_acceptance_revision=None,
        entry_plan_terms=None, profit_stop_mode="NONE",
        profit_stop_active=False, profit_stop_price=None,
        entry_activation_price=None,
    )
    base.update(over)
    return NS(**base)


def face(r, number=1234, **kw):
    text = build_channel_face_text(r, display_number=number, channel_name=CHANNEL,
                                   channel_url=URL, **kw)
    return text.replace(f'📌 <a href="{URL}">{CHANNEL}</a>',
                        f"📌 [{CHANNEL}](رابط القناة)").replace('<b>', '').replace('</b>', '')


def closed_tp(**over):
    base = dict(status="CLOSED", open_size_percent=Decimal(0),
                exit_price=Decimal(120000),
                closed_at=datetime(2026, 12, 25, 12, 4, tzinfo=timezone.utc),
                events=[ev("TP1_HIT", {"price": 110000}),
                        ev("PARTIAL", {"price": 110000, "lifecycle_close_percent": 50, "mode": "AUTO"}),
                        ev("TP2_HIT", {"price": 120000}),
                        ev("FINAL_CLOSE", {"price": 120000, "reason": "AUTO_FINAL", "mode": "AUTO"})])
    base.update(over)
    return rec(**base)


def test_stop_market_pending():
    r = rec(status="PENDING", order_type="STOP_MARKET",
            native_order_kind="PLAN", native_acceptance_revision="rev",
            entry_plan_terms={"legs": [{"kind": "LIMIT", "price": "100000", "weight": "100"}],
                              "close_interval_ms": 14400000, "close_inclusive": True})
    assert face(r, valid_until=datetime(2026, 12, 24, 9, 4, tzinfo=timezone.utc)) == """🛡️ #توصية #1234 · #BTCUSDT · 📈 LONG
⚡ Futures · 20x
⏳ Pending · STOP_MARKET
│ دخول إن صعد السعر إلى 100,000
━━━━━━━━━━━━━━

│ 🎯 Entry: 100,000
│ 💼 Planned 100% · Unfunded 0% declared
│ 🕒 Valid until: 09:04 UTC, 24 Dec

│ 🚀 TP1: 110,000   · Close 50%
│ 🔜 TP2: 120,000  · Close 50%


│ 🛑 SL: 95,000 · H4 close ≤ 95,000
│ 📏 Stop Distance 5.00% · 📐 R:R (TP1) 1:2.00

📌 [CG Test Lab Channel](رابط القناة)"""


def test_limit_pending_active_partial():
    assert face(rec(status="PENDING"), 1235) == """🛡️ #توصية #1235 · #BTCUSDT · 📈 LONG
⚡ Futures · 20x
⏳ Pending · LIMIT
│ دخول إن هبط السعر إلى 100,000
━━━━━━━━━━━━━━

│ 🎯 Entry: 100,000
│ 💼 Single entry · share not stated in record
│ 🕒 Valid until cancelled by analyst

│ 🚀 TP1: 110,000   · Close 50%
│ 🔜 TP2: 120,000  · Close 50%


│ 🛑 SL: 95,000
│ 📏 Stop Distance 5.00% · 📐 R:R (TP1) 1:2.00

📌 [CG Test Lab Channel](رابط القناة)"""
    assert "🟢 Active · LIMIT" in face(rec(), 1235)
    partial = rec(open_size_percent=Decimal(50),
                  events=[ev("TP1_HIT", {"price": 110000}),
                          ev("PARTIAL", {"price": 110000, "lifecycle_close_percent": 50, "mode": "AUTO"})])
    text = face(partial, 1235)
    assert "🟡 Active · LIMIT · 50% closed" in text
    assert "│ ✅ TP1: 110,000   · Close 50%" in text
    assert "│ 🚀 TP2: 120,000  · Close 50%" in text
    assert "│ 💰 Realized on total: +5.00%" in text


def test_partial_profit_stop_break_even():
    partial = rec(open_size_percent=Decimal(50), profit_stop_mode="FIXED",
                  profit_stop_active=True, profit_stop_price=Decimal(100000),
                  events=[ev("TP1_HIT", {"price": 110000}),
                          ev("PARTIAL", {"price": 110000, "lifecycle_close_percent": 50, "mode": "AUTO"})])
    assert "│ 🔒 Profit Stop: 100,000 · Break-Even" in face(partial)


def test_closed_take_profit():
    assert face(closed_tp()) == """🛡️ #توصية #1234 · #BTCUSDT · 📈 LONG
⚡ Futures
🏆 Closed · Take Profit
━━━━━━━━━━━━━━

│ 🎯 Entry: 100,000
│ 🛑 SL: 95,000
│ 💼 Single entry · share not stated in record

│ ✅ TP1: 110,000   · Close 50%
│ ✅ TP2: 120,000  · Close 50%

│ 🕒 Closed: 12:04 UTC, 25 Dec
│ 🏁 Result: +15.00%

📌 [CG Test Lab Channel](رابط القناة)"""


def test_closed_stop_after_partial_and_full():
    after = rec(status="CLOSED", open_size_percent=Decimal(0), exit_price=Decimal(95000),
                closed_at=datetime(2026, 12, 23, 15, 40, tzinfo=timezone.utc),
                events=[ev("TP1_HIT", {"price": 110000}),
                        ev("PARTIAL", {"price": 110000, "lifecycle_close_percent": 50, "mode": "AUTO"}),
                        ev("FINAL_CLOSE", {"price": 95000, "reason": "SL_HIT", "mode": "AUTO"})])
    text = face(after, 1235)
    assert "🏁 Closed · Stop Loss" in text
    assert "│ ○ TP2: 120,000  · Close 50% · Not reached" in text
    assert "│ 🏁 Result: +2.50%" in text
    full = rec(status="CLOSED", open_size_percent=Decimal(0), exit_price=Decimal(95000),
               closed_at=datetime(2026, 12, 23, 15, 40, tzinfo=timezone.utc),
               events=[ev("FINAL_CLOSE", {"price": 95000, "reason": "SL_HIT", "mode": "AUTO"})])
    text = face(full, 1243)
    assert "│ ○ TP1: 110,000   · Close 50% · Not reached" in text
    assert "│ 🏁 Result: -5.00%" in text


def weighted(**over):
    base = dict(
        leverage_x=10, entry=Decimal(97000), stop_loss=Decimal(90000),
        targets=NS(values=[NS(price=Decimal(110000), close_percent=25),
                           NS(price=Decimal(115000), close_percent=25),
                           NS(price=Decimal(120000), close_percent=25),
                           NS(price=Decimal(125000), close_percent=25)]),
        native_order_kind="PLAN", native_acceptance_revision="rev",
        entry_plan_terms={"legs": [{"kind": "LIMIT", "price": "100000", "weight": "50"},
                                   {"kind": "LIMIT", "price": "94000", "weight": "50"}],
                          "close_interval_ms": None, "close_inclusive": True})
    base.update(over)
    return rec(**base)


def plan_fill(leg, basis, funded, position):
    return ev("ACTIVATED" if leg == 0 else "ENTRY_LEG_FILLED",
              {"mode": "NATIVE_PLAN", "revision": "rev", "entry_basis": basis,
               "funded_share": funded,
               "plan_effect": {"kind": "FILL", "leg": leg, "position": position}})


def test_weighted_partial_legs_and_complete():
    partial = weighted(events=[plan_fill(0, "100000", "50", 0)])
    text = face(partial, 1236)
    assert "🟢 Active · ⚖️ Weighted" in text
    assert "│ ① 🎯 Entry 1: 100,000 · 50% · Activated" in text
    assert "│ ② 🎯 Entry 2: 94,000 · 50% · Pending" in text
    assert "│ 🔭 Avg Entry on completion: 97,000" in text
    assert "│ 📏 Stop Distance 10.00% from activated avg" in text
    complete = weighted(events=[plan_fill(0, "100000", "50", 0),
                                plan_fill(1, "97000", "100", 1)])
    text = face(complete, 1236)
    assert "│ ⚖️ Avg Entry: 97,000" in text
    assert "Entry 1" not in text


def test_weighted_closed_trailing():
    r = weighted(status="CLOSED", open_size_percent=Decimal(0),
                 exit_price=Decimal(101500), stop_loss=Decimal(101500),
                 closed_at=datetime(2026, 12, 24, 6, 15, tzinfo=timezone.utc),
                 events=[plan_fill(0, "100000", "50", 0), plan_fill(1, "97000", "100", 1),
                         ev("TP1_HIT", {"price": 110000}), ev("TP2_HIT", {"price": 115000}),
                         ev("SL_UPDATED", {"mode": "TRAILING", "new": "101500"}),
                         ev("FINAL_CLOSE", {"price": 101500, "reason": "SL_HIT",
                                            "mode": "NATIVE_PLAN", "revision": "rev", "result_basis": "WEIGHTED_EXITS",
                                            "weighted_price_return_pct": "10.3100"})])
    text = face(r, 1236)
    assert "🏁 Closed · Trailing Stop · ⚖️ Weighted" in text
    assert "│ ⚖️ Avg Entry: 97,000" in text
    assert "│ 🔐 Trailing Stop: 101,500" in text
    assert "│ ○ TP3: 120,000  · Close 25% · Not reached" in text
    assert "│ 🏁 Result: +10.31%" in text


def test_spot_market_active_and_closed_no_leverage_no_margin():
    spot = rec(market="Spot", leverage_x=None, order_type="MARKET",
               events=[ev("CREATED_ACTIVE", {"venue_observed_at": "2026-12-23T09:04:00+00:00"})])
    text = face(spot, 1237)
    assert "🪙 Spot" in text and "🟢 Active · MARKET" in text
    assert "│ 🎯 Entry: 100,000 · 09:04 UTC" in text
    assert "│ 📏 Stop Distance 5.00%" in text
    assert "Margin" not in text and "20x" not in text
    closed = closed_tp(market="Spot", leverage_x=None)
    text = face(closed, 1237)
    assert "🪙 Spot" in text and "Margin" not in text and "🏁 Result: +15.00%" in text


def test_terminal_pre_entry_admin_unproven():
    when = datetime(2026, 12, 23, 13, 0, tzinfo=timezone.utc)
    cases = [
        ("PENDING_CANCELLED", 1238, "🚫 Cancelled before entry", "│ 🚫 No entry · No result"),
        ("EXPIRED", 1239, "⌛ Expired without entry", "│ ⌛ No entry · No result"),
        ("INVALIDATED", 1240, "⛔ Invalidated before entry", "│ ⛔ No entry · No result"),
        ("ADMINISTRATIVE_CLOSE", 1241, "🗂️ Closed administratively",
         "│ 🗂️ No market result recorded"),
    ]
    for kind, number, state, tail in cases:
        r = rec(status="CLOSED", open_size_percent=Decimal(0), closed_at=when,
                events=[ev(kind)])
        text = face(r, number)
        assert state in text and tail in text and "Result:" not in text.replace(tail, "")
    unproven = rec(status="CLOSED", open_size_percent=Decimal(50), closed_at=when,
                   events=[ev("PARTIAL", {"price": 110000, "lifecycle_close_percent": 50,
                                          "mode": "AUTO"}),
                           ev("FINAL_CLOSE", {"reason": "SL_HIT", "mode": "AUTO"})])
    text = face(unproven, 1242)
    assert "❔ Closed · Result Unproven" in text
    assert "│ ❔ Result: Unproven · Exits incomplete" in text
    assert "+0.00%" not in text


def test_short_pending_active_partial_closed():
    short = dict(side="SHORT", stop_loss=Decimal(105000),
                 targets=NS(values=[NS(price=Decimal(90000), close_percent=50),
                                    NS(price=Decimal(80000), close_percent=50)]))
    text = face(rec(status="PENDING", **short), 1245)
    assert "🛡️ #توصية #1245 · #BTCUSDT · 📉 SHORT" in text
    assert "│ دخول إن صعد السعر إلى 100,000" in text
    assert "│ 🛑 SL: 105,000" in text
    partial = rec(open_size_percent=Decimal(50), profit_stop_mode="FIXED",
                  profit_stop_active=True, profit_stop_price=Decimal(100000),
                  events=[ev("TP1_HIT", {"price": 90000}),
                          ev("PARTIAL", {"price": 90000, "lifecycle_close_percent": 50, "mode": "AUTO"})],
                  **short)
    text = face(partial, 1245)
    assert "🟡 Active · LIMIT · 50% closed" in text
    assert "│ 💰 Realized on total: +5.00%" in text


def test_closed_manual_and_corrected():
    manual = rec(status="CLOSED", open_size_percent=Decimal(0), exit_price=Decimal(108000),
                 closed_at=datetime(2026, 12, 23, 11, 20, tzinfo=timezone.utc),
                 events=[ev("FINAL_CLOSE", {"price": 108000, "reason": "MANUAL_CLOSE",
                                            "mode": "MANUAL"})])
    text = face(manual, 1246)
    assert "🏁 Closed · Manual" in text and "│ 🏁 Result: +8.00%" in text
    assert "│ ⚠️ Corrected · See Record" in face(rec(), 1247, corrected=True)


def test_closed_trailing_scalar():
    r = rec(status="CLOSED", open_size_percent=Decimal(0), exit_price=Decimal(106000),
            stop_loss=Decimal(106000),
            closed_at=datetime(2026, 12, 24, 6, 15, tzinfo=timezone.utc),
            events=[ev("TP1_HIT", {"price": 110000}),
                    ev("PARTIAL", {"price": 110000, "lifecycle_close_percent": 50, "mode": "AUTO"}),
                    ev("SL_UPDATED", {"mode": "TRAILING", "new": "106000"}),
                    ev("FINAL_CLOSE", {"price": 106000, "reason": "SL_HIT", "mode": "AUTO"})])
    text = face(r, 1244)
    assert "🏁 Closed · Trailing Stop" in text
    assert "│ 🎯 Entry: 100,000 · 🔐 Trailing Stop: 106,000" in text
    assert "│ 🏁 Result: +8.00%" in text


def test_face_honesty_no_current_price_costs_log_internal():
    text = face(rec(open_size_percent=Decimal(50),
                    events=[ev("TP1_HIT", {"price": 110000}),
                            ev("PARTIAL", {"price": 110000, "lifecycle_close_percent": 50,
                                           "mode": "AUTO"})]))
    for banned in ("Price:", "fees", "funding", "slippage", "Log:", "REC-", "AN-",
                   "غير متاح", "<i>", "Unrealized"):
        assert banned not in text


def test_partial_unproven_realized_not_zero():
    r = rec(open_size_percent=Decimal(50),
            events=[ev("PARTIAL", {"price": "bad", "lifecycle_close_percent": 50, "mode": "AUTO"})])
    assert "│ 💰 Realized on total: Unproven" in face(r)


def test_event_reply_models_one_line_with_number_and_asset_tag():
    cases = [
        ("▶️", "تفعّلت التوصية عند 100,000", 1234),
        ("✅", "تحقّق الهدف 1 عند 110,000", 1234),
        ("🏆", "أُغلقت عند الهدف الأخير · النتيجة +15.00%", 1234),
        ("🛑", "أُغلق المتبقي عند الوقف · النتيجة +2.50%", 1235),
        ("🪜", "تفعّلت دفعة الدخول 1 عند 100,000", 1236),
        ("⚖️", "اكتمل الدخول عند متوسط 97,000", 1236),
        ("🔐", "فُعّل الوقف المتحرك عند 99,000", 1236),
        ("🔐", "تقدّم الوقف المتحرك إلى 101,500", 1236),
        ("🔐", "أُغلق المتبقي بالوقف المتحرك · النتيجة +10.31%", 1236),
        ("✋", "أُغلقت يدوياً · النتيجة +8.00%", 1246),
        ("⚠️", "تصحيح: لم يتحقّق الهدف 1 · السجل محدّث", 1247),
    ]
    for icon, phrase, number in cases:
        line = append_display_number(event_line(icon, "BTCUSDT", "LONG", phrase), number)
        assert line == f"{icon} #BTCUSDT LONG — {phrase} · #{number}"
        assert "\n" not in line


def test_keyboard_follow_and_record_no_refresh():
    kb = public_channel_keyboard(7, "FixtureBot", scalar_delivery_id=88)
    labels = [[b.text for b in row] for row in kb.inline_keyboard]
    assert labels == [["👁️ متابعة التوصية", "🛡️ سجل التوصية"]]
    assert all(b.callback_data is None for row in kb.inline_keyboard for b in row)
    unbound = public_channel_keyboard(7, "FixtureBot")
    assert [[b.text for b in row] for row in unbound.inline_keyboard] == [["👁️ متابعة التوصية", "🛡️ سجل التوصية"]]


def test_realistic_live_market_prices():
    # BTCUSDT 46,307 USDT live snapshot 2026-12-23 15:40 UTC (Finnhub/Binance);
    # entry/stop/targets are a realistic recommendation around that market.
    r = rec(status="PENDING", entry=Decimal(46300), stop_loss=Decimal(43985),
            targets=NS(values=[NS(price=Decimal(48615), close_percent=50),
                               NS(price=Decimal(50930), close_percent=50)]))
    text = face(r, 1)
    assert "│ دخول إن هبط السعر إلى 46,300" in text
    assert "│ 🚀 TP1: 48,615   · Close 50%" in text
    assert "│ 📏 Stop Distance 5.00% · 📐 R:R (TP1) 1:1.00" in text


_user_seq = [990000]


def _db_rec(session, asset="BTCUSDT"):
    from capitalguard.infrastructure.db.models import Recommendation, User
    _user_seq[0] += 1
    user = User(telegram_user_id=_user_seq[0], username=f"face-owner-{_user_seq[0]}")
    session.add(user)
    session.flush()
    row = Recommendation(analyst_id=user.id, asset=asset, side="LONG",
                         entry=Decimal(46300), stop_loss=Decimal(43985),
                         targets=[{"price": "48615", "close_percent": 50}])
    session.add(row)
    session.flush()
    return row


def test_display_number_sequential_per_channel_stable_never_reused(db_session):
    from capitalguard.application.services.identity_service import IdentityService
    from capitalguard.infrastructure.db.models import Channel

    db_session.add(Channel(analyst_id=_db_rec(db_session).analyst_id,
                           telegram_channel_id=-100111, username="cgtestlab",
                           title="CG Test Lab Channel"))
    first, second, third = _db_rec(db_session), _db_rec(db_session), _db_rec(db_session)
    a = IdentityService.channel_face_identity(db_session, first.id, -100111, ensure=True)
    b = IdentityService.channel_face_identity(db_session, second.id, -100111, ensure=True)
    other = IdentityService.channel_face_identity(db_session, first.id, -100222, ensure=True)
    assert (a["display_number"], b["display_number"]) == (1, 2)
    assert other["display_number"] == 1  # sequence is per channel
    assert a["channel_name"] == "CG Test Lab Channel"
    assert a["channel_url"] == "https://t.me/cgtestlab"
    # Stable across UPDATE/REPLY reads; re-ensure never renumbers.
    again = IdentityService.channel_face_identity(db_session, first.id, -100111, ensure=True)
    assert again["display_number"] == 1
    # Deleting a ref never reuses its number: the counter only moves forward.
    from capitalguard.infrastructure.db.models import RecommendationChannelRef
    ref = db_session.query(RecommendationChannelRef).filter_by(
        recommendation_id=second.id).one()
    db_session.delete(ref)
    db_session.flush()
    c = IdentityService.channel_face_identity(db_session, third.id, -100111, ensure=True)
    assert c["display_number"] == 3


def test_private_channel_post_link_after_message_known(db_session):
    from capitalguard.application.services.identity_service import IdentityService
    from capitalguard.infrastructure.db.models import Channel

    row = _db_rec(db_session)
    db_session.add(Channel(analyst_id=row.analyst_id, telegram_channel_id=-100333,
                           username=None, title="Private Lab"))
    before = IdentityService.channel_face_identity(db_session, row.id, -100333, ensure=True)
    assert before["channel_url"] is None
    after = IdentityService.channel_face_identity(
        db_session, row.id, -100333, message_id=45, ensure=True)
    assert after["channel_url"] == "https://t.me/c/333/45"
    assert after["display_number"] == before["display_number"]


def test_blocker1_pending_validity_names_analyst_via_decision_path():
    from capitalguard.interfaces.telegram.ui_texts import build_channel_decision_text
    text = build_channel_decision_text(rec(status="PENDING"))
    assert "Valid until cancelled by analyst" in text


def test_blocker2_market_entry_time_is_venue_observation_evidence():
    from capitalguard.interfaces.telegram.ui_texts import build_channel_face_text as build
    base = dict(status="ACTIVE", order_type="MARKET", market="Spot", leverage_x=None,
                activated_at=datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc))
    no_evidence = build(rec(**base))
    assert "Entry: 100,000 ·" not in no_evidence
    with_evidence = build(rec(events=[ev("CREATED_ACTIVE", {
        "venue_observed_at": "2026-12-23T09:04:00+00:00"})], **base))
    assert "Entry: 100,000 · 09:04 UTC" in with_evidence


def test_blocker3_record_aden_margin_risk_no_open_price():
    from capitalguard.interfaces.telegram.ui_texts import build_channel_analysis_text
    r = rec(status="PENDING", events=[ev("ACTIVATED")])
    r.events[0].event_timestamp = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)
    text = build_channel_analysis_text(r)
    assert "Margin risk at Stop (theoretical): <code>100.00%</code>" in text  # 5% x 20 capped
    assert "Aden" in text and "UTC" not in text
    assert "السعر المرصود" not in text


def test_blocker4_plan_partial_one_leg_realized_from_actual_basis():
    from capitalguard.application.services.position_returns import active_partial_realized
    r = rec(open_size_percent=Decimal(75), events=[ev("PARTIAL", {
        "mode": "NATIVE_PLAN", "price": "110000", "entry_basis": "100000",
        "funded_share": "50",
        "plan_effect": {"kind": "TARGET", "target": 1, "close_share": "25"}})])
    out = active_partial_realized(r)
    assert out is not None and out["closed_share"] == Decimal(25)
    # Owner 2026-12-23: one basis on planned capital; 25% of funded 50%
    # at +10% is 1.25% of planned, not 2.50% of funded.
    assert out["realized_on_total_pct"] == Decimal("1.25")


def test_blocker5_bold_stop_and_result_on_face():
    from capitalguard.interfaces.telegram.ui_texts import build_channel_face_text as build
    assert "│ 🛑 <b>SL: 95,000</b>" in build(rec())
    assert "│ 🏁 <b>Result: +15.00%</b>" in build(closed_tp())


def test_record_depth_closed_costs_r_margin_duration_target_percents_aden():
    from capitalguard.interfaces.telegram.ui_texts import build_channel_analysis_text
    r = closed_tp(
        activated_at=datetime(2026, 12, 23, 9, 4, tzinfo=timezone.utc),
        closed_at=datetime(2026, 12, 25, 12, 4, tzinfo=timezone.utc))
    text = build_channel_analysis_text(r)
    assert "التكاليف: قبل الرسوم والتمويل والانزلاق — لم تُحتسب." in text
    assert "R: <code>+3.00R</code>" in text  # +15% on a 5% initial stop risk
    assert "العائد على الهامش Margin (نظري، 20×): <code>+300.00%</code>" in text
    assert "المدة Duration: <code>2ي 3س 0د</code>" in text
    assert "2026-12-23 12:04:00 Aden" in text
    assert "2026-12-25 15:04:00 Aden" in text
    assert "الهدف 1 TP1: <code>+10.00%</code>" in text
    assert "الهدف 2 TP2: <code>+20.00%</code>" in text
    assert "UTC" not in text
    # None of the record depth leaks onto the channel face.
    face_text = face(r)
    for detail in ("التكاليف", "Margin", "Duration", "+10.00%", "Aden"):
        assert detail not in face_text


def test_record_depth_spot_never_leverage_or_margin():
    from capitalguard.interfaces.telegram.ui_texts import build_channel_analysis_text
    pending = build_channel_analysis_text(
        rec(status="PENDING", market="Spot", leverage_x=20))
    assert "الرافعة المسجّلة" not in pending
    assert "Margin risk" not in pending
    closed = build_channel_analysis_text(closed_tp(market="Spot", leverage_x=20))
    assert "الرافعة المسجّلة" not in closed
    assert "العائد على الهامش" not in closed


def test_record_depth_r_unproven_when_stop_moved_without_initial_evidence():
    from capitalguard.interfaces.telegram.ui_texts import build_channel_analysis_text
    r = closed_tp(events=[
        ev("SL_UPDATED", {"mode": "TRAILING", "new": "106000"}),
        ev("PARTIAL", {"price": 110000, "lifecycle_close_percent": 50, "mode": "AUTO"}),
        ev("FINAL_CLOSE", {"price": 120000, "reason": "AUTO_FINAL", "mode": "AUTO"})],
        stop_loss=Decimal(106000), profit_stop_mode="TRAILING",
        profit_stop_active=True, profit_stop_price=Decimal(106000))
    text = build_channel_analysis_text(r)
    assert "R: غير مثبت" in text
    assert "R: <code>" not in text


def test_record_depth_zone_target_percents_and_margin_risk_are_ranges():
    from capitalguard.interfaces.telegram.ui_texts import build_channel_analysis_text
    r = rec(status="PENDING", native_order_kind="PLAN",
            native_acceptance_revision="rev",
            entry_plan_terms={"legs": [{"kind": "LIMIT", "price": "99000",
                                        "price_to": "101000", "weight": "100"}],
                              "close_interval_ms": None, "close_inclusive": True})
    text = build_channel_analysis_text(r)
    assert "نسب الأهداف من طرفا منطقة الدخول" in text
    assert "الهدف 1 TP1: من <code>+8.91%</code> إلى <code>+11.11%</code>" in text
    assert "Margin risk at Stop (theoretical): <code>80.81%–100.00%</code>" in text


def test_validity_stored_shown_and_expires(db_session):
    from datetime import timedelta
    from capitalguard.application.services.pending_reminder_service import expire_due_pending
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    from capitalguard.interfaces.telegram.ui_texts import build_channel_decision_text
    from capitalguard.infrastructure.db.models import RecommendationEvent

    row = _db_rec(db_session)
    row.status = row.status.PENDING
    row.valid_until = datetime(2026, 12, 24, 9, 4, tzinfo=timezone.utc)
    db_session.flush()
    entity = RecommendationRepository()._to_entity(row)
    assert "Valid until: 09:04 UTC, 24 Dec" in build_channel_decision_text(entity)
    # Not yet due: untouched. Past validity: EXPIRED end, no result invented.
    assert expire_due_pending(db_session, datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc)) == 0
    assert expire_due_pending(db_session, datetime(2026, 12, 24, 9, 5, tzinfo=timezone.utc)) == 1
    db_session.refresh(row)
    assert row.status.value == "CLOSED"
    kinds = [e.event_type for e in db_session.query(RecommendationEvent)
             .filter_by(recommendation_id=row.id).all()]
    assert "EXPIRED" in kinds
    # No validity set: never expires by sweep.
    other = _db_rec(db_session)
    other.status = other.status.PENDING
    other.valid_until = None
    db_session.flush()
    assert expire_due_pending(db_session, datetime(2027, 1, 1, tzinfo=timezone.utc)) == 0


def test_record_price_unavailable_or_dated_snapshot():
    from capitalguard.interfaces.telegram.ui_texts import build_channel_analysis_text
    text = build_channel_analysis_text(rec(status="PENDING"))
    assert "Price: Unavailable" in text


def test_bold_trailing_stop_closed_scalar_and_weighted():
    from capitalguard.interfaces.telegram.ui_texts import build_channel_face_text as build
    scalar = closed_tp(stop_loss=Decimal(106000), events=[
        ev("TP1_HIT", {"price": 110000}),
        ev("PARTIAL", {"price": 110000, "lifecycle_close_percent": 50, "mode": "AUTO"}),
        ev("SL_UPDATED", {"mode": "TRAILING", "new": "106000"}),
        ev("FINAL_CLOSE", {"price": 106000, "reason": "SL_HIT", "mode": "AUTO"})])
    assert "🔐 <b>Trailing Stop: 106,000</b>" in build(scalar)


def test_validity_bound_in_preview_and_web_payload():
    from capitalguard.domain.preview_binding import recommendation_content_hash
    from capitalguard.interfaces.api.routers.webapp import WebAppSignal, _web_recommendation_from_payload
    base = {"asset": "BTCUSDT", "side": "LONG", "market": "Futures", "order_type": "LIMIT",
            "entry": "46300", "stop_loss": "43985",
            "targets": [{"price": "48615", "close_percent": 50}], "notes": "",
            "target_channel_ids": {-100111}}
    assert recommendation_content_hash(base) != recommendation_content_hash(
        {**base, "valid_until": "2026-12-24T09:04:00+00:00"})
    payload = WebAppSignal(asset="BTCUSDT", side="LONG", market="Futures", order_type="LIMIT",
                           entry=46300, stop_loss=43985, targets_raw="48615@50",
                           channel_ids=[-100111], valid_until="2026-12-24T09:04:00+00:00")
    assert _web_recommendation_from_payload(payload)["valid_until"] == "2026-12-24T09:04:00+00:00"


def test_activation_refused_at_validity_even_without_sweep(db_session):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    row = _db_rec(db_session)
    row.status = row.status.PENDING
    row.valid_until = datetime(2020, 1, 1, tzinfo=timezone.utc)
    db_session.commit()
    svc = LifecycleService.__new__(LifecycleService)
    svc.repo = RecommendationRepository()
    svc.notifier = MagicMock()
    svc.outbox_service = None
    svc.alert_service = None
    from contextlib import contextmanager
    import capitalguard.application.services.lifecycle_service as lifecycle_mod
    @contextmanager
    def fake_scope():
        yield db_session
    original = lifecycle_mod.session_scope
    lifecycle_mod.session_scope = fake_scope
    try:
        asyncio.run(svc.process_activation_event(row.id))
    finally:
        lifecycle_mod.session_scope = original
    db_session.expire_all()
    refreshed = db_session.get(type(row), row.id)
    assert refreshed.status.value == "CLOSED"  # expired, never activated


def test_record_shows_stored_snapshot_aden_no_fresh_read(db_session):
    from capitalguard.infrastructure.db.models import PublicationDelivery
    from capitalguard.interfaces.telegram.commands import _stored_card_snapshot
    from capitalguard.interfaces.telegram.ui_texts import build_channel_analysis_text
    row = _db_rec(db_session)
    db_session.add(PublicationDelivery(
        recommendation_id=row.id, telegram_channel_id=-100111, operation="UPDATE",
        status="SENT", idempotency_key=f"snap:{row.id}",
        payload_json={"card_snapshot": {"price": "46307", "symbol": "BTCUSDT",
                                        "market": "FUTURES", "source": "BINANCE_REST",
                                        "observed_at": "2026-12-23T09:04:00+00:00"}}))
    db_session.flush()
    quote = _stored_card_snapshot(db_session, row.id)
    assert quote is not None and str(quote.price) == "46307"
    text = build_channel_analysis_text(rec(status="ACTIVE"), observed_quote=quote)
    assert "لقطة سعر عند التحرير" in text and "12:04:00 Aden" in text
    assert "Price: Unavailable" not in text


def test_validity_telegram_field_and_draft_path():
    from capitalguard.interfaces.telegram import text_signal_handler as tsh
    value, error = tsh.validate_field_input("valid_until", "2999-12-24T09:04:00+00:00")
    assert error is None and value == "2999-12-24T09:04:00+00:00"
    assert tsh.validate_field_input("valid_until", "-") == (None, None)
    assert tsh.validate_field_input("valid_until", "2026-12-24 09:04")[1] is not None
    preview = {"asset": "BTCUSDT", "side": "LONG", "market": "Futures",
               "order_type": "LIMIT", "entry": Decimal(46300),
               "stop_loss": Decimal(43985),
               "targets": [{"price": Decimal(48615), "close_percent": 50}],
               "valid_until": value}
    assert tsh.seed_draft_from_preview(preview)["valid_until"] == value
    edited = tsh.apply_preview_value_fields(
        {**preview, "valid_until": None},
        {"valid_until": "2999-12-24T09:04:00+00:00"})
    assert edited["valid_until"] == value


def test_snapshot_latest_confirmed_same_card_only(db_session):
    from capitalguard.infrastructure.db.models import PublicationDelivery
    from capitalguard.interfaces.telegram.commands import _stored_card_snapshot
    row = _db_rec(db_session)
    snap = {"card_snapshot": {"price": "46307", "symbol": "BTCUSDT", "market": "FUTURES",
                              "source": "BINANCE_REST", "observed_at": "2026-12-23T09:04:00+00:00"}}
    db_session.add(PublicationDelivery(
        recommendation_id=row.id, telegram_channel_id=-100111, telegram_message_id=45,
        operation="UPDATE", status="SENT", idempotency_key=f"s1:{row.id}", payload_json=snap))
    db_session.flush()
    assert _stored_card_snapshot(db_session, row.id, -100111, 45) is not None
    assert _stored_card_snapshot(db_session, row.id, -100222, 45) is None  # other card/channel
    # Latest confirmed edit without snapshot: no fallback to the older one.
    db_session.add(PublicationDelivery(
        recommendation_id=row.id, telegram_channel_id=-100111, telegram_message_id=45,
        operation="UPDATE", status="SENT", idempotency_key=f"s2:{row.id}", payload_json={}))
    # A failed edit carrying a snapshot never counts.
    db_session.add(PublicationDelivery(
        recommendation_id=row.id, telegram_channel_id=-100111, telegram_message_id=45,
        operation="UPDATE", status="FAILED", idempotency_key=f"s3:{row.id}", payload_json=snap))
    db_session.flush()
    assert _stored_card_snapshot(db_session, row.id, -100111, 45) is None


def test_unlinked_closed_card_keeps_record_button():
    kb = public_channel_keyboard(7, "FixtureBot")
    labels = [b.text for row in kb.inline_keyboard for b in row]
    urls = [b.url for row in kb.inline_keyboard for b in row]
    assert any("سجل التوصية" in label for label in labels)
    assert any(url.endswith("analysis_rec_7") for url in urls)


def test_expiry_guard_stages_expired_for_plan_and_breakout_paths(db_session):
    from capitalguard.application.services.lifecycle_service import LifecycleService
    row = _db_rec(db_session)
    row.status = row.status.PENDING
    row.valid_until = datetime(2020, 1, 1, tzinfo=timezone.utc)
    db_session.flush()
    assert LifecycleService.__new__(LifecycleService)._expire_if_validity_passed(db_session, row) is True
    assert row.status.value == "CLOSED"
    # Activated before validity: never closed by the guard.
    live = _db_rec(db_session)
    live.status = live.status.ACTIVE
    live.valid_until = datetime(2020, 1, 1, tzinfo=timezone.utc)
    db_session.flush()
    assert LifecycleService.__new__(LifecycleService)._expire_if_validity_passed(db_session, live) is False
    assert live.status.value == "ACTIVE"


def test_unlinked_record_token_carries_card_identity():
    kb = public_channel_keyboard(7, "FixtureBot", channel_id=-100111, message_id=45)
    urls = [b.url for row in kb.inline_keyboard for b in row]
    assert any(url.endswith("analysis_rec_7_c100111_45") for url in urls)


def test_expiry_sweep_never_closes_activated_rec(db_session):
    from capitalguard.application.services.pending_reminder_service import expire_due_pending
    row = _db_rec(db_session)
    row.status = row.status.ACTIVE
    row.valid_until = datetime(2020, 1, 1, tzinfo=timezone.utc)
    db_session.commit()
    assert expire_due_pending(db_session, datetime(2026, 12, 23, tzinfo=timezone.utc)) == 0
    db_session.refresh(row)
    assert row.status.value == "ACTIVE"


def test_plan_expiry_reply_and_update_enqueue_in_same_transaction(db_session):
    from unittest.mock import MagicMock
    from capitalguard.domain.entry_plan import EntryPlan
    from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
    from capitalguard.infrastructure.db.models import PublicationDelivery, RecommendationEvent
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    row = _db_rec(db_session)
    row.market, row.side = "Spot", "LONG"
    row.native_order_kind = "PLAN"
    row.native_acceptance_revision = "telegram-plan:expiry-fixture"
    row.entry_plan_terms = EntryPlan.from_terms([{"price": 46307}]).as_terms()
    row.status = row.status.CLOSED
    db_session.add(RecommendationEvent(recommendation_id=row.id, event_type="EXPIRED",
                                       event_data={"valid_until": "2026-12-23T00:00:00+00:00"}))
    db_session.flush()
    notifier = MagicMock(); notifier.bot_username = "FixtureBot"
    outbox = PublicationOutboxService(RecommendationRepository(), notifier)
    reply = outbox.enqueue_operation(db_session, row.id, [-100111], "REPLY", f"expired:{row.id}",
                                     payload={"text": "x"})
    update = outbox.enqueue_operation(db_session, row.id, [-100111], "UPDATE", f"expired-card:{row.id}")
    assert len(reply) == 1 and len(update) == 1
    ops = {d.operation for d in db_session.query(PublicationDelivery)
           .filter_by(recommendation_id=row.id).all()}
    assert ops == {"REPLY", "UPDATE"}


@pytest.mark.asyncio
async def test_plan_expiry_worker_sends_reply_and_card_update(db_session, monkeypatch):
    from contextlib import contextmanager
    from unittest.mock import AsyncMock, MagicMock
    from capitalguard.domain.entry_plan import EntryPlan
    from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
    from capitalguard.infrastructure.db.models import PublishedMessage, RecommendationEvent
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    row = _db_rec(db_session)
    row.market, row.side = "Spot", "LONG"
    row.native_order_kind = "PLAN"
    row.native_acceptance_revision = "telegram-plan:expiry-worker"
    row.entry_plan_terms = EntryPlan.from_terms([{"price": 46307}]).as_terms()
    row.status = row.status.CLOSED
    db_session.add(PublishedMessage(recommendation_id=row.id, telegram_channel_id=-100111,
                                    telegram_message_id=45))
    from capitalguard.infrastructure.db.models import PublicationDelivery
    db_session.add(PublicationDelivery(
        recommendation_id=row.id, telegram_channel_id=-100111, telegram_message_id=45,
        operation="CREATE", status="SENT", idempotency_key=f"create:{row.id}", payload_json={}))
    db_session.add(RecommendationEvent(recommendation_id=row.id, event_type="EXPIRED",
                                       event_data={"valid_until": "2026-12-23T00:00:00+00:00"}))
    db_session.flush()
    repo = RecommendationRepository()
    notifier = MagicMock(); notifier.bot_username = "FixtureBot"
    notifier.post_notification_reply = AsyncMock(return_value=46)
    notifier.edit_recommendation_card_by_ids = AsyncMock(return_value=True)
    notifier.observed_trade_card_quote = MagicMock(return_value=None)
    outbox = PublicationOutboxService(repo, notifier)
    reply, = outbox.enqueue_operation(db_session, row.id, [-100111], "REPLY", f"expired:{row.id}",
                                      payload={"text": "x"})
    update, = outbox.enqueue_operation(db_session, row.id, [-100111], "UPDATE", f"expired-card:{row.id}")
    db_session.commit()
    @contextmanager
    def scope():
        yield db_session
    monkeypatch.setattr(
        'capitalguard.application.services.publication_outbox_service.session_scope', scope)
    assert (await outbox._deliver_one(reply.id, repo._to_entity(row)))['bucket'] == 'success'
    assert (await outbox._deliver_one(update.id, repo._to_entity(row)))['bucket'] == 'success'


@pytest.mark.asyncio
async def test_plan_expiry_sweep_no_autoflush_worker_sends_reply_and_update(
        db_session, monkeypatch):
    """Reviewer proof (2026-12-23): published PLAN, PENDING, production
    session settings (autoflush=False, infrastructure/db/base.py:57).
    The sweep must make EXPIRED visible to the outbox enqueue query in the
    same transaction, and the worker must then accept both rows. Fails on
    19aba504 (no flush: REPLY never enqueued), passes with the flush."""
    from contextlib import contextmanager
    from unittest.mock import AsyncMock, MagicMock
    from capitalguard.domain.entry_plan import EntryPlan
    from capitalguard.application.services.pending_reminder_service import expire_due_pending
    from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
    from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    row = _db_rec(db_session)
    row.market, row.side = "Spot", "LONG"
    row.native_order_kind = "PLAN"
    row.native_acceptance_revision = "telegram-plan:expiry-sweep-no-autoflush"
    row.entry_plan_terms = EntryPlan.from_terms([{"price": 46307}]).as_terms()
    row.status = row.status.PENDING
    row.valid_until = datetime(2020, 1, 1, tzinfo=timezone.utc)
    db_session.add(PublishedMessage(recommendation_id=row.id, telegram_channel_id=-100111,
                                    telegram_message_id=45))
    db_session.add(PublicationDelivery(
        recommendation_id=row.id, telegram_channel_id=-100111, telegram_message_id=45,
        operation="CREATE", status="SENT", idempotency_key=f"create:{row.id}",
        payload_json={}))
    db_session.commit()
    notifier = MagicMock(); notifier.bot_username = "FixtureBot"
    notifier.post_notification_reply = AsyncMock(return_value=46)
    notifier.edit_recommendation_card_by_ids = AsyncMock(return_value=True)
    notifier.observed_trade_card_quote = MagicMock(return_value=None)
    # Production session configuration from here on: no autoflush.
    db_session.autoflush = False
    assert expire_due_pending(db_session, datetime(2026, 12, 23, tzinfo=timezone.utc),
                              notifier=notifier) == 1
    db_session.autoflush = True
    deliveries = {d.operation: d for d in db_session.query(PublicationDelivery)
                  .filter_by(recommendation_id=row.id).all()
                  if d.operation in ("REPLY", "UPDATE")}
    assert set(deliveries) == {"REPLY", "UPDATE"}
    repo = RecommendationRepository()
    outbox = PublicationOutboxService(repo, notifier)
    @contextmanager
    def scope():
        yield db_session
    monkeypatch.setattr(
        'capitalguard.application.services.publication_outbox_service.session_scope', scope)
    entity = repo._to_entity(row)
    assert (await outbox._deliver_one(deliveries["REPLY"].id, entity))['bucket'] == 'success'
    assert (await outbox._deliver_one(deliveries["UPDATE"].id, entity))['bucket'] == 'success'


@pytest.mark.asyncio
async def test_plan_pending_expiry_sweep_no_autoflush_worker_sends(db_session, monkeypatch):
    """Reviewer case: PLAN published PENDING -> sweep (autoflush=False)
    -> worker accepts expiry reply and card update."""
    from contextlib import contextmanager
    from unittest.mock import AsyncMock, MagicMock
    from sqlalchemy.orm import Session
    from capitalguard.domain.entry_plan import EntryPlan
    from capitalguard.application.services.pending_reminder_service import expire_due_pending
    from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
    from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    row = _db_rec(db_session)
    row.market, row.side = "Spot", "LONG"
    row.native_order_kind = "PLAN"
    row.native_acceptance_revision = "telegram-plan:expiry-sweep"
    row.entry_plan_terms = EntryPlan.from_terms([{"price": 46307}]).as_terms()
    row.status = row.status.PENDING
    row.valid_until = datetime(2020, 1, 1, tzinfo=timezone.utc)
    db_session.add(PublishedMessage(recommendation_id=row.id, telegram_channel_id=-100111,
                                    telegram_message_id=45))
    db_session.add(PublicationDelivery(
        recommendation_id=row.id, telegram_channel_id=-100111, telegram_message_id=45,
        operation="CREATE", status="SENT", idempotency_key=f"create:{row.id}", payload_json={}))
    db_session.commit()
    notifier = MagicMock(); notifier.bot_username = "FixtureBot"
    notifier.post_notification_reply = AsyncMock(return_value=46)
    notifier.edit_recommendation_card_by_ids = AsyncMock(return_value=True)
    notifier.observed_trade_card_quote = MagicMock(return_value=None)
    sweep_session = Session(bind=db_session.get_bind(), autoflush=False)
    try:
        assert expire_due_pending(sweep_session, datetime(2026, 12, 23, tzinfo=timezone.utc),
                                  notifier=notifier) == 1
    finally:
        sweep_session.close()
    rows = (db_session.query(PublicationDelivery)
            .filter_by(recommendation_id=row.id)
            .filter(PublicationDelivery.operation.in_(("REPLY", "UPDATE"))).all())
    assert {d.operation for d in rows} == {"REPLY", "UPDATE"}
    repo = RecommendationRepository()
    outbox = PublicationOutboxService(repo, notifier)
    @contextmanager
    def scope():
        yield db_session
    monkeypatch.setattr(
        'capitalguard.application.services.publication_outbox_service.session_scope', scope)
    db_session.refresh(row)
    for delivery in rows:
        assert (await outbox._deliver_one(delivery.id, repo._to_entity(row)))['bucket'] == 'success'


def test_channel_code_allocation_skips_code_predating_counter(db_session):
    """A catalog row may predate the counter (restored/seeded data): the
    allocator must skip the taken code instead of colliding on insert.

    The precondition is derived from the current counter/catalog state
    rather than assuming an empty catalog: under pytest-randomly an
    earlier test can leave a committed CH-000001 row in the shared
    SQLite file (real session_scope commits escape the savepoint
    rollback), which made a hard-coded CH-000001 seed collide on the
    UNIQUE channel_code constraint (CI run 51836990745 on merge head
    b8ab254, same tree green on the branch head). The expected code is
    still exact: the first untaken code after the counter's next value.
    """
    from uuid import uuid4

    from sqlalchemy import select

    from capitalguard.application.services.identity_service import IdentityService
    from capitalguard.infrastructure.db.models import ChannelCatalog, ScopedIdentityCounter
    counter = db_session.execute(
        select(ScopedIdentityCounter).where(
            ScopedIdentityCounter.scope_type == "CHANNEL_CODE",
            ScopedIdentityCounter.scope_id == 0)
    ).scalar_one_or_none()
    next_value = int(counter.next_value) if counter is not None else 1
    taken_codes = {code for code in db_session.execute(
        select(ChannelCatalog.channel_code)).scalars() if code}
    taken_telegram_ids = set(db_session.execute(
        select(ChannelCatalog.telegram_channel_id)).scalars())

    def unused_telegram_id(start):
        candidate = start
        while candidate in taken_telegram_ids:
            candidate -= 1
        taken_telegram_ids.add(candidate)
        return candidate

    # Occupy exactly the code the counter would hand out first, as a row
    # predating the counter would; if it is already taken, that row is
    # the predating row and no seed is needed.
    first_code = f"CH-{next_value:06d}"
    if first_code not in taken_codes:
        db_session.add(ChannelCatalog(
            public_ref=f"CH-SEED-{uuid4().hex[:12].upper()}",
            channel_code=first_code,
            telegram_channel_id=unused_telegram_id(-100999),
            title=None, is_active=True))
        db_session.flush()
        taken_codes.add(first_code)
    expected = next_value + 1
    while f"CH-{expected:06d}" in taken_codes:
        expected += 1
    catalog = IdentityService.ensure_channel_catalog(
        db_session, unused_telegram_id(-100888))
    assert catalog.channel_code == f"CH-{expected:06d}"


def test_trailing_legacy_value_reads_as_price_distance():
    from decimal import Decimal
    from capitalguard.domain.protection_policy import describe_trailing_ar
    assert "20 (فرق سعر)" in describe_trailing_ar(Decimal("20"), "LONG", unit="legacy_guess")
    assert "0.5%" in describe_trailing_ar(Decimal("0.5"), "LONG", unit="legacy_guess")
