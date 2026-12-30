"""Outputs E: the analyst's own first face — drafts/reviews and their
individual publications with size and events, from one Core read.

Drafts are the durable TradingView intake rows awaiting the analyst's
review (the only durable draft store; in-conversation drafts stay in
the bot and are never invented here). Publications are the analyst's
own recommendations, each with its remaining size and its latest
recorded events. No follower trade or aggregate ever appears here.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import select

from capitalguard.application.display_presentation import (
    OWNER_ONLY_EVENT_TYPES, arabic_event_label, face_status_label,
    is_plan_event, plan_event_clock,
)
from capitalguard.application.services.recommendation_record import _share, _targets, _utc
from capitalguard.application.services.tradingview_intake import list_pending_drafts
from capitalguard.domain.result_contract import COSTS_LABEL_AR
from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent

SCHEMA_VERSION = "analyst-workspace.1"



def _latest_event_view(event):
    data = event.event_data if isinstance(event.event_data, dict) else {}
    clock = plan_event_clock(data)
    return {"label_ar": arabic_event_label(event.event_type),
            "at": _utc(event.event_timestamp),
            "recorded_at": _utc(event.event_timestamp),
            "event_at": clock["utc"] if clock else None,
            "event_time_basis_ar": (clock["basis_ar"] if clock else
                                    "وقت الحدث غير مثبت" if is_plan_event(data) else None)}

def _num(value):
    if value is None:
        return None
    try:
        return format(Decimal(str(value)).normalize(), "f")
    except (InvalidOperation, ValueError):
        return None


def _draft_view(row):
    terms = (row.response_json or {}).get("terms") if isinstance(row.response_json, dict) else None
    terms = terms if isinstance(terms, dict) else {}
    return {
        "draft_id": row.id,
        "state_label_ar": "مسودة بانتظار مراجعتك — لا تُنشر إلا بعد معاينة واعتماد",
        "asset": terms.get("asset") or terms.get("symbol"),
        "side": str(terms.get("side") or "").upper() or None,
        "market": terms.get("market"),
        "entry": _num(terms.get("entry")),
        "stop_loss": _num(terms.get("stop_loss", terms.get("stop"))),
        "targets": _targets(terms.get("targets")),
        "created_at": _utc(row.created_at),
    }


def read_analyst_workspace(session, analyst):
    drafts = [_draft_view(row) for row in list_pending_drafts(session, analyst.id)]
    recs = session.execute(
        select(Recommendation)
        .where(Recommendation.analyst_id == analyst.id, Recommendation.is_shadow.is_(False))
        .order_by(Recommendation.created_at.desc(), Recommendation.id.desc()).limit(50)
    ).scalars().all()
    publications = []
    for rec in recs:
        events = session.execute(
            select(RecommendationEvent)
            .where(RecommendationEvent.recommendation_id == rec.id,
                   # Owner-only system events never reach the analyst
                   # (2026-12-30 08:04); excluded in the query so the
                   # latest five are the latest visible events.
                   RecommendationEvent.event_type.notin_(
                       sorted(OWNER_ONLY_EVENT_TYPES)))
            .order_by(RecommendationEvent.event_timestamp.desc(), RecommendationEvent.id.desc())
            .limit(5)
        ).scalars().all()
        status = getattr(rec.status, "value", rec.status)
        remaining = _share(rec.open_size_percent)
        publications.append({
            "public_ref": rec.public_ref,
            "asset": rec.asset,
            "side": str(rec.side).upper(),
            "market": "Spot" if str(rec.market or "").lower() == "spot" else "Futures",
            "leverage": f"{rec.leverage_x}x" if rec.leverage_x else None,
            "status_label": (f"Active · {_share(Decimal(100) - Decimal(str(rec.open_size_percent)))} Realized"
                             if status == "ACTIVE" and rec.open_size_percent is not None
                             and Decimal(str(rec.open_size_percent)) < 100
                             else face_status_label(status) or "Active"),
            "entry": _num(rec.entry),
            "stop_loss": _num(rec.stop_loss),
            "targets": _targets(rec.targets),
            "remaining": remaining,
            "published_at": _utc(rec.created_at),
            "latest_events": [_latest_event_view(e) for e in events],
            "costs_label_ar": COSTS_LABEL_AR,
        })
    return {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "timezone": "Asia/Aden",
        "timezone_label_ar": "كل الأوقات هنا بتوقيت عدن",
        "as_of": _utc(datetime.now(timezone.utc)),
        "drafts": drafts,
        "publications": publications,
    }
