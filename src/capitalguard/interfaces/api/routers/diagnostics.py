# src/capitalguard/interfaces/api/routers/diagnostics.py
"""Authenticated, read-only monitoring diagnostics (service-key protected; not on the public /ready)."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from capitalguard.infrastructure.db.uow import session_scope
from capitalguard.infrastructure.db.models import Recommendation
from capitalguard.interfaces.api.routers.webapp import require_core_service_key

router = APIRouter(prefix="/internal", tags=["internal"])


@router.get("/alert-diagnostics", dependencies=[Depends(require_core_service_key)])
def alert_diagnostics(request: Request, ref: Optional[str] = None):
    """Aggregates, plus the cached trigger and symbol-worker state of ONE recommendation when ref (its public_ref)
    is given. No other recommendation is ever returned, and nothing is written."""
    services = getattr(request.app.state, "services", None) or {}
    alert_service = services.get("alert_service")
    if alert_service is None:
        raise HTTPException(status_code=503, detail="Alert service unavailable")
    rec_id = None
    if ref:
        with session_scope() as session:
            row = session.query(Recommendation.id).filter(Recommendation.public_ref == ref.strip()).first()
            rec_id = row[0] if row else -1
    return alert_service.diagnostics(rec_id)
