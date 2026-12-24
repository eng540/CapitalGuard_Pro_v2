"""F-70 (card builders): analyst/Telegram-controlled text in ui_texts HTML cards is escaped."""
import asyncio
import html
import types
from datetime import datetime
from decimal import Decimal

from capitalguard.interfaces.telegram import ui_texts as ui

P = '<b>ev"il</b> & <i>'
E = html.escape(P, quote=True)


def _rec(**kw):
    base = dict(
        id=7, asset=types.SimpleNamespace(value="BTCUSDT"), side=types.SimpleNamespace(value="LONG"),
        market="Futures", live_price=101.0, entry=Decimal("100"), stop_loss=Decimal("95"),
        targets=types.SimpleNamespace(values=[{"price": "110", "close_percent": 50}]),
        status=types.SimpleNamespace(value="ACTIVE"), events=[], notes="", source_type="ANALYST_RECOMMENDATION",
        public_ref=None, display_ref=None, record_id=7)
    base.update(kw)
    return types.SimpleNamespace(**base)


def _card(rec, bot="Bot"):
    return asyncio.run(ui.build_trade_card_text(rec, bot))


def _assert_clean(text, min_escaped=1):
    assert "تعذّر عرض البطاقة" not in text, text  # the builder reached the full card, not its error fallback
    assert P not in text and "<i>ev" not in text
    assert text.count(E) >= min_escaped, text


def test_card_notes_and_identity_are_escaped_and_notes_cut_after_escaping():
    # A markup-bearing reference is not qualified at all: it is replaced by
    # «المرجع غير متاح», never rendered (escaped or otherwise).
    rec = _rec(notes=P, display_ref=P, public_ref=P)
    text = _card(rec)
    _assert_clean(text, 1)  # notes only
    assert "المرجع غير متاح" in text


def test_long_notes_are_cut_before_escaping_so_no_entity_is_split():
    rec = _rec(notes="&" * 150)
    text = _card(rec)
    line = [l for l in text.split("\n") if l.startswith("📝 ")][0]
    assert line == "📝 " + "&amp;" * 100


def test_tracked_signal_source_labels_are_escaped():
    # Unqualified source identity/codes are omitted/replaced, never rendered.
    rec = _rec(source_type="TRACKED_RECOMMENDATION", source_public_ref=P, source_analyst_code=P, channel_code=P)
    text = _card(rec)
    _assert_clean(text, 0)
    assert "التوصية المصدر" in text and "المرجع غير متاح" in text and E not in text


def test_header_symbol_side_and_links_are_escaped():
    rec = _rec(asset=types.SimpleNamespace(value=P), side=types.SimpleNamespace(value=P))
    _assert_clean(_card(rec), 1)  # symbol escaped; unknown side is named unavailable, not echoed
    text = _card(_rec(), bot="x'><script>")
    assert "<script>" not in text and "x&#x27;&gt;&lt;script&gt;" in text


def test_timeline_mode_is_escaped():
    # A mode with no approved Arabic label is omitted, never echoed raw/escaped.
    ev = types.SimpleNamespace(event_type="PARTIAL", event_timestamp=datetime(2026, 1, 1, 10, 0), event_data={"mode": P})
    text = _card(_rec(events=[ev]))
    _assert_clean(text, 0)
    assert "إغلاق جزئي" in text and E not in text


def test_review_text_asset_and_side_are_escaped():
    # Face 2k omits an invalid symbol/side entirely; raw HTML never appears.
    text = ui.build_review_text_with_price({"asset": P, "side": P, "entry": "100", "stop_loss": "95", "targets": []})
    assert P not in text


def test_portfolio_hub_user_name_is_escaped():
    sent = []

    class _Msg:
        async def reply_html(self, text, **k):
            sent.append(text)

        async def reply_text(self, text, **k):
            sent.append(text)

    class _Q:
        message = _Msg()

    upd = types.SimpleNamespace(message=_Msg(), callback_query=None, effective_message=_Msg())
    asyncio.run(ui.PortfolioViews.render_hub(upd, P, {}, 1, 1, False))
    assert sent, "render_hub did not reach a reply"
    assert all(P not in t for t in sent) and any(E in t for t in sent)
