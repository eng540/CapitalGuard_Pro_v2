"""F-44 detection: /ready counts recommendations still shadow (unmonitored) past the activation retry window."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from capitalguard.domain.entities import RecommendationStatus, UserType
from capitalguard.infrastructure.db.models import Recommendation
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.api.main import STUCK_SHADOW_REC_MIN_AGE_SECONDS, _count_stuck_shadow_recs


def _rec(db, analyst_id, ref, *, shadow, age_s, status=RecommendationStatus.ACTIVE, now):
    r = Recommendation(
        public_ref=ref, analyst_id=analyst_id, asset="BTCUSDT", side="LONG", entry=Decimal("100"),
        stop_loss=Decimal("95"), targets=[{"price": "110", "close_percent": 100}], status=status,
        market="Futures", is_shadow=shadow,
    )
    r.created_at = now - timedelta(seconds=age_s)
    db.add(r)
    db.flush()
    return r


def test_counts_only_old_open_shadow_recommendations(db_session):
    now = datetime.now(timezone.utc)
    u = UserRepository(db_session).find_or_create(telegram_id=9100144, user_type=UserType.ANALYST, first_name="Shadow")
    old = STUCK_SHADOW_REC_MIN_AGE_SECONDS + 60
    young = STUCK_SHADOW_REC_MIN_AGE_SECONDS - 60
    assert _count_stuck_shadow_recs(db_session, now=now) == 0
    _rec(db_session, u.id, "SH-1", shadow=True, age_s=old, now=now)                                          # counted
    _rec(db_session, u.id, "SH-2", shadow=True, age_s=old, status=RecommendationStatus.PENDING, now=now)    # counted
    _rec(db_session, u.id, "SH-3", shadow=True, age_s=young, now=now)                                        # still inside the retry window
    _rec(db_session, u.id, "SH-4", shadow=False, age_s=old, now=now)                                         # monitored: healthy
    _rec(db_session, u.id, "SH-5", shadow=True, age_s=old, status=RecommendationStatus.CLOSED, now=now)     # closed: ignored
    assert _count_stuck_shadow_recs(db_session, now=now) == 2


def test_window_is_longer_than_the_activation_retry_window():
    from capitalguard.application.services.creation_service import CreationService
    assert STUCK_SHADOW_REC_MIN_AGE_SECONDS > sum(CreationService.ACTIVATION_RETRY_DELAYS) * 10


def test_ready_payload_carries_the_field_and_refresh_fills_it():
    import inspect
    from capitalguard.interfaces.api import main as m
    src = inspect.getsource(m)
    assert '"stuck_shadow_recommendations": _STUCK_CACHE.get("shadow_stuck")' in src
    assert 'cache["shadow_stuck"] = _count_stuck_shadow_recs(session)' in src
