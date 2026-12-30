"""Owner-only recent closed rows and their existing Core measurement bases."""
import re
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import noload, selectinload

from capitalguard.application.display_presentation import OWNER_ONLY_EVENT_TYPES
from capitalguard.application.services.summary_contract import analyst_record_scope, summarize_records
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, RecommendationStatusEnum, UserTrade, UserTradeEvent, UserTradeStatusEnum,
)
from capitalguard.infrastructure.db.performance_repository import PerformanceRepository, personal_performance_population

ARCHIVE_SCHEMA = "closed-results-archive.1"
ARCHIVE_LIMIT = 40
EVIDENCE_SCHEMA = "closed-result-evidence.1"
EVIDENCE_EVENT_LIMIT = 40
PERSONAL_SCOPE = "PERSONAL_CLOSED_TRADES"
ANALYST_SCOPE = "OWN_ANALYST_CLOSED_RECOMMENDATIONS"
_NAMED_EVENTS = frozenset({"ACTIVATED", "TRADE_ACTIVATED", "FINAL_CLOSE", "CLOSED", "TRADE_CLOSED",
    "PARTIAL", "PARTIAL_EXIT", "MANUAL_PARTIAL_CLOSE", "MANUAL_CLOSE", "SOURCE_PARTIAL", "SOURCE_CLOSED",
    "SL_HIT", "STOP_LOSS_HIT", "SL_UPDATED", "TP_UPDATED", "ADMINISTRATIVELY_CLOSED",
    "CREATED_ACTIVE", "CREATED_PENDING",
    # Owner-only: filtered out of the query for every non-admin below,
    # so naming it here only ever reaches the owner (admin).
    "PLAN_EVIDENCE_HELD"})
_TARGET_EVENT = re.compile(r"TP[1-9][0-9]?_HIT")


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
    coverage = ("EXITS_INCOMPLETE" if basis == "EXITS_INCOMPLETE"
                else "NO_RESULT" if value is None else "WEIGHTED_COMPLETE" if basis == "WEIGHTED_EXITS"
                else "LAST_EXIT_ONLY" if basis == "LEGACY_LAST_EXIT" else "UNCONFIRMED")
    return {"value": format(value, "f") if value is not None else None,
            "basis": basis, "coverage": coverage, "reason": reason}


def personal_stored_closed_result(record):
    value = record.pnl_percentage if record.activated_at is not None else None
    basis = record.pnl_basis or ("LEGACY_LAST_EXIT" if value is not None else None)
    if basis == "EXITS_INCOMPLETE":
        # F-19: no official value; last exit stays under its own field in Core.
        return _stored_fields(value=None, basis=basis, reason="EXITS_INCOMPLETE")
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
    return _scope(PERSONAL_SCOPE, rows, more=more, denominator=measured["total_trades"], basis_mix={
        "WEIGHTED_EXITS": int(measured["weighted_trades"]),
        "LEGACY_LAST_EXIT": int(measured["legacy_trades"]),
        "EXITS_INCOMPLETE": int(measured["incomplete_trades"]),
    }), records


def _analyst(session, actor):
    query, scope = analyst_record_scope(actor.id)
    records, more = _page(session, query.where(Recommendation.status == RecommendationStatusEnum.CLOSED)
                          .options(selectinload(Recommendation.events)), Recommendation)
    results: list = []
    measured = summarize_records(records, scope=scope, result_rows=results)["outcome"]["measurable"]
    rows = [_row(row, result=_stored_fields(value=value, basis=basis, reason=reason), personal=False)
            for row, (_, value, basis, reason) in zip(records, results, strict=True)]
    return _scope(ANALYST_SCOPE, rows, more=more, denominator=measured["count"],
                  basis_mix=measured["basis_mix"]), records


def read_closed_results_archive(session, actor):
    personal, _ = _personal(session, actor)
    scopes = [personal]
    if actor.user_type == UserType.ANALYST:
        analyst, _ = _analyst(session, actor)
        scopes.append(analyst)
    return {"ok": True, "schema_version": ARCHIVE_SCHEMA, "evidence_version": EVIDENCE_SCHEMA,
            "as_of": _utc(datetime.now(timezone.utc)),
            "coverage": {"order": "CLOSED_DESC_UNTIMED_LAST", "limit_per_scope": ARCHIVE_LIMIT}, "reports": scopes}


def read_closed_result_evidence(session, actor, scope, reference, *, is_admin=False):
    """Reopen one row of the same current archive population, without a new formula or an unscoped event read."""
    if _public_ref(reference) is None:
        return None
    if scope == PERSONAL_SCOPE:
        report, records = _personal(session, actor)
        event_model, foreign_key = UserTradeEvent, UserTradeEvent.user_trade_id
    elif scope == ANALYST_SCOPE and actor.user_type == UserType.ANALYST:
        report, records = _analyst(session, actor)
        event_model, foreign_key = RecommendationEvent, RecommendationEvent.recommendation_id
    else:
        return None
    matches = [(row, record.id) for row, record in zip(report["items"], records, strict=True)
               if (row["detail_ref"] if scope == PERSONAL_SCOPE else row["public_ref"]) == reference]
    if len(matches) != 1:
        return None
    row, source_id = matches[0]
    query = select(event_model.event_type, event_model.event_timestamp).where(
        foreign_key == source_id)
    if not is_admin:
        # Owner-only system events (2026-12-30 08:04) are excluded in
        # the query, before the limit and before serialization: the
        # analyst/trader never receives the event, a generic recorded
        # label, or its time, and it consumes no evidence slot. The
        # durable row stays; only the owner (admin) sees it.
        query = query.where(event_model.event_type.notin_(
            sorted(OWNER_ONLY_EVENT_TYPES)))
    events = list(session.execute(query
                  .order_by(event_model.event_timestamp.desc().nulls_last(), event_model.id.desc())
                  .limit(EVIDENCE_EVENT_LIMIT + 1)))
    return {"ok": True, "schema_version": EVIDENCE_SCHEMA, "scope": scope, "row": row,
            "as_of": _utc(datetime.now(timezone.utc)), "has_more_events": len(events) > EVIDENCE_EVENT_LIMIT,
            "events": [{"event_type": (kind if (kind in _NAMED_EVENTS or
                        (isinstance(kind, str) and _TARGET_EVENT.fullmatch(kind))) else "OTHER_RECORDED"),
                        "event_timestamp": _utc(when)} for kind, when in events[:EVIDENCE_EVENT_LIMIT]]}
