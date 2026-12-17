"""Authenticated TradingView intake stages a draft, never a recommendation."""
from decimal import Decimal
import hmac
import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

from capitalguard.application.services.tradingview_intake import TradingViewDraftError, stage_draft
from capitalguard.config import settings
from capitalguard.infrastructure.db.models import UserType
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.infrastructure.db.uow import session_scope

log = logging.getLogger(__name__)
TRADINGVIEW_ANALYST_TELEGRAM_ID = int(settings.TELEGRAM_ADMIN_CHAT_ID or 0)


# TradingView's documented Pine Script alert body envelope, measured on wire bytes.
TV_MAX_BODY_BYTES = 40_960


def _require_tradingview_secret(request: Request) -> None:
    configured_secret = settings.TV_WEBHOOK_SECRET
    incoming = request.headers.get('X-TV-Secret')
    if not configured_secret:
        raise HTTPException(status_code=503, detail='TradingView webhook is not configured')
    if not incoming or not hmac.compare_digest(incoming.encode(), configured_secret.encode()):
        raise HTTPException(status_code=401, detail='Invalid TradingView secret')


class TradingViewIngressRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def receive_bounded(request: Request):
            _require_tradingview_secret(request)
            byte_count = 0

            async def receive():
                nonlocal byte_count
                event = await request.receive()
                if event['type'] == 'http.request':
                    byte_count += len(event.get('body', b''))
                    if byte_count > TV_MAX_BODY_BYTES:
                        raise HTTPException(status_code=413, detail='TradingView request exceeds 40960 bytes')
                return event

            return await handler(Request(request.scope, receive=receive))

        return receive_bounded


router = APIRouter(prefix='/webhook', tags=['Webhooks'], route_class=TradingViewIngressRoute)


class TVSignal(BaseModel):
    symbol: str
    side: str
    entry: Decimal
    stop_loss: Decimal = Field(alias='sl')
    targets: list[Decimal]
    market: str | None = 'Futures'
    notes: str | None = 'Signal from TradingView'
    order_type: str = 'LIMIT'
    event_id: str | None = Field(default=None, min_length=1, max_length=128)


@router.post('/tradingview')
async def tradingview_webhook(payload: TVSignal, request: Request):
    _require_tradingview_secret(request)
    order_type = payload.order_type.strip().upper()
    if order_type not in {'LIMIT', 'STOP_MARKET'}:
        raise HTTPException(status_code=400, detail='TradingView drafts require an explicit LIMIT or STOP_MARKET entry')
    symbol = payload.symbol.strip().upper()
    if not symbol:
        raise HTTPException(status_code=400, detail='TradingView symbol is required')
    if not payload.targets:
        raise HTTPException(status_code=400, detail='At least one target is required')
    values = (payload.entry, payload.stop_loss, *payload.targets)
    if any(not value.is_finite() or value <= 0 for value in values):
        raise HTTPException(status_code=400, detail='Draft prices must be positive and finite')
    market = {'SPOT': 'Spot', 'FUTURES': 'Futures'}.get((payload.market or 'Futures').strip().upper())
    side = payload.side.strip().upper()
    if market is None or side not in {'LONG', 'SHORT'} or (market == 'Spot' and side != 'LONG'):
        raise HTTPException(status_code=400, detail='Unsupported draft market or side')
    terms = {
        'asset': symbol, 'side': side, 'market': market, 'order_type': order_type,
        'entry': str(payload.entry), 'stop_loss': str(payload.stop_loss), 'notes': payload.notes,
        'targets': [{'price': str(price), 'close_percent': 100 if i == len(payload.targets) - 1 else 0}
                    for i, price in enumerate(payload.targets)],
    }
    try:
        with session_scope() as session:
            analyst = UserRepository(session).find_by_telegram_id(TRADINGVIEW_ANALYST_TELEGRAM_ID)
            if not analyst or not analyst.is_active or analyst.user_type != UserType.ANALYST:
                raise HTTPException(status_code=503, detail='TradingView analyst not available')
            ref, status = stage_draft(session, analyst.id, terms, event_id=payload.event_id)
    except TradingViewDraftError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        log.error('TradingView draft intake failed (%s)', type(exc).__name__)
        raise HTTPException(status_code=500, detail='Unable to stage TradingView draft.') from None
    return {'ok': True, 'draft_ref': ref, 'status': status}
