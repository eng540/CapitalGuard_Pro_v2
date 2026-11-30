# src/capitalguard/interfaces/api/routers/diagnostics.py
"""Authenticated, read-only monitoring diagnostics (service-key protected; not on the public /ready)."""
import hmac
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from capitalguard.config import settings
from capitalguard.infrastructure.db.uow import session_scope
from capitalguard.infrastructure.db.models import Recommendation

router = APIRouter(prefix="/internal", tags=["internal"])

_MIN_DIAG_KEY_LEN = 32
_LOOPBACK = {"127.0.0.1", "::1"}
# Any proxy/forwarding header means the request did not come from a local in-container caller.
_FORWARDING_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port", "x-real-ip", "forwarded")


def require_alert_diag_access(request: Request, authorization: str | None = Header(default=None)) -> None:
    """Diagnostics-only guard. Fails closed. Separate from API_KEY (which guards the webapp routes) on purpose.

    1. ALERT_DIAG_KEY must be configured and strong (>= 32 chars), else 503.
    2. Defense in depth: the TCP peer must be loopback and no forwarding header may be present (so a forged
       X-Forwarded-For can never pass, whatever the proxy-trust setting), else 403.
    3. Bearer token compared in constant time, 401 when absent, 403 when wrong.
    """
    configured = settings.ALERT_DIAG_KEY
    if not configured or len(configured) < _MIN_DIAG_KEY_LEN:
        raise HTTPException(status_code=503, detail="Diagnostics credential is not configured")
    peer = request.client.host if request.client else None
    if peer not in _LOOPBACK or any(h in request.headers for h in _FORWARDING_HEADERS):
        raise HTTPException(status_code=403, detail="Diagnostics are available only from inside the service")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Diagnostics authorization required")
    supplied = authorization.removeprefix("Bearer ").strip()
    if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), configured.encode("utf-8")):
        raise HTTPException(status_code=403, detail="Diagnostics authorization rejected")


@router.get("/alert-diagnostics", dependencies=[Depends(require_alert_diag_access)])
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
