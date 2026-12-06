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
