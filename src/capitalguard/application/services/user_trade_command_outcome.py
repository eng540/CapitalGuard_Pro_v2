"""Private read of an exact management receipt; a miss never authorizes a write."""
from decimal import Decimal
from math import isfinite
from typing import Literal

from sqlalchemy import select

from capitalguard.application.services.web_command_service import WebCommandService
from capitalguard.infrastructure.db.models import WebCommandAudit

TradeCommandAction = Literal['close', 'partial', 'breakeven', 'entry', 'cancel']
_COMMAND_TYPES = {
    'close': WebCommandService.CLOSE_USER_TRADE,
    'partial': WebCommandService.PARTIAL_CLOSE_USER_TRADE,
    'breakeven': WebCommandService.MOVE_USER_TRADE_STOP_TO_BREAKEVEN,
    'entry': WebCommandService.UPDATE_PENDING_USER_TRADE_ENTRY,
    'cancel': WebCommandService.CANCEL_USER_TRADE,
}
_RECEIPT_FIELDS = {
    'close': (('CLOSED',), ('close_price',)),
    'cancel': (('CANCELLED',), ()),
    'partial': (('ACTIVATED',), ('closed_percent', 'remaining_open_size_percent', 'partial_close_price')),
    'breakeven': (('ACTIVATED',), ('stop_loss',)),
    'entry': (('WATCHLIST', 'PENDING_ACTIVATION'), ('entry',)),
}


def _result(action, state, receipt=None):
    return {'state': state, 'action': action, 'receipt': receipt}


def _receipt(response, *, action, public_ref):
    if (not isinstance(response, dict) or response.get('ok') is not True
            or response.get('entity_type') != 'USER_TRADE' or response.get('public_ref') != public_ref):
        return None
    states, fields = _RECEIPT_FIELDS[action]
    if response.get('status') not in states:
        return None
    if action == 'cancel' and any(field not in response or response[field] is not None for field in ('close_price', 'pnl_percentage')):
        return None
    safe = {'status': response['status']}
    for field in fields:
        raw = response.get(field)
        if type(raw) not in (int, float) or (type(raw) is float and not isfinite(raw)):
            return None
        if field == 'remaining_open_size_percent' and not 0 < raw <= 100:
            return None
        if field == 'closed_percent' and not 0 < raw < 100:
            return None
        if field not in ('remaining_open_size_percent', 'closed_percent') and raw <= 0:
            return None
        safe[field] = raw
    return safe


def read_user_trade_command_outcome(session, *, actor_id: int, actor_telegram_id: int, trade,
                                    action: TradeCommandAction, idempotency_key: str, review_value: Decimal | None = None):
    # Fail closed even for a non-HTTP caller bypassing Pydantic validation.
    if (action in ('partial', 'entry')) != (review_value is not None):
        return _result(action, 'CONFLICT')
    row = session.scalar(select(WebCommandAudit).where(
        WebCommandAudit.idempotency_key == idempotency_key,
        WebCommandAudit.actor_user_id == actor_id,
        WebCommandAudit.target_type == 'USER_TRADE',
        WebCommandAudit.target_id == trade.id,
        WebCommandAudit.command_type.in_(_COMMAND_TYPES.values()),
    ))
    if row is None:
        return _result(action, 'UNCONFIRMED')
    if row.command_type != _COMMAND_TYPES[action]:
        return _result(action, 'CONFLICT')
    if review_value is not None:
        payload = {'public_ref': trade.public_ref}
        if action == 'partial':
            payload['close_percent'] = str(review_value)
        elif action == 'entry':
            payload['entry'] = WebCommandService._owned_entry_review_term(review_value)
        else:
            return _result(action, 'CONFLICT')
        expected = WebCommandService._fingerprint(row.command_type, actor_telegram_id, 'USER_TRADE', trade.id, payload)
        if row.request_hash != expected:
            return _result(action, 'CONFLICT')
    if row.status == 'REFUSED' and isinstance(row.response_json, dict) and row.response_json.get('ok') is False and row.response_json.get('reason') == 'COMMAND_REFUSED':
        return _result(action, 'REFUSED')
    receipt = _receipt(row.response_json, action=action, public_ref=trade.public_ref) if row.status == 'COMPLETED' else None
    return _result(action, 'CONFIRMED', receipt) if receipt is not None else _result(action, 'UNCONFIRMED')
