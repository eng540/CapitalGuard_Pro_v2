"""Backlog: parser leverage wiring into outcome reconciliation; CANCELLED status icon."""
from decimal import Decimal as D
from types import SimpleNamespace

from capitalguard.application.services.historical_parser_service import HistoricalParserService
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.infrastructure.db.repository import ParsingRepository
from capitalguard.interfaces.telegram.keyboards import StatusDeterminer, StatusIcons


def _parse(text):
    return HistoricalParserService(ParsingService(ParsingRepository)).parse(text)


def test_stated_leverage_wires_into_outcome_reconciliation():
    text = (
        "BTCUSDT LONG 2x\n"
        "ENTRY: 100\n"
        "STOP: 95\n"
        "TP1: 110\n"
        "EXIT: 110\n"
        "PNL: +20%\n"
    )
    result = _parse(text)
    # 100 -> 110 is +10%; with the stated 2x the reported +20% matches.
    fo = result.data["financial_outcome"]
    assert fo is not None and fo["status"] == "MATCH" and fo["derived_pnl_pct"] == "20.0"


def test_without_stated_leverage_same_move_is_mismatch():
    text = (
        "BTCUSDT LONG\n"
        "ENTRY: 100\n"
        "STOP: 95\n"
        "TP1: 110\n"
        "EXIT: 110\n"
        "PNL: +20%\n"
    )
    result = _parse(text)
    fo = result.data["financial_outcome"]
    assert fo is not None and fo["status"] == "MISMATCH"


def test_cancelled_trade_has_its_own_icon():
    item = SimpleNamespace(is_user_trade=True, orm_status_value="CANCELLED")
    assert StatusDeterminer.determine_icon(item) == StatusIcons.CANCELLED == "🚫"


def test_closed_icon_unchanged():
    item = SimpleNamespace(is_user_trade=True, orm_status_value="CLOSED")
    assert StatusDeterminer.determine_icon(item) == StatusIcons.CLOSED


def _pnl_text(headline, extra=""):
    return (headline + "\nENTRY: 100\nSTOP: 95\nTP1: 110\nEXIT: 110\nPNL: +20%\n" + extra)


def test_unrelated_nx_elsewhere_is_not_leverage():
    # "2x" on a later volume line must not be read as leverage: +10% move vs +20% reported.
    result = _parse(_pnl_text("BTCUSDT LONG", "volume up 2x today"))
    assert result.data["financial_outcome"]["status"] == "MISMATCH"


def test_zero_leverage_means_unleveraged():
    result = _parse(_pnl_text("BTCUSDT LONG 0x"))
    assert result.data["financial_outcome"]["status"] == "MISMATCH"


def test_keyword_anchored_leverage_anywhere_counts():
    result = _parse(_pnl_text("BTCUSDT LONG", "leverage: 2x"))
    fo = result.data["financial_outcome"]
    assert fo["status"] == "MATCH" and fo["derived_pnl_pct"] == "20.0"


def test_cancelled_recommendation_shows_cancelled_icon():
    item = SimpleNamespace(is_user_trade=False, status=SimpleNamespace(value="CLOSED"),
                           events=[SimpleNamespace(event_type="PENDING_CANCELLED")])
    assert StatusDeterminer.determine_icon(item) == StatusIcons.CANCELLED


def test_normally_closed_recommendation_keeps_closed_icon():
    item = SimpleNamespace(is_user_trade=False, status=SimpleNamespace(value="CLOSED"),
                           events=[SimpleNamespace(event_type="TP1_HIT")])
    assert StatusDeterminer.determine_icon(item) == StatusIcons.CLOSED


def test_header_line_risk_multiple_is_not_leverage():
    result = _parse(_pnl_text("BTCUSDT LONG risk 2x reward"))
    assert result.data["financial_outcome"]["status"] == "MISMATCH"


def test_header_leverage_next_to_side_counts_both_orders():
    for head in ("BTCUSDT LONG 2x", "BTCUSDT 2x LONG"):
        fo = _parse(_pnl_text(head)).data["financial_outcome"]
        assert fo["status"] == "MATCH" and fo["derived_pnl_pct"] == "20.0", head


def test_invalidated_before_activation_shows_cancelled_icon():
    item = SimpleNamespace(is_user_trade=False, status=SimpleNamespace(value="CLOSED"),
                           events=[SimpleNamespace(event_type="INVALIDATED")])
    assert StatusDeterminer.determine_icon(item) == StatusIcons.CANCELLED


def _lev(text):
    from capitalguard.application.services.historical_parser_service import HistoricalParserService as H
    return H._stated_leverage(H, text)


def test_bare_nx_only_counts_on_the_headline_line():
    """Waffar #500 mutation (1): without the headline restriction a bare "2x" on a later line
    would be read as leverage. Headline has no Nx here, a later line does."""
    from decimal import Decimal
    assert _lev("BTCUSDT LONG\nEntry 100\nvolume up 2x today") is None
    assert _lev("volume up 2x today\nBTCUSDT LONG 5x") == Decimal("5")


def test_zero_leverage_is_none_in_every_form():
    """Waffar #500 mutation (2): 0 must read as unleveraged (None), keyword and headline forms."""
    assert _lev("BTCUSDT LONG 0x") is None
    assert _lev("BTCUSDT LONG\nleverage: 0x") is None
    assert _lev("BTCUSDT LONG\nleverage 0") is None
