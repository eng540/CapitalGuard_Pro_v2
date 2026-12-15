"""Generic scalar readers do not have entitlement to channel-specific PLAN evidence."""
from typing import Any

from sqlalchemy import JSON, and_, or_

from capitalguard.infrastructure.db.models import Recommendation, UserTrade


_SCALAR_NATIVE_KINDS = ("BREAKOUT", "LIMIT")
_PLAN_REVISION_PREFIX = "telegram-plan:"


def scalar_recommendation_projection():
    """A generic scalar projection has no exact PLAN source entitlement.

    Match before limits and aggregation. JSON null and SQL NULL are both the
    legacy empty value; any other terms (even malformed) withhold the row.
    """
    rec = Recommendation
    return and_(
        or_(rec.native_order_kind.is_(None), rec.native_order_kind.in_(_SCALAR_NATIVE_KINDS)),
        or_(rec.entry_plan_terms.is_(None), rec.entry_plan_terms == JSON.NULL),
        or_(rec.native_acceptance_revision.is_(None), ~rec.native_acceptance_revision.startswith(_PLAN_REVISION_PREFIX)),
        or_(rec.native_price_policy.is_(None), rec.native_price_policy != "ENGINE_PLAN"),
    )


def is_scalar_recommendation_projection(record: Any) -> bool:
    """Same guard for an entity already loaded by a legacy reader."""
    kind = getattr(record, "native_order_kind", None)
    revision = getattr(record, "native_acceptance_revision", None)
    return (kind in (None, *_SCALAR_NATIVE_KINDS) and getattr(record, "entry_plan_terms", None) is None
            and not (isinstance(revision, str) and revision.startswith(_PLAN_REVISION_PREFIX))
            and getattr(record, "native_price_policy", None) != "ENGINE_PLAN")


def scalar_user_trade_projection():
    """Exclude both marked copies and damaged/unmarked links to a PLAN source."""
    return ((UserTrade.entry_plan_terms.is_(None) | (UserTrade.entry_plan_terms == JSON.NULL))
            & ~UserTrade.source_recommendation.has(~scalar_recommendation_projection()))
