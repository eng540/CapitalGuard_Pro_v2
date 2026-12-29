# src/capitalguard/interfaces/api/routers/diagnostics.py
"""Authenticated, read-only monitoring diagnostics (service-key protected; not on the public /ready).

Scope decision (2026-12-29): this path is NOT dead and stays. The
public /ready names only the fixed failed_checks; the values behind
them (counts, degraded task names, symbol ages, one recommendation's
cached trigger state) live here and on /internal/ready, and the CI
release-boot check exercises /internal/ready from loopback. Removing
the guard would either lose that detail or expose it. Setup is
documented in docs/READINESS_DIAGNOSTICS.md: a dedicated >=32-char
random ALERT_DIAG_KEY in the host secret store only, never reused
from API_KEY, never committed; unset/short fails closed with 503 and
does not affect public readiness.
"""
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


def diagnostics_credential_state() -> str:
    """Coarse configured-state only: "configured" | "unset" | "too_short".

    Never returns or logs any part of the value."""
    configured = settings.ALERT_DIAG_KEY
    if not configured:
        return "unset"
    if len(configured) < _MIN_DIAG_KEY_LEN:
        return "too_short"
    return "configured"


def require_alert_diag_access(request: Request, authorization: str | None = Header(default=None)) -> None:
    """Diagnostics-only guard. Fails closed. Separate from API_KEY (which guards the webapp routes) on purpose.

    1. ALERT_DIAG_KEY must be configured and strong (>= 32 chars), else 503.
    2. Defense in depth: the TCP peer must be loopback and no forwarding header may be present (so a forged
       X-Forwarded-For can never pass, whatever the proxy-trust setting), else 403.
    3. Bearer token compared in constant time, 401 when absent, 403 when wrong.
    """
    configured = settings.ALERT_DIAG_KEY
    state = diagnostics_credential_state()
    if state == "unset":
        raise HTTPException(status_code=503, detail="Diagnostics credential is not configured")
    if state == "too_short":
        raise HTTPException(
            status_code=503,
            detail=f"Diagnostics credential is configured but too short (minimum {_MIN_DIAG_KEY_LEN} characters)")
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
