"""Owner-only recent closed rows and their existing Core measurement bases."""
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import noload, selectinload

from capitalguard.application.services.summary_contract import analyst_record_scope, summarize_records
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum, UserTrade, UserTradeStatusEnum
from capitalguard.infrastructure.db.performance_repository import PerformanceRepository, personal_performance_population

ARCHIVE_SCHEMA = "closed-results-archive.1"
ARCHIVE_LIMIT = 40


class ArchiveUnavailable(ValueError):
    """No reliable archive may be returned from this read."""


def _utc(value):
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()


def _public_ref(value):
    return value if (isinstance(value, str) and 0 < len(value) <= 40 and value.strip() == value
                     and not any(ord(c) < 32 or ord(c) == 127 for c in value)) else None


def _page(session, query, model):
    candidates = list(session.scalars(query.order_by(None).order_by(
        model.closed_at.desc().nulls_last(), model.id.desc(),
    ).limit(ARCHIVE_LIMIT + 1)))
    return candidates[:ARCHIVE_LIMIT], len(candidates) > ARCHIVE_LIMIT


def _stored_fields(*, value, basis, reason):
    if value is not None and (not isinstance(value, Decimal) or not value.is_finite()):
        raise ArchiveUnavailable("Unusable measured value")
    coverage = ("NO_RESULT" if value is None else "WEIGHTED_COMPLETE" if basis == "WEIGHTED_EXITS"
                else "EXITS_INCOMPLETE" if basis == "EXITS_INCOMPLETE" else
                "LAST_EXIT_ONLY" if basis == "LEGACY_LAST_EXIT" else "UNCONFIRMED")
    return {"value": format(value, "f") if value is not None else None,
            "basis": basis, "coverage": coverage, "reason": reason}


def personal_stored_closed_result(record):
    value = record.pnl_percentage if record.activated_at is not None else None
    basis = record.pnl_basis or ("LEGACY_LAST_EXIT" if value is not None else None)
    reason = None if value is not None else "NOT_ACTIVATED" if record.activated_at is None else "NO_RECORDED_RESULT"
    return _stored_fields(value=value, basis=basis, reason=reason)


def _row(record, *, result, personal):
    ref = _public_ref(record.public_ref)
    return {
        "public_ref": ref,
        "detail_ref": ref if personal else None,
        "asset": record.asset, "market": record.market,
        "closed_at": _utc(record.closed_at), **result,
    }


def _scope(kind, rows, *, more, denominator, basis_mix):
    if denominator != sum(row["value"] is not None for row in rows):
        raise ArchiveUnavailable("Row and sample mismatch")
    return {
        "scope": kind, "unit": "PRICE_RETURN_PCT", "closed_count": len(rows),
        "has_more": more, "denominator": denominator, "basis_mix": basis_mix, "items": rows,
    }


def _personal(session, actor):
    query = select(UserTrade).where(personal_performance_population(actor.id),
        UserTrade.status == UserTradeStatusEnum.CLOSED).options(noload(UserTrade.events))
    records, more = _page(session, query, UserTrade)
    measured = PerformanceRepository(session).get_activated_portfolio_summary(
        actor.id, closed_record_ids=[row.id for row in records],
    )
    if measured.get("error"):
        raise ArchiveUnavailable("Personal measurement unavailable")
    rows = [_row(row, result=personal_stored_closed_result(row), personal=True) for row in records]
    return _scope("PERSONAL_CLOSED_TRADES", rows, more=more, denominator=measured["total_trades"], basis_mix={
        "WEIGHTED_EXITS": int(measured["weighted_trades"]),
        "LEGACY_LAST_EXIT": int(measured["legacy_trades"]),
        "EXITS_INCOMPLETE": int(measured["incomplete_trades"]),
    })


def _analyst(session, actor):
    query, scope = analyst_record_scope(actor.id)
    records, more = _page(session, query.where(Recommendation.status == RecommendationStatusEnum.CLOSED)
                          .options(selectinload(Recommendation.events)), Recommendation)
    results: list = []
    measured = summarize_records(records, scope=scope, result_rows=results)["outcome"]["measurable"]
    rows = [_row(row, result=_stored_fields(value=value, basis=basis, reason=reason), personal=False)
            for row, (_, value, basis, reason) in zip(records, results, strict=True)]
    return _scope("OWN_ANALYST_CLOSED_RECOMMENDATIONS", rows, more=more, denominator=measured["count"],
                  basis_mix=measured["basis_mix"])


def read_closed_results_archive(session, actor):
    scopes = [_personal(session, actor)]
    if actor.user_type == UserType.ANALYST:
        scopes.append(_analyst(session, actor))
    return {"ok": True, "schema_version": ARCHIVE_SCHEMA, "as_of": _utc(datetime.now(timezone.utc)),
            "coverage": {"order": "CLOSED_DESC_UNTIMED_LAST", "limit_per_scope": ARCHIVE_LIMIT}, "reports": scopes}
