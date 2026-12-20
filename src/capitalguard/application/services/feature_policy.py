"""Single, uncached setting per customer capability. This never grants authority."""
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from capitalguard.infrastructure.db.models.feature_policy import FeaturePolicy


class CustomerFeature(str, Enum):
    CHANNEL_AUDIT = "channel_audit"


class FeatureRestricted(Exception):
    pass


class PolicyRevisionChanged(Exception):
    pass


def _view(feature, row):
    updated = row.updated_at if row else None
    if updated and updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    return {
        "feature": feature.value, "enabled": row.enabled if row else True,
        "reason": row.reason if row else None, "revision": row.revision if row else 0,
        "updated_at": updated.isoformat() if updated else None,
    }


def read_feature_policy(session, feature: CustomerFeature):
    return _view(feature, session.get(FeaturePolicy, feature.value, populate_existing=True))


def feature_open(session, feature: CustomerFeature) -> bool:
    return read_feature_policy(session, feature)["enabled"]


def require_feature_open(session, feature: CustomerFeature):
    if not feature_open(session, feature):
        raise FeatureRestricted(feature.value)


def set_feature_policy(session, feature: CustomerFeature, *, enabled: bool, reason: str | None,
                       expected_revision: int, owner_id: int):
    reason = (reason or "").strip()
    if (enabled and reason) or (not enabled and not (1 <= len(reason) <= 240)):
        raise ValueError("A restriction needs a reason; enabling clears it")
    values = {"enabled": enabled, "reason": reason or None, "revision": expected_revision + 1,
              "updated_at": datetime.now(timezone.utc), "updated_by": owner_id}
    if expected_revision == 0:
        try:
            with session.begin_nested():
                session.add(FeaturePolicy(feature=feature.value, **values))
                session.flush()
        except IntegrityError as exc:
            if session.get(FeaturePolicy, feature.value, populate_existing=True) is None:
                raise
            raise PolicyRevisionChanged from exc
    else:
        changed = session.execute(update(FeaturePolicy).where(
            FeaturePolicy.feature == feature.value, FeaturePolicy.revision == expected_revision,
        ).values(**values)).rowcount
        if changed != 1:
            raise PolicyRevisionChanged
    return read_feature_policy(session, feature)
