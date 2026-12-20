"""Read-only projection of recorded evidence for one ordinary personal trade."""
from collections import Counter
from datetime import timezone
from decimal import Decimal, InvalidOperation
import re

from sqlalchemy import select

from capitalguard.application.services.closed_results_archive import ArchiveUnavailable, personal_stored_closed_result
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum
from capitalguard.infrastructure.db.performance_repository import personal_performance_population

_TARGET_HIT = re.compile(r"TP([1-9][0-9]?)_HIT")
_NUMBER = re.compile(r"-?[0-9]{1,24}(?:\.[0-9]{1,20})?")
_LATER_REAL_EXIT = {"MANUAL_PARTIAL_CLOSE": "MANUAL", "MANUAL_CLOSE": "MANUAL", "SL_HIT": "AUTO"}


def _number(value):
    if type(value) not in (str, int, float, Decimal) or not _NUMBER.fullmatch(str(value)):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _time(event):
    at = event.event_timestamp
    return (at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)) if at is not None else None


def _data(event):
    return event.event_data if isinstance(event.event_data, dict) else {}


def _trade_events(trade):
    # DB ordering tie-breaks are internal only. Historical prices and shares are not recomputed.
    return sorted((event for event in trade.events if event.id is not None and _time(event) is not None),
                  key=lambda event: (_time(event), event.id))


def _manual_partial(events):
    event = next((entry for entry in reversed(events) if entry.event_type == "MANUAL_PARTIAL_CLOSE"), None)
    if event is None:
        return None
    data = _data(event)
    share, price, value = (_number(data.get(field)) for field in ("amount", "price", "pnl"))
    if data.get("mode") != "MANUAL" or share is None or not 0 < share < 100 or price is None or price <= 0 or value is None:
        return None
    return {"share_pct": format(share, "f"), "value": format(value, "f"), "time": _time(event).isoformat()}


def _target_exits(trade, events):
    candidates = [(event, int(match[1])) for event in events if (match := _TARGET_HIT.fullmatch(event.event_type))]
    hits = Counter(target for _, target in candidates)
    last_real_exit = next((event for event in reversed(events) if event.event_type in _LATER_REAL_EXIT
                           and _data(event).get("mode") == _LATER_REAL_EXIT[event.event_type]
                           and (price := _number(_data(event).get("price"))) is not None and price > 0), None)
    remaining = _number(trade.open_size_percent)
    remains_open = trade.status == UserTradeStatusEnum.ACTIVATED and remaining is not None and 0 < remaining <= 100
    result = []
    for event, target in candidates:
        data = _data(event)
        share, price = (_number(data.get(field)) for field in ("amount", "price"))
        # In the ordinary AUTO writer a nonterminal target records the same amount applied
        # to this row. A terminal target may close a different remainder; its "amount" alone
        # is not proof. A later eligible exit on this trade proves the earlier hit was not final.
        later_exit = last_real_exit is not None and last_real_exit.id > event.id and _time(last_real_exit) >= _time(event)
        if (hits[target] == 1 and data.get("mode") == "AUTO" and share is not None and 0 < share < 100
                and price is not None and price > 0 and (remains_open or later_exit)):
            result.append({"target_number": target, "share_pct": format(share, "f"), "time": _time(event).isoformat()})
    return result


def recorded_trade_chart_result(session, *, owner_id: int, trade):
    if trade.status not in (UserTradeStatusEnum.ACTIVATED, UserTradeStatusEnum.CLOSED) or session.scalar(
        select(UserTrade.id).where(UserTrade.id == trade.id, personal_performance_population(owner_id))
    ) is None:
        return None
    events = _trade_events(trade) if trade.activated_at is not None else []
    try:
        closed = personal_stored_closed_result(trade) if trade.status == UserTradeStatusEnum.CLOSED else None
    except ArchiveUnavailable:
        closed = None  # An invalid optional result cannot substitute a number or hide the existing chart.
    return {"closed": closed, "partial_exit": _manual_partial(events), "target_exits": _target_exits(trade, events)}
