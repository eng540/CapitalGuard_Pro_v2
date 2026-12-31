"""Card display consistency (2026-12-31 reports).

BTC zone historical report: the title read the entry-price measurement
(PENDING_ORDER, no value) while the result section showed the zone
edge-order outcome (filled, closed by targets, positive R), and the
shares-not-linked warning stood although the stated shares were carried
and the result was computed from them.

ETH item-26 interfaces: the private card shows a dated observed price
with its source, the channel face carries no price, and the analysis
declared Price: Unavailable / source unrecorded whenever the latest
confirmed edit stored no snapshot (degraded feed at edit time) — the
same plan, three price stories. The analysis must fall back to the
same timed quote source the private card uses, labelled as the dated
snapshot it is.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from capitalguard.interfaces.telegram.presentation_adapter import (
    build_single_result_card,
)

SIGNAL_AT = datetime(2026, 12, 30, 7, 22, tzinfo=timezone.utc)  # 10:22 Aden


def _shares_review(*, status="COMPLETE", money_blocked=False,
                   sources=("STATED", "STATED"), shares=("50", "50")):
    return {
        "issues": [("SHARES_NOT_CARRIED", "targets")],
        "data_contract": {"shares": {
            "status": status, "money_blocked": money_blocked,
            "targets": [
                {"n": i, "share_pct": share, "share_source": source}
                for i, (share, source) in enumerate(zip(shares, sources), 1)
            ],
        }},
    }


def _btc_zone_card(review=None):
    candidate = {
        "asset": "BTCUSDT", "side": "LONG", "market": "FUTURES",
        "entry": "48500", "entry_high": "48000", "stop_loss": "47000",
        "targets": [
            {"price": "49500", "close_percent": "50"},
            {"price": "50500", "close_percent": "50"},
        ],
    }
    replay = {
        "replay_status": "PENDING_ORDER",
        "measurement": {
            "status": "PENDING_ORDER",
            "result_contract": {"availability": "PENDING", "value": None},
        },
        "zones": {
            "mode": "EDGE_ORDER", "status": "OK", "state": "CLOSED_TARGETS",
            "zone_low": "48000", "zone_high": "48500", "edge": "48500",
            "zones": [{"state": "FILLED", "fill_price": "48500",
                       "fill_time": "2026-12-30T08:00:00+00:00"}],
            "r_multiple": "1.25", "split_stated": True,
            "costs_label_ar": "قبل الرسوم والتمويل والانزلاق — لم تُحتسب",
        },
    }
    provenance = {"structured_review": _shares_review() if review is None else review}
    return build_single_result_card(
        candidate, temporal_route="HISTORICAL_CANDIDATE",
        source_timestamp=SIGNAL_AT, source_title="قناة",
        provenance=provenance, replay_result=replay).text


def test_zone_title_matches_zone_result_not_pending_measurement():
    text = _btc_zone_card()
    title = text.splitlines()[0]
    assert "بانتظار الدخول" not in title
    assert "مغلقة" in title and "الأهداف" in title
    assert "+1.25R" in text  # result section unchanged


def test_shares_warning_absent_when_stated_shares_carried_and_result_computed():
    text = _btc_zone_card()
    assert "تعذّر ربط كل حصة" not in text
    assert "50%" in text  # shares still displayed


def test_shares_warning_kept_when_source_evidence_conflicts_with_reading():
    """Reading 50/50 against source evidence 40/60 is a real conflict:
    retiring the warning on carried shares alone would hide it."""
    review = _shares_review(status="CONFLICTING", money_blocked=True,
                            sources=("CONFLICTING", "CONFLICTING"))
    text = _btc_zone_card(review)
    assert "تعذّر ربط كل حصة" in text


def test_shares_warning_kept_without_source_evidence_to_check():
    """No source-vs-reading evidence in provenance: the warning cannot be
    retired on the reading's own shares alone."""
    text = _btc_zone_card({"issues": [("SHARES_NOT_CARRIED", "targets")]})
    assert "تعذّر ربط كل حصة" in text


def test_analysis_price_falls_back_to_timed_quote_source():
    """No stored snapshot (degraded feed at edit time) must not leave the
    analysis declaring the price unavailable while the private card shows
    a dated observed price from the timed venue quote."""
    import asyncio

    from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
    from capitalguard.interfaces.telegram import commands

    quote = CardObservedQuote(
        symbol="ETHUSDT", market="Futures", source="BINANCE_REST",
        price=Decimal("1560.5"),
        observed_at=datetime.now(timezone.utc) - timedelta(seconds=2))
    rec = SimpleNamespace(
        id=26, status="ACTIVE", asset="ETHUSDT", market="Futures",
        side="LONG", entry=Decimal("1568"), stop_loss=Decimal("1558"),
        targets=[{"price": "1576", "close_percent": "50"},
                 {"price": "1582", "close_percent": "50"}],
        events=[], open_size_percent=Decimal("100"))

    from capitalguard.application.services.price_service import PriceService

    class _PriceService(PriceService):
        def __init__(self):
            pass

        async def get_timed_futures_quote(self, symbol):
            assert symbol == "ETHUSDT"
            return quote

        async def get_timed_spot_quote(self, symbol):  # pragma: no cover
            raise AssertionError("futures plan must not read the spot quote")

    context = SimpleNamespace(bot_data={"services": {"price_service": _PriceService()}})
    resolved = asyncio.run(commands._analysis_observed_quote(context, rec, None))
    assert resolved is quote

    from capitalguard.interfaces.telegram.ui_texts import (
        build_channel_analysis_text,
    )
    text = build_channel_analysis_text(rec, observed_quote=resolved)
    assert "Price: Unavailable" not in text
    assert "المصدر غير مسجل" not in text
    assert "1560.5" in text or "1,560.5" in text
