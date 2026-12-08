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
    assert _bad(p) == [] and tsh.preview_blockers(p) == []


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
