"""No-account JSON evidence files. Grants are checked on every request."""
from functools import partial

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from capitalguard.application.services.public_evidence_file import PublicFileTooLarge, public_evidence_file
from capitalguard.config import settings
from capitalguard.infrastructure.db.uow import independent_read_session
from capitalguard.interfaces.api.workspace_worker import WorkspaceReadBusy, run_historical_outcome_db_read

router = APIRouter(prefix='/api/public/evidence', tags=['Public evidence'])
_HEADERS = {'Cache-Control': 'no-store', 'X-Robots-Tag': 'noindex', 'X-Content-Type-Options': 'nosniff'}


def _handle(analyst_code, channel_code=None):
    try:
        approved = settings.PUBLIC_EVIDENCE_FILE_APPROVALS
        if analyst_code not in approved or (channel_code is not None and channel_code not in approved[analyst_code]):
            return JSONResponse({'detail': 'NOT_FOUND'}, status_code=404, headers=_HEADERS)
        with independent_read_session() as session:
            result = public_evidence_file(session, analyst_code=analyst_code, channel_code=channel_code, approved=approved)
    except PublicFileTooLarge:
        return JSONResponse({'detail': 'COMPLETE_SCOPE_UNAVAILABLE'}, status_code=503, headers=_HEADERS)
    if result is None:
        return JSONResponse({'detail': 'NOT_FOUND'}, status_code=404, headers=_HEADERS)
    return JSONResponse(result, headers=_HEADERS)


@router.get('/analysts/{analyst_code}')
@router.get('/analysts/{analyst_code}/channels/{channel_code}')
async def get_file(request: Request, analyst_code: str, channel_code: str | None = None):
    try:
        return await run_historical_outcome_db_read(request, partial(_handle, analyst_code, channel_code))
    except WorkspaceReadBusy:
        return JSONResponse({'detail': 'BUSY'}, status_code=503, headers=_HEADERS)
