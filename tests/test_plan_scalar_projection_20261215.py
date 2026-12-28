"""Unentitled scalar lists/aggregates exclude PLAN before limit and grouping."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import JSON, null, select

from capitalguard.application.services.analyst_comparison_service import AnalystComparisonService
from capitalguard.application.services.analyst_discovery_service import AnalystDiscoveryService
from capitalguard.infrastructure.db.plan_projection import is_scalar_recommendation_projection, scalar_recommendation_projection
from tests.test_recommendation_entry_plan_lifecycle_20261215 import plan_pg_session
from capitalguard.application.services.identity_service import IdentityService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import Recommendation, RecommendationChannelRef, RecommendationStatusEnum, UserTrade
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.api.routers import webapp


def _rec(analyst, ref, **kw):
    values = dict(analyst_id=analyst.id, public_ref=ref, asset='BTCUSDT', side='LONG', entry=100, stop_loss=90,
                  targets=[{'price': '110', 'close_percent': 100}], status=RecommendationStatusEnum.CLOSED,
                  exit_price=110, created_at=datetime.now(timezone.utc))
    return Recommendation(**(values | kw))


def _analyst(session):
    return UserRepository(session).find_or_create(telegram_id=700047, first_name='Synthetic', user_type=UserType.ANALYST)


@pytest.mark.parametrize('backend', ['db_session', 'plan_pg_session'])
def test_scalar_guard_sql_and_runtime_agree_for_evidence_and_missing_data(request, backend):
    db_session = request.getfixturevalue(backend)
    analyst = _analyst(db_session)
    cases = [
        (True, {'entry_plan_terms': null()}), (True, {'entry_plan_terms': JSON.NULL}),
        (True, {'native_order_kind': 'BREAKOUT'}), (True, {'native_order_kind': 'LIMIT'}),
        (False, {'native_order_kind': 'PLAN'}), (False, {'native_order_kind': 'UNKNOWN'}),
        (False, {'entry_plan_terms': {}}), (False, {'entry_plan_terms': []}),
        (False, {'entry_plan_terms': 'null'}), (False, {'entry_plan_terms': False}),
        (False, {'native_acceptance_revision': 'telegram-plan:synthetic'}),
        (False, {'native_price_policy': 'ENGINE_PLAN'}),
    ]
    rows = [_rec(analyst, f'SYNTHETIC-{i}', **kw) for i, (_, kw) in enumerate(cases)]
    db_session.add_all(rows)
    db_session.flush()
    db_session.expire_all()
    included = set(db_session.execute(select(Recommendation.public_ref).where(scalar_recommendation_projection())).scalars())
    for row, (allowed, _) in zip(rows, cases):
        assert (row.public_ref in included) is allowed
        assert is_scalar_recommendation_projection(row) is allowed


@pytest.mark.asyncio
async def test_public_listing_excludes_plan_before_top_200_and_asset_selection(db_session, monkeypatch):
    analyst = _analyst(db_session)
    now = datetime.now(timezone.utc)
    scalar = _rec(analyst, 'SYNTH-SCALAR', created_at=now - timedelta(days=1))
    plans = [_rec(analyst, f'SYNTH-PLAN-{i:03d}', native_order_kind='PLAN', asset='SOLUSDT',
                  created_at=now, entry_plan_terms={'legs': []}) for i in range(205)]
    db_session.add_all([scalar, *plans])
    db_session.flush()
    monkeypatch.setattr(webapp, 'session_scope', lambda: nullcontext(db_session))
    monkeypatch.setattr(webapp, 'require_core_service_key', lambda _: None)
    request = NS(headers={})
    assert [x['public_ref'] for x in (await webapp.get_public_signal_discovery(request))['items']] == ['SYNTH-SCALAR']
    assert not (await webapp.get_public_signal_discovery(request, asset='SOLUSDT'))['items']


def test_private_plan_cannot_affect_rank_health_freshness_or_compare_groups(db_session):
    analyst = _analyst(db_session)
    now = datetime.now(timezone.utc)
    active = _rec(analyst, 'SYNTH-ACTIVE', status=RecommendationStatusEnum.ACTIVE)
    scalar = _rec(analyst, 'SYNTH-CLOSED', created_at=now - timedelta(days=3), closed_at=now - timedelta(days=2))
    plan_active = _rec(analyst, 'SYNTH-PLAN-ACTIVE', asset='SOLUSDT', native_order_kind='PLAN', stop_loss=10,
                       status=RecommendationStatusEnum.ACTIVE)
    malformed_closed = _rec(analyst, 'SYNTH-PLAN-MALFORMED', asset='ETHUSDT', exit_price=913, entry_plan_terms={}, closed_at=now)
    db_session.add_all([active, scalar, plan_active, malformed_closed])
    db_session.flush()
    # Producer shape (item 19): the scalar closed row records its activation and close.
    from capitalguard.infrastructure.db.models import RecommendationEvent
    scalar.activated_at = now - timedelta(days=3)
    db_session.add_all([
        RecommendationEvent(recommendation_id=scalar.id, event_type='CREATED_ACTIVE', event_data={},
                            event_timestamp=now - timedelta(days=3)),
        RecommendationEvent(recommendation_id=scalar.id, event_type='FINAL_CLOSE',
                            event_data={'reason': 'MANUAL_CLOSE', 'mode': 'MANUAL'},
                            event_timestamp=now - timedelta(days=2)),
    ])
    db_session.flush()
    actual = IdentityService.ensure_channel_catalog(db_session, -100047, 'Synthetic scalar')
    hidden = IdentityService.ensure_channel_catalog(db_session, -100048, 'Synthetic restricted')
    for row, channel in [(scalar, actual), (malformed_closed, actual), (malformed_closed, hidden)]:
        db_session.add(RecommendationChannelRef(recommendation_id=row.id, channel_catalog_id=channel.id,
                channel_sequence=IdentityService.channel_recommendation_sequence(db_session, channel.id)))
    db_session.flush()
    stats = AnalystDiscoveryService(minimum_sample_size=2).get_analyst(db_session, analyst.id, as_of=now)
    ranked = AnalystDiscoveryService(minimum_sample_size=2).find_analysts(db_session)
    compared = AnalystComparisonService(minimum_sample_size=2).compare_channels(db_session, analyst.id)
    assert stats['sample_size'] == 1 and stats['total_pnl_pct'] == Decimal('10')
    assert stats['active_recommendations'] == 1 and stats['active_assets'] == ['BTCUSDT']
    assert stats['risk_exposure_pct'] == Decimal('10') and stats['freshness_days'] == Decimal('2')
    assert stats['signal_health']['most_profitable_pairs'] == [{'asset': 'BTCUSDT', 'pnl_pct': Decimal('10')}]
    assert not any(r['analyst_id'] == analyst.id for r in ranked)
    assert [row['channel_id'] for row in compared] == [actual.id]
    assert compared[0]['sample_size'] == 1 and compared[0]['total_pnl_pct'] == Decimal('10')


def test_defensive_trader_scalar_lookup_excludes_copied_or_linked_plan(db_session):
    analyst = _analyst(db_session)
    trader = UserRepository(db_session).find_or_create(telegram_id=700049, first_name='Synthetic')
    plan = _rec(analyst, 'SYNTH-PRIVATE', native_price_policy='ENGINE_PLAN')
    db_session.add(plan)
    db_session.flush()
    base = dict(user_id=trader.id, asset='BTCUSDT', side='LONG', entry=100, stop_loss=90, targets=[])
    db_session.add_all([UserTrade(public_ref='SYNTH-OWN-SCALAR', **base),
                        UserTrade(public_ref='SYNTH-PLAN-COPY', entry_plan_terms={}, **base),
                        UserTrade(public_ref='SYNTH-PLAN-LINK', source_recommendation_id=plan.id, **base)])
    db_session.flush()
    assert webapp._find_owned_user_trade_by_public_ref(db_session, trader.id, 'SYNTH-OWN-SCALAR')
    assert webapp._find_owned_user_trade_by_public_ref(db_session, trader.id, 'SYNTH-PLAN-COPY') is None
    assert webapp._find_owned_user_trade_by_public_ref(db_session, trader.id, 'SYNTH-PLAN-LINK') is None


def test_generic_analyst_and_watch_summaries_do_not_count_unentitled_linked_plans(db_session):
    from capitalguard.application.services.analytics_service import AnalyticsService
    from capitalguard.infrastructure.db.models import UserTradeStatusEnum, WatchedChannel
    from capitalguard.infrastructure.db.performance_repository import PerformanceRepository
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    analyst = _analyst(db_session)
    trader = UserRepository(db_session).find_or_create(telegram_id=700051, first_name='Synthetic')
    source = _rec(analyst, 'SYNTH-NON-SCALAR-LINK', native_price_policy='ENGINE_PLAN')
    db_session.add_all([source, _rec(analyst, 'SYNTH-SCALAR-ANALYTICS')])
    watch = WatchedChannel(user_id=trader.id, telegram_channel_id=-100051, channel_title='Synthetic channel')
    db_session.add(watch)
    db_session.flush()
    shared = dict(user_id=trader.id, asset='BTCUSDT', side='LONG', entry=100, stop_loss=90, targets=[],
                  watched_channel_id=watch.id, status=UserTradeStatusEnum.WATCHLIST)
    db_session.add_all([UserTrade(public_ref='SYNTH-SCALAR-WATCH', tracking_kind='WATCH', **shared),
                        UserTrade(public_ref='SYNTH-DAMAGED-LINK-WATCH', tracking_kind='WATCH',
                                  source_recommendation_id=source.id, **shared),
                        UserTrade(public_ref='SYNTH-DAMAGED-PERSONAL', tracking_kind='PERSONAL',
                                  source_recommendation_id=source.id, **shared)])
    db_session.flush()
    summary = AnalyticsService(RecommendationRepository()).performance_summary_for_user(db_session, analyst.telegram_user_id)
    assert summary['total_recommendations'] == 1 and summary['aggregate_score'] == '10.00%'
    report = PerformanceRepository(db_session)
    assert report.get_trader_funnel_metrics(trader.id)['total_logged'] == 0
    assert report.get_watched_channel_evaluation(trader.id, watch.id)['total'] == 1
    assert RecommendationRepository().get_watched_channels_summary(db_session, trader.id)[0]['count'] == 0
