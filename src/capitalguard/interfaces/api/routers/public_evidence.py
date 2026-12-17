"""No-account JSON evidence files. Grants are checked on every request."""
from datetime import date, datetime, time, timedelta, timezone
from functools import partial
import re

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from capitalguard.application.services.public_evidence_file import PublicFileTooLarge, public_evidence_file
from capitalguard.config import settings
from capitalguard.infrastructure.db.uow import independent_read_session
from capitalguard.interfaces.api.workspace_worker import WorkspaceReadBusy, run_historical_outcome_db_read

router = APIRouter(prefix='/api/public/evidence', tags=['Public evidence'])
_HEADERS = {'Cache-Control': 'no-store', 'X-Robots-Tag': 'noindex', 'X-Content-Type-Options': 'nosniff'}


def _not_found():
    return JSONResponse({'detail': 'NOT_FOUND'}, status_code=404, headers=_HEADERS)


def _day_window(values):
    if not values:
        return None, None
    if len(values) != 1 or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', values[0]):
        raise ValueError('expected a single UTC day')
    start = datetime.combine(date.fromisoformat(values[0]), time.min, timezone.utc)
    end = start + timedelta(days=1)
    if end > datetime.now(timezone.utc):
        raise ValueError('UTC day has not ended')
    return start, end


def _handle(analyst_code, channel_code, start, end):
    try:
        approved = settings.PUBLIC_EVIDENCE_FILE_APPROVALS
        if analyst_code not in approved or (channel_code is not None and channel_code not in approved[analyst_code]):
            return _not_found()
        with independent_read_session() as session:
            result = public_evidence_file(session, analyst_code=analyst_code, channel_code=channel_code, approved=approved,
                                          created_from=start, created_before=end)
    except PublicFileTooLarge:
        return JSONResponse({'detail': 'COMPLETE_SCOPE_UNAVAILABLE'}, status_code=503, headers=_HEADERS)
    if result is None:
        return _not_found()
    return JSONResponse(result, headers=_HEADERS)


@router.get('/analysts/{analyst_code}')
@router.get('/analysts/{analyst_code}/channels/{channel_code}')
async def get_file(request: Request, analyst_code: str, channel_code: str | None = None):
    try:
        start, end = _day_window(request.query_params.getlist('day'))
    except (OverflowError, ValueError):
        return _not_found()
    try:
        return await run_historical_outcome_db_read(request, partial(_handle, analyst_code, channel_code, start, end))
    except WorkspaceReadBusy:
        return JSONResponse({'detail': 'BUSY'}, status_code=503, headers=_HEADERS)
