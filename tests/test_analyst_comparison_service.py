from decimal import Decimal

from capitalguard.application.services.analyst_comparison_service import AnalystComparisonService
from capitalguard.application.services.identity_service import IdentityService
from capitalguard.domain.entities import ExitStrategy, OrderType, RecommendationStatus, UserType
from capitalguard.infrastructure.db.models import (
    AnalystProfile,
    Recommendation,
    RecommendationChannelRef,
)
from capitalguard.infrastructure.db.repository import ChannelRepository, UserRepository


def _closed_rec(analyst_id, entry, exit_price):
    return Recommendation(
        analyst_id=analyst_id,
        asset="BTCUSDT",
        side="LONG",
        entry=entry,
        stop_loss=Decimal("90"),
        targets=[{"price": "120", "close_percent": 100}],
        status=RecommendationStatus.CLOSED,
        order_type=OrderType.MARKET,
        exit_strategy=ExitStrategy.CLOSE_AT_FINAL_TP,
        exit_price=exit_price,
        is_shadow=False,
    )


def test_compare_channels_keeps_channel_local_outcomes_separate(db_session):
    analyst = UserRepository(db_session).find_or_create(
        telegram_id=5101,
        user_type=UserType.ANALYST,
        first_name="Channel Analyst",
    )
    db_session.add(AnalystProfile(user_id=analyst.id, public_name="Channel Analyst", is_public=True))
    channel_one = IdentityService.ensure_channel_catalog(db_session, -1007001, "Alpha")
    channel_two = IdentityService.ensure_channel_catalog(db_session, -1007002, "Beta")

    first = _closed_rec(analyst.id, 100, 110)
    second = _closed_rec(analyst.id, 100, 90)
    db_session.add_all([first, second])
    db_session.flush()
    db_session.add_all([
        RecommendationChannelRef(
            recommendation_id=first.id,
            channel_catalog_id=channel_one.id,
            channel_sequence=IdentityService.channel_recommendation_sequence(db_session, channel_one.id),
        ),
        RecommendationChannelRef(
            recommendation_id=first.id,
            channel_catalog_id=channel_two.id,
            channel_sequence=IdentityService.channel_recommendation_sequence(db_session, channel_two.id),
        ),
        RecommendationChannelRef(
            recommendation_id=second.id,
            channel_catalog_id=channel_one.id,
            channel_sequence=IdentityService.channel_recommendation_sequence(db_session, channel_one.id),
        ),
    ])
    db_session.flush()

    rows = AnalystComparisonService(minimum_sample_size=2).compare_channels(db_session, analyst.id)
    by_code = {row["channel_code"]: row for row in rows}

    assert by_code[channel_one.channel_code]["sample_size"] == 2
    assert by_code[channel_one.channel_code]["win_rate_pct"] == Decimal("50")
    assert by_code[channel_two.channel_code]["sample_size"] == 1
    assert by_code[channel_two.channel_code]["eligible_for_comparison"] is False


def test_mixed_catalog_only_ranks_legacy_and_valid_native_returns(db_session):
    from capitalguard.application.services.analyst_discovery_service import AnalystDiscoveryService
    from capitalguard.infrastructure.db.models import RecommendationEvent
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    from capitalguard.interfaces.telegram.ui_texts import calculate_real_pnl

    analyst = UserRepository(db_session).find_or_create(
        telegram_id=5102, user_type=UserType.ANALYST, first_name='Mixed Analyst',
    )
    db_session.add(AnalystProfile(user_id=analyst.id, public_name='Mixed Analyst', is_public=True))
    channel = IdentityService.ensure_channel_catalog(db_session, -1007003, 'Mixed')
    valid = dict(mode='NATIVE_BREAKOUT', revision='r1', result_basis='WEIGHTED_EXITS', weighted_price_return_pct='0.5')
    bad = [[], ['unexpected'], 'text', True, 42, None,
           dict(valid, weighted_price_return_pct='1e309'), dict(valid, weighted_price_return_pct='-1e999999999'),
           dict(valid, weighted_price_return_pct='NaN'), dict(valid, weighted_price_return_pct='Infinity'),
           dict(valid, weighted_price_return_pct=0.5), dict(valid, weighted_price_return_pct='1e-400'),
           dict(valid, weighted_price_return_pct='-1e-400'), dict(valid, weighted_price_return_pct='0.00001')]
    pairs = [(False, None), (True, valid)] + [(True, payload) for payload in bad]
    records = []
    for is_native, payload in pairs:
        rec = _closed_rec(analyst.id, 100, 90 if is_native else 110)
        if is_native:
            rec.native_order_kind = 'BREAKOUT'
            rec.native_acceptance_revision = 'r1'
        db_session.add(rec)
        db_session.flush()
        records.append(rec.id)
        db_session.add(RecommendationChannelRef(
            recommendation_id=rec.id, channel_catalog_id=channel.id,
            channel_sequence=IdentityService.channel_recommendation_sequence(db_session, channel.id),
        ))
        # Producer shape (item 19): activation is recorded, and a legacy close carries
        # FINAL_CLOSE with its reason; the native payload event is that same FINAL_CLOSE.
        from datetime import datetime, timezone
        rec.activated_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
        db_session.add(RecommendationEvent(recommendation_id=rec.id, event_type='CREATED_ACTIVE', event_data={}))
        if is_native:
            db_session.add(RecommendationEvent(recommendation_id=rec.id, event_type='FINAL_CLOSE', event_data=payload))
        else:
            db_session.add(RecommendationEvent(recommendation_id=rec.id, event_type='FINAL_CLOSE',
                                               event_data={'reason': 'MANUAL_CLOSE', 'mode': 'MANUAL'}))
    db_session.flush()
    db_session.expire_all()
    comparison = AnalystComparisonService(minimum_sample_size=3).compare_channels(db_session, analyst.id)
    assert comparison[0]['sample_size'] == 2 and comparison[0]['total_pnl_pct'] == Decimal('10.5')
    assert not comparison[0]['eligible_for_comparison']
    discovery = AnalystDiscoveryService(minimum_sample_size=3).get_analyst(db_session, analyst.id)
    assert discovery['sample_size'] == 2 and discovery['total_pnl_pct'] == Decimal('10.5')
    assert discovery['signal_health']['most_profitable_pairs'] == [{'asset': 'BTCUSDT', 'pnl_pct': Decimal('10.5')}]
    assert not discovery['eligible_for_ranking']
    repo = RecommendationRepository()
    from capitalguard.application.services.analytics_service import AnalyticsService
    from datetime import datetime, timezone
    for rid in records:
        repo.get(db_session, rid).closed_at = datetime(2026, 12, 13, tzinfo=timezone.utc)
    db_session.flush()
    analytics = AnalyticsService(repo)
    assert analytics.win_rate_for_user(db_session, 5102) == 100.0
    assert analytics.performance_summary_for_user(db_session, 5102)['aggregate_score'] == '10.50%'
    curve = analytics.pnl_curve_for_user(db_session, 5102)
    assert len(curve) == 2 and curve[-1][1] == 10.5
    for rid, expected in zip(records[1:], [0.5] + [None] * len(bad)):
        assert calculate_real_pnl(repo._to_entity(repo.get(db_session, rid)))['total_pnl'] == expected
