"""Synthetic proofs for the owner's ordered weighted-entry policy; no live conclusions."""
from tests.reviewed_creation_fixture import persist_reviewed_fixture
from dataclasses import replace
from decimal import Decimal

import pytest

from capitalguard.application.services.position_returns import position_result
from capitalguard.domain.entry_plan import EntryPlan, EntryPlanEffect as Effect, FinalCandle, ordered_entry_plan

D = Decimal
PLAN = EntryPlan.from_terms([{'price': '100', 'weight': '50'}, {'price': '95', 'weight': '50'}])
FIRST = Effect('venue-fill-a', 1, 'FILL', D(100), leg=0)
SECOND = Effect('venue-fill-b', 2, 'FILL', D(95), leg=1)
TARGET = Effect('venue-target', 3, 'TARGET', D(110), target=1, close_share=D(50))
STOP = Effect('venue-stop', 4, 'STOP', D(80))


def test_first_target_cancels_unfilled_leg_and_uses_only_activated_quantity():
    state = ordered_entry_plan(PLAN, (FIRST, TARGET))
    assert state.cancelled == (1,) and state.funded_share == 50
    assert state.entry_basis == 100 and state.remaining_planned_share == 25
    assert ordered_entry_plan(PLAN, (FIRST, TARGET, replace(SECOND, position=8))) is None
    assert state.exits == ((D(110), D(50)),)  # 50% of 50%, not all 50% originally planned
    closed = ordered_entry_plan(PLAN, (FIRST, TARGET, STOP))
    assert closed.exits[-1] == (D(80), D(50)) and closed.funded_share == 50


def test_deeper_stop_uses_proven_second_fill_or_holds_without_exception_order():
    assert ordered_entry_plan(PLAN, (FIRST, STOP)) is None
    full = ordered_entry_plan(PLAN, (FIRST, SECOND, STOP))
    assert full.cancelled == () and full.funded_share == 100 and full.entry_basis == D('97.5')
    proven_gap = replace(STOP, unfilled_at_stop=(1,), stop_exception='ORDERED_GAP')
    partial = ordered_entry_plan(PLAN, (FIRST, proven_gap))
    assert partial.funded_share == 50 and partial.cancelled == (1,) and partial.entry_basis == D(100)
    assert ordered_entry_plan(PLAN, (FIRST, replace(proven_gap, unfilled_at_stop=(0,)))) is None


def test_final_candle_alone_does_not_prove_an_unfilled_second_leg():
    plan = EntryPlan.from_terms([{'price': '100', 'weight': 50}, {'price': '95', 'weight': 50}], 3_600_000)
    bar = FinalCandle('BTCUSDT', 'Futures', 3_600_000, 7_200_000, 7_200_001, True, D(79))
    stop = replace(STOP, price=D(79), final_candle=bar)
    bound = dict(symbol='BTCUSDT', market='Futures', side='LONG', stop=D(80), eligible_at_ms=4_000_000)
    assert ordered_entry_plan(plan, (FIRST, stop), **bound) is None
    assert ordered_entry_plan(plan, (FIRST, SECOND, stop), **bound).funded_share == 100
    qualified = replace(stop, unfilled_at_stop=(1,), stop_exception='ORDERED_CANDLE_CLOSE')
    assert ordered_entry_plan(plan, (FIRST, qualified), **bound).funded_share == 50


def test_two_fills_before_first_exit_use_quantity_weighted_basis():
    state = ordered_entry_plan(PLAN, (FIRST, SECOND, TARGET, STOP))
    assert state.cancelled == () and state.funded_share == state.closed_share == 100
    assert state.entry_basis == D('97.5') and state.remaining_planned_share == 0
    result = position_result(state.entry_basis, 'LONG', [{'price': price, 'pct': pct} for price, pct in state.exits])
    assert result['closed_pct'] == 100 and result['weighted_price_return_pct'].quantize(D('.0001')) == D('-2.5641')


def test_uncertain_order_or_changed_evidence_rejects_entire_prefix_but_exact_retry_is_idempotent():
    confirmed = ordered_entry_plan(PLAN, (FIRST, TARGET))
    assert ordered_entry_plan(PLAN, (FIRST, TARGET, FIRST, TARGET)) == confirmed
    assert ordered_entry_plan(PLAN, (FIRST, replace(FIRST, price=D(95)), TARGET)) is None
    assert ordered_entry_plan(PLAN, (FIRST, SECOND, replace(TARGET, position=SECOND.position))) is None
    assert ordered_entry_plan(PLAN, (TARGET, FIRST)) is None


def test_entry_range_is_one_resolved_edge_never_two_fills_or_midpoint():
    range_plan = EntryPlan.from_terms([{'price': '95', 'price_to': '100'}])
    assert ordered_entry_plan(range_plan, (FIRST,)).entry_basis == 100
    assert ordered_entry_plan(range_plan, (replace(FIRST, price=D(95)),)).entry_basis == 95
    assert ordered_entry_plan(range_plan, (replace(FIRST, price=D('97.5')),)) is None
    assert ordered_entry_plan(range_plan, (FIRST, SECOND)) is None


@pytest.mark.parametrize('wrong', [dict(market='Spot'), dict(symbol='ETHUSDT'), dict(is_final=False),
    dict(end_ms=7_260_000), dict(open_ms=3_599_999), dict(sealed_market_through_ms=7_200_000), dict(close=D(81))])
def test_conditional_stop_requires_matching_final_candle_and_actual_close(wrong):
    conditioned = EntryPlan.from_terms([{'price':'100'},], close_interval_ms=3_600_000)
    candle = FinalCandle('BTCUSDT', 'Futures', 3_600_000, 7_200_000, 7_200_001, True, D(79))
    exit_effect = replace(STOP, price=D(79), final_candle=candle)
    bound = dict(symbol='BTCUSDT', market='Futures', side='LONG', stop=D(80), eligible_at_ms=4_000_000)
    result = ordered_entry_plan(conditioned, (FIRST, exit_effect), **bound)
    assert result.exits == ((D(79), D(100)),)
    assert ordered_entry_plan(conditioned, (FIRST, STOP), **bound) is None
    assert ordered_entry_plan(conditioned, (FIRST, replace(exit_effect, final_candle=replace(candle, **wrong))), **bound) is None


@pytest.fixture(scope='module')
def plan_pg_session(tmp_path_factory):
    pgserver = pytest.importorskip('pgserver')
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from capitalguard.infrastructure.db.models.base import Base

    server = pgserver.get_server(tmp_path_factory.mktemp('cg_plan_pg'), cleanup_mode='stop')
    engine = create_engine(server.get_uri().replace('postgresql://', 'postgresql+psycopg://', 1))
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()
        server.cleanup()


def _accepted_plan(session, asset, plan=PLAN):
    from datetime import datetime, timezone
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent
    from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

    user = UserRepository(session).find_or_create(telegram_id=990311, first_name='Synthetic plan tester')
    service = LifecycleService.__new__(LifecycleService)
    service.repo = RecommendationRepository()
    rec = Recommendation(analyst_id=user.id, asset=asset, side='LONG', entry=D(100), stop_loss=D(80), market='Futures',
                         targets=[{'price':'110','close_percent':50}, {'price':'120','close_percent':50}],
                         native_order_kind='PLAN', native_price_policy='ENGINE_PLAN', native_acceptance_revision='synthetic-accepted-plan', is_shadow=False,
                         native_eligible_at=datetime.fromtimestamp(4_000, tz=timezone.utc), entry_plan_terms=plan.as_terms())
    session.add(rec)
    session.flush()
    session.add(RecommendationEvent(recommendation_id=rec.id, event_type='CREATED_PENDING', event_data={}))
    rec_id = rec.id
    session.commit()
    return service, rec_id, 'synthetic-accepted-plan'


@pytest.mark.parametrize('both_before_stop', [True, False])
def test_existing_writer_canonical_saved_events_survive_reload(plan_pg_session, both_before_stop):
    from capitalguard.application.services.position_returns import recorded_recommendation_result
    from capitalguard.infrastructure.db.models import Recommendation

    db = plan_pg_session
    service, rec_id, revision = _accepted_plan(db, 'ETHUSDT' if both_before_stop else 'BTCUSDT')
    assert service._stage_ordered_entry_plan_locked(db, service.repo.get_for_update(db, rec_id), revision, (FIRST,))
    db.commit()
    # A stop with no demonstrated second fill must not write a close, checkpoint or cancelled leg.
    assert not service._stage_ordered_entry_plan_locked(db, service.repo.get_for_update(db, rec_id), revision, (STOP,))
    before = db.get(Recommendation, rec_id)
    assert [ev.event_type for ev in before.events] == ['CREATED_PENDING', 'ACTIVATED']
    events = (SECOND, STOP) if both_before_stop else (TARGET, STOP)
    assert service._stage_ordered_entry_plan_locked(db, service.repo.get_for_update(db, rec_id), revision, events)
    db.commit()
    row = db.get(Recommendation, rec_id)
    assert row.entry_plan_terms == PLAN.as_terms() and row.entry == 100  # written scalar is never rewritten
    assert row.status.value == 'CLOSED' and row.open_size_percent == 0
    # Governing per-leg planned-capital accounting (PLANNED_PER_LEG_V1):
    # both legs stop: .5*(-20%) + .5*(-15.7895%) = -17.8947; one leg
    # funded 50%: .5*(.5*10% + .5*-20%) = -2.5000 of planned capital.
    assert recorded_recommendation_result(row) == (True, D('-17.8947') if both_before_stop else D('-2.5000'))
    final = [ev for ev in row.events if ev.event_type == 'FINAL_CLOSE']
    assert len(final) == 1
    assert final[0].event_data['cancelled_entry_legs'] == ([] if both_before_stop else [1])
    assert final[0].event_data['funded_share'] == ('100' if both_before_stop else '50')
    assert final[0].event_data['result_capital_basis'] == 'PLANNED'
    assert final[0].event_data['result_accounting'] == 'PLANNED_PER_LEG_V1'
    assert not service._stage_ordered_entry_plan_locked(db, service.repo.get_for_update(db, rec_id), revision, (*events, *events))
    assert not service._stage_ordered_entry_plan_locked(db, service.repo.get_for_update(db, rec_id), revision, (replace(SECOND, position=6),))
    db.rollback()



def test_plan_event_reload_is_stable_when_database_reverses_unordered_reads():
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session
    from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent
    from capitalguard.infrastructure.db.models.base import Base

    engine = create_engine('sqlite://')
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as writer:
            _, rec_id, _ = _accepted_plan(writer, 'BTCUSDT')
            created = writer.query(RecommendationEvent).filter_by(recommendation_id=rec_id).one()
            # Pin both persistence times to a tie, as can happen with database clock precision.
            activated = RecommendationEvent(recommendation_id=rec_id, event_type='ACTIVATED',
                                            event_data={}, event_timestamp=created.event_timestamp)
            writer.add(activated)
            writer.flush()
            ordered_ids = [created.id, activated.id]
            writer.commit()

        with Session(engine) as reader:
            # This changes planner scan order for unordered queries only; ORM SQL is not mocked.
            reader.execute(text('PRAGMA reverse_unordered_selects = ON'))
            assert reader.execute(text('PRAGMA reverse_unordered_selects')).scalar_one() == 1
            events = reader.get(Recommendation, rec_id).events
            assert [ev.event_type for ev in events] == ['CREATED_PENDING', 'ACTIVATED']
            assert [ev.id for ev in events] == ordered_ids
    finally:
        engine.dispose()


def _evidence(prices, times=None, **kwargs):
    from capitalguard.application.services.native_stage_b_evidence import find_ordered_entry_plan_effects
    from capitalguard.application.services.native_stage_b_recovery import StageBPoint, StageBSeries

    source = StageBSeries('binance-um-futures-aggtrade', 'Futures', 'BNBUSDT', 'TRADE', 0)
    points = tuple(StageBPoint(source, i, D(price), (times[i-1] if times else 4_000_000 + 20 * i))
                   for i, price in enumerate(prices, 1))
    request = dict(plan=PLAN, series=source, eligible_at_ms=4_000_000, after=0, through=len(points), stop=D(80),
                   targets=((1, D(110), D(50)), (2, D(120), D(50))), side='LONG', points=points)
    request.update(kwargs)
    return find_ordered_entry_plan_effects(**request)


def test_venue_evidence_deeper_stop_requires_proved_touch_on_second_entry():
    direct = _evidence([100, 95, 80])
    assert direct.status == 'PROVED'
    assert [(event.kind, event.leg, event.price) for event in direct.effects] == [
        ('FILL', 0, D(100)), ('FILL', 1, D(95)), ('STOP', None, D(80))]
    jump = _evidence([100, 80])
    assert jump.status == 'ORDER_UNPROVED' and jump.effects == ()
    missing = _evidence([100, 95, 80], through=4)
    assert missing.status == 'ORDER_UNPROVED' and missing.effects == ()


def test_venue_target_before_second_leg_keeps_frozen_funded_size_on_later_stop():
    found = _evidence([100, 110, 95, 80])
    assert found.status == 'PROVED' and [effect.kind for effect in found.effects] == ['FILL', 'TARGET', 'STOP']
    result = ordered_entry_plan(PLAN, found.effects)
    assert result.cancelled == (1,) and result.funded_share == 50 and result.entry_basis == 100
    assert result.exits == ((D(110), D(50)), (D(80), D(50)))


def test_venue_range_remains_single_edge_and_cmp_uses_observed_price():
    zone = EntryPlan.from_terms([{'price':95,'price_to':100}])
    first = _evidence([105, 100, 95], plan=zone)
    assert first.status == 'PROVED' and len(first.effects) == 1 and first.effects[0].price == D(100)
    gap = _evidence([105, 95], plan=zone)
    assert gap.status == 'ORDER_UNPROVED' and gap.effects == ()
    cmp_plan = EntryPlan.from_terms([{'kind':'CMP','price':100,'weight':50}, {'price':95,'weight':50}])
    observed = _evidence([101, 95, 80], plan=cmp_plan)
    assert observed.status == 'PROVED' and observed.effects[0].price == D(101)


def test_close_proof_needs_the_final_close_bracket_and_no_order_collision():
    close_plan = EntryPlan.from_terms([{'price':100,'weight':50}, {'price':95,'weight':50}], 3_600_000)
    bar = FinalCandle('BNBUSDT', 'Futures', 3_600_000, 7_200_000, 7_200_001, True, D(79))
    ordered = _evidence([100, 95, 79, 79], [4_100_000,7_100_000,7_190_000,7_200_002], plan=close_plan, final_candle=bar)
    assert ordered.status == 'PROVED' and [effect.kind for effect in ordered.effects] == ['FILL','FILL','STOP']
    assert ordered.effects[-1].price == D(79) and ordered.effects[-1].stop_exception is None
    collision = _evidence([100, 95, 79, 78], [4_100_000,7_200_000,7_200_002,7_200_003], plan=close_plan, final_candle=bar)
    assert collision.status == 'ORDER_UNPROVED' and collision.effects == ()
    wrong = _evidence([100, 95, 79], [4_100_000,7_100_000,7_200_002], plan=close_plan, final_candle=replace(bar, market='Spot'))
    assert wrong.status == 'ORDER_UNPROVED' and wrong.effects == ()
    contradicts_close = _evidence([100, 96, 79], [4_100_000,7_100_000,7_200_002], plan=close_plan, final_candle=bar)
    assert contradicts_close.status == 'ORDER_UNPROVED' and contradicts_close.effects == ()
    gap_at_close = _evidence([100, 96, 79, 79], [4_100_000,7_100_000,7_190_000,7_200_002], plan=close_plan, final_candle=bar)
    assert gap_at_close.status == 'ORDER_UNPROVED' and gap_at_close.effects == ()


def test_close_plan_never_advances_past_an_unproved_candle_boundary():
    plan = EntryPlan.from_terms([{'price':'100'}], 3_600_000)
    first = FinalCandle('BNBUSDT', 'Futures', 3_600_000, 7_200_000, 7_200_001, True, D(105))
    second = FinalCandle('BNBUSDT', 'Futures', 7_200_000, 10_800_000, 10_800_001, True, D(79))
    prices = [100, 105, 101, 79, 79]
    times = [4_100_000, 7_190_000, 7_210_000, 10_790_000, 10_800_002]
    for missing in (None, first, second):
        hold = _evidence(prices, times, plan=plan, final_candle=missing)
        assert hold.status == 'ORDER_UNPROVED' and not hold.effects
    verified = _evidence(prices, times, plan=plan, final_candle=(first, second))
    assert verified.status == 'PROVED' and [event.kind for event in verified.effects] == ['FILL', 'STOP']


@pytest.mark.asyncio
async def test_verified_point_series_flows_through_existing_cut_and_locked_writer(plan_pg_session):
    from capitalguard.application.services.native_stage_b_recovery import (
        StageBEligibilityBoundary, StageBPoint, StageBRecoveryWindow, StageBSeries, StageBStoredAcceptance,
    )
    from capitalguard.application.services.position_returns import recorded_recommendation_result
    from capitalguard.infrastructure.db.models import Recommendation

    db = plan_pg_session
    service, rec_id, revision = _accepted_plan(db, 'BNBUSDT')
    series = StageBSeries('binance-um-futures-aggtrade', 'Futures', 'BNBUSDT', 'TRADE', 0)
    points = tuple(StageBPoint(series, seq, D(price), 4_000_000 + 20 * seq) for seq, price in enumerate([100,95,80], 1))
    anchor_before = StageBPoint(series, 0, D(101), 3_999_999)
    stored = StageBStoredAcceptance(revision, 4_000_000, series, StageBEligibilityBoundary(anchor_before, points[0]))
    window = StageBRecoveryWindow(revision, 4_000_000, series, 3)
    request = dict(revision=revision, evidence_item_id=rec_id, stored=stored, window=window, points=points)
    assert not await service.stage_native_stage_b(db, rec_id, **request)
    assert not await service.stage_native_stage_b(db, rec_id, **request)  # uncommitted cut cannot write effects
    db.commit()
    assert await service.stage_native_stage_b(db, rec_id, **request)
    db.commit()
    row = db.get(Recommendation, rec_id)
    assert recorded_recommendation_result(row) == (True, D('-17.8947'))  # per-leg planned basis
    assert [ev.event_type for ev in row.events] == ['CREATED_PENDING', 'ACTIVATED', 'ENTRY_LEG_FILLED', 'FINAL_CLOSE']
    assert not await service.stage_native_stage_b(db, rec_id, **request)


def test_rest_close_time_does_not_prove_finality_even_after_ordered_market_watermark(monkeypatch):
    from datetime import datetime, timezone
    from unittest.mock import Mock

    from capitalguard.infrastructure.market import binance_client as bc

    reply = Mock(status_code=200, headers={})
    reply.json.return_value = [[3_600_000, '100', '100', '79', '79', '900', 7_199_999]]
    transport = Mock(return_value=reply)
    monkeypatch.setattr(bc.requests, 'get', transport)
    get = bc.BinanceClient().get_historical_ohlcv
    bar, = get(symbol='BNBUSDT', market='Futures', interval='1h',
              start=datetime.fromtimestamp(3600,tz=timezone.utc), end=datetime.fromtimestamp(7200,tz=timezone.utc))
    assert bar.close_time_ms == 7_199_999 and transport.call_count == 1
    plan = EntryPlan.from_terms([{'price':100,'weight':50}, {'price':95,'weight':50}], 3_600_000)
    ticks = [100, 95, 79, 79]
    clock = [4_100_000,7_100_000,7_190_000,7_200_002]
    refused = _evidence(ticks, clock, plan=plan, final_candle=bar)
    assert refused.status == 'ORDER_UNPROVED' and refused.reason == 'FINAL_CANDLE_PROOF_UNAVAILABLE'
    assert transport.call_count == 1  # The verifier never polls or treats REST close time as finality.


@pytest.mark.asyncio
async def test_existing_creation_cannot_silently_reduce_structured_contract(db_session):
    from capitalguard.application.services.creation_service import CreationService, RecommendationValidationError
    from capitalguard.domain.entities import UserType
    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.infrastructure.db.repository import UserRepository

    user = UserRepository(db_session).find_or_create(telegram_id=990321, first_name='Synthetic creator')
    user.user_type = UserType.ANALYST
    user.is_active = True
    db_session.flush()
    before = db_session.query(Recommendation).count()
    creator = CreationService.__new__(CreationService)
    with pytest.raises(RecommendationValidationError, match='Structured entry needs'):
        await persist_reviewed_fixture(creator, str(user.telegram_user_id), db_session,
             asset='ETHUSDT', market='Futures', side='LONG', order_type='LIMIT', entry=D(100), stop_loss=D(80),
             targets=[{'price':D(110),'close_percent':100}], entry_plan_terms=PLAN.as_terms())
    assert db_session.query(Recommendation).count() == before


@pytest.mark.asyncio
async def test_gap_is_saved_as_a_hold_reason_without_activation_or_progress(plan_pg_session):
    from capitalguard.application.services.native_stage_b_recovery import (
        StageBEligibilityBoundary, StageBPoint, StageBRecoveryWindow, StageBSeries, StageBStoredAcceptance,
    )
    from capitalguard.infrastructure.db.models import Recommendation

    db = plan_pg_session
    service, rec_id, revision = _accepted_plan(db, 'XRPUSDT')
    series = StageBSeries('binance-um-futures-aggtrade', 'Futures', 'XRPUSDT', 'TRADE', 0)
    points = tuple(StageBPoint(series, seq, D(price), 4_000_000 + 20 * seq) for seq, price in enumerate([100,80], 1))
    stored = StageBStoredAcceptance(revision, 4_000_000, series,
             StageBEligibilityBoundary(StageBPoint(series, 0, D(101), 3_999_999), points[0]))
    window = StageBRecoveryWindow(revision, 4_000_000, series, 2)
    request = dict(revision=revision, evidence_item_id=rec_id, stored=stored, window=window, points=points)
    assert not await service.stage_native_stage_b(db, rec_id, **request)
    db.commit()
    assert not await service.stage_native_stage_b(db, rec_id, **request)
    db.commit()
    pending = db.get(Recommendation, rec_id)
    assert pending.status.value == 'PENDING' and pending.exit_price is None
    assert pending.native_entry_progress['last_unproven_reason'] == 'UNPROVED_GAP_ACROSS_ENTRY'
    assert pending.native_entry_progress['checkpoint'] is None and 'verified_through' not in pending.native_entry_progress
    assert [e.event_type for e in pending.events] == ['CREATED_PENDING']


def test_canonical_preview_handoff_retains_terms_and_stop_predicate():
    from capitalguard.interfaces.telegram.text_signal_handler import canonical_entry_plan_from_preview, new_preview_state

    preview = new_preview_state('', dict(asset='BTCUSDT', side='LONG', market='Futures', entry=100,
        entry_terms=[{'price':'100','weight':'50'}, {'price':'95','weight':'50'}], entry_kind='LADDER',
        stop_loss=80, stop_close='1h', stop_direction='BELOW', targets=[{'price':110,'close_percent':100}]), 1, None)
    preview['order_type'] = 'LIMIT'
    plan = canonical_entry_plan_from_preview(preview)
    assert plan.legs[0].price == 100 and plan.legs[1].price == 95
    assert plan.close_interval_ms == 3_600_000 and plan.close_inclusive is False
    for rejected in (dict(preview, entry_unread=True), dict(preview, stop_condition_unread=True),
                     dict(preview, source='forward'), dict(preview, review_only=True),
                     dict(preview, stop_direction='ABOVE')):
        with pytest.raises(ValueError):
            canonical_entry_plan_from_preview(rejected)


@pytest.mark.asyncio
async def test_compatibility_writers_cannot_copy_or_publish_a_structured_plan(plan_pg_session):
    import asyncio

    from capitalguard.application.services.creation_service import CreationService
    from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
    from capitalguard.infrastructure.db.models import PublicationDelivery, UserTrade

    db = plan_pg_session
    service, rec_id, _revision = _accepted_plan(db, 'DOGEUSDT')
    creator = CreationService.__new__(CreationService)
    creator.repo = service.repo
    creator._publication_lock = asyncio.Lock()
    outcome = await creator.create_trade_from_recommendation('990311', rec_id, db)
    assert not outcome['success'] and 'specific published source' in outcome['error']
    assert db.query(UserTrade).filter_by(source_recommendation_id=rec_id).count() == 0
    supplier = PublicationOutboxService.__new__(PublicationOutboxService)
    assert supplier.enqueue_create_deliveries(db, rec_id, [99]) == []
    assert db.query(PublicationDelivery).filter_by(recommendation_id=rec_id).count() == 0
    rec = creator.repo.get(db, rec_id)
    entity = creator.repo._to_entity(rec)
    _, report = await creator._publish_recommendation(db, entity, 1, {99})
    assert report['success'] == []
    db.rollback()


def _live_candle(**changes):
    from capitalguard.infrastructure.market.ws_client import parse_binance_final_kline

    market = changes.pop('market', 'Futures')
    stream = changes.pop('stream', 'bnbusdt@kline_1h')
    kline = {'s': 'BNBUSDT', 'i': '1h', 't': 3_600_000, 'T': 7_199_999, 'x': True, 'c': '79'}
    return parse_binance_final_kline({'stream': stream, 'data': {'e': 'kline', 's': 'BNBUSDT', 'E': 7_200_004,
                                       'k': {**kline, **changes}}}, market)


@pytest.mark.parametrize('changes', [dict(x=False), dict(x=1), dict(T=7_200_000), dict(t=3_599_999),
    dict(stream='bnbusdt@kline_1h@+08:00'), dict(s='BTCUSDT'), dict(c='NaN'), dict(i='3d'), dict(market='Unknown')])
def test_passive_frame_rejects_nonfinal_malformed_and_wrong_stream(changes):
    assert _live_candle(**changes) is None


def _point(seq, when, price):
    return {'agg_id': seq, 'venue_ts': when, 'price': float(price), 'plan_price': str(price), 'symbol': 'BNBUSDT',
            'plan_first_trade_id': seq * 2, 'plan_last_trade_id': seq * 2 + 1}


@pytest.mark.asyncio
@pytest.mark.parametrize('bad', [dict(agg_id=8), dict(replay=True, window=200), dict(control='resync_start'),
                                dict(control='unsubscribed'), dict(plan_price=None)])
async def test_passive_source_holds_on_loss_or_broken_provenance(bad):
    from capitalguard.application.services.native_stage_b_recovery import BoundedLivePlanEvidence

    owner = BoundedLivePlanEvidence('Futures', 'BNBUSDT', '1h')
    owner.observe_point('Futures', _point(1, 3_999_999, 101))
    assert owner.bind(1, 'qualified', 'Futures', 'BNBUSDT', 4_000_000, 3_600_000)
    owner.observe_point('Futures', {**_point(2, 4_100_000, 100), **bad})
    owner.observe_point('Futures', _point(3, 7_100_000, 95))
    assert owner.held_reason and await owner.recover(1, 'qualified') is None


@pytest.mark.asyncio
async def test_passive_source_holds_without_original_cut_or_when_bounded_history_is_exhausted():
    from capitalguard.application.services.native_stage_b_recovery import BoundedLivePlanEvidence

    owner = BoundedLivePlanEvidence('Futures', 'BNBUSDT', '1h', point_limit=2)
    assert not owner.bind(1, 'rev', 'Spot', 'BNBUSDT', 4_000_000)
    assert not owner.bind(1, 'rev', 'Futures', 'BNBUSDT', 4_000_000, 60_000)
    assert owner.bind(1, 'rev', 'Futures', 'BNBUSDT', 4_000_000)
    assert owner.bind(2, 'rev', 'Futures', 'BNBUSDT', 4_000_000)
    for item_id in range(3, 9):
        assert owner.bind(item_id, 'rev', 'Futures', 'BNBUSDT', 4_000_000)
    assert not owner.bind(9, 'rev', 'Futures', 'BNBUSDT', 4_000_000)
    owner.observe_point('Futures', _point(5, 4_000_001, 100))
    owner.observe_point('Futures', _point(6, 4_000_002, 95))
    assert await owner.recover(1, 'rev') is None
    owner.observe_point('Futures', _point(7, 4_000_003, 91))
    assert owner.held_reason == 'PLAN_POINT_CAP_REACHED'
    assert await owner.recover(1, 'rev') is None


@pytest.mark.asyncio
async def test_passive_socket_final_frame_and_distinct_trade_prefix_join_at_existing_pg_writer(plan_pg_session):
    import asyncio
    from capitalguard.application.services.native_stage_b_recovery import BoundedLivePlanEvidence
    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.infrastructure.sched.price_streamer import PriceStreamer

    db = plan_pg_session
    plan = EntryPlan.from_terms(PLAN.as_terms()['legs'], 3_600_000)
    service, rec_id, rev = _accepted_plan(db, 'BNBUSDT', plan)
    streamer = PriceStreamer(asyncio.Queue(), None)
    owner = BoundedLivePlanEvidence('Futures', 'BNBUSDT', '1h')
    streamer.plan_evidence = owner
    await streamer._handle_price(_point(1, 3_999_999, 101), source_market='Futures')
    assert owner.bind(rec_id, rev, 'Futures', 'BNBUSDT', 4_000_000, 3_600_000)
    for seq, when, price in [(2, 4_100_000, 100), (3, 7_100_000, 95), (4, 7_190_000, 79), (5, 7_200_002, 78)]:
        await streamer._handle_price(_point(seq, when, price), source_market='Futures')

    async def stage():
        evidence_id, stored, window, points, bars = await owner.recover(rec_id, rev)
        changed = await service.stage_native_stage_b(db, rec_id, revision=rev, evidence_item_id=evidence_id,
                                                     stored=stored, window=window, points=points, final_candle=bars)
        db.commit()
        return changed

    assert not await stage()  # Durable cut bind is not an effect.
    await streamer._handle_price(dict(plan_kline=_live_candle(market='Spot'), market='Futures'), source_market='Futures')
    assert not await stage()
    assert [event.event_type for event in db.get(Recommendation, rec_id).events] == ['CREATED_PENDING']
    assert streamer.price_queue.qsize() == 5  # Wrong or valid bars cannot appear in the scalar queue.
    await streamer._handle_price(dict(plan_kline=_live_candle(), market='Futures'), source_market='Futures')
    assert streamer.price_queue.qsize() == 6
    assert [row for row in streamer.price_queue._queue if 'control' in row] == [
        {'control': 'plan_candle_ready', 'symbol': 'BNBUSDT', 'market': 'Futures'}]
    assert await stage()
    final = db.get(Recommendation, rec_id)
    ledger = sorted(final.events, key=lambda event: event.id)
    assert [event.event_type for event in ledger] == ['CREATED_PENDING', 'ACTIVATED', 'ENTRY_LEG_FILLED', 'FINAL_CLOSE']
    assert ledger[-1].event_data['funded_share'] == '100'
    assert not await stage()  # Retry is idempotent.


@pytest.mark.asyncio
async def test_boot_uses_distinct_active_plan_streams_on_existing_socket_and_requires_ack_final(monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager
    from functools import partial
    import json
    from types import SimpleNamespace
    from capitalguard.boot import build_services
    from capitalguard.application.services.native_stage_b_recovery import live_plan_trigger
    from capitalguard.infrastructure.market import ws_client

    monkeypatch.setenv('ALERT_SPOT_FEED_ENABLED', '1')
    alert = build_services()['alert_service']
    alert.price_queue = asyncio.Queue()
    streamer = alert._build_price_streamer()
    assert streamer.plan_evidence is alert.plan_evidence_owner
    scopes = [('BNBUSDT', 3_600_000), ('BNBUSDT', 3_600_000), ('ETHUSDT', 900_000)]
    active_plans = [live_plan_trigger(SimpleNamespace(id=i, native_order_kind='PLAN', native_acceptance_revision=f'telegram-plan:{i}',
        asset=asset, market='Spot', entry_plan_terms=EntryPlan.from_terms([{'price': 100}], interval).as_terms()))
        for i, (asset, interval) in enumerate(scopes, 1)]
    await streamer._sync_plan_streams(active_plans)
    assert streamer.plan_evidence.for_item(1) is streamer.plan_evidence.for_item(2)
    assert streamer.plan_evidence.for_item(1) is not streamer.plan_evidence.for_item(3)
    client = streamer.spot_client
    client._PLAN_REQUEST_SPACING = 0
    client.handler = partial(streamer._handle_price, source_market='Spot')
    sent, connections, seen = [], [], []
    replies = [('1h', True, 3_600_000), 'ACK', ('15m', True, 6_300_000), ('1h', False, 3_600_000), ('1h', True, 3_600_000)]
    owner = streamer.plan_evidence.for_item(1)

    class Socket:
        async def send(self, raw):
            sent.append(json.loads(raw))

        async def recv(self):
            if not replies:
                seen.extend(owner._bars.values())
                await client.update_subscriptions(['ETHUSDT'])
                await streamer._sync_plan_streams(active_plans[2:])
                client._running = False
                return '{"result":null,"id":32}'
            row = replies.pop(0)
            if row == 'ACK':
                assert not owner._bars  # Even a correctly shaped final frame needs its own subscription ACK.
                return '{"result":null,"id":31}'
            interval, final, opened = row
            return json.dumps(dict(stream=f'bnbusdt@kline_{interval}', data=dict(e='kline', E=7_200_002,
                s='BNBUSDT', k=dict(s='BNBUSDT', i=interval, t=opened, T=7_199_999, c='79', x=final))))

    @asynccontextmanager
    async def connect(url, **_):
        connections.append(url)
        yield Socket()

    monkeypatch.setattr(ws_client.websockets, 'connect', connect)
    await client.update_subscriptions(['BNBUSDT', 'ETHUSDT'])
    client._running = True
    await asyncio.wait_for(client._listen_loop(), timeout=2)
    assert connections == [client.BASE]
    assert [item['params'] for item in sent] == [
        ['bnbusdt@aggTrade', 'ethusdt@aggTrade'], ['bnbusdt@kline_1h', 'ethusdt@kline_15m'],
        ['bnbusdt@aggTrade'], ['bnbusdt@kline_1h']]
    assert [item['method'] for item in sent] == ['SUBSCRIBE', 'SUBSCRIBE', 'UNSUBSCRIBE', 'UNSUBSCRIBE']
    assert len(seen) == 1 and seen[0].end_ms == 7_200_000
    assert owner.held_reason == 'PLAN_STREAM_DISCONTINUITY'
    assert streamer.plan_evidence.for_item(1) is None
    assert [row.get('control') for row in streamer.price_queue._queue] == ['plan_candle_ready', 'unsubscribed']
    assert all('close' not in row for row in streamer.price_queue._queue)


@pytest.mark.asyncio
async def test_real_review_creation_commits_venue_cut_then_existing_writer_for_linked_plan(plan_pg_session, monkeypatch):
    from contextlib import contextmanager
    from unittest.mock import AsyncMock
    from capitalguard.boot import build_services, settings
    from capitalguard.application.services import creation_service as creation_module
    from capitalguard.application.services.plan_source_access import PlanSourceGrant, resolve_plan_source
    from capitalguard.domain.entities import UserType
    from capitalguard.infrastructure.db.models import Channel, PublicationDelivery, PublishedMessage, Recommendation, UserTrade
    from capitalguard.infrastructure.db.repository import UserRepository
    from capitalguard.interfaces.telegram.conversation_handlers import _save_reviewed_draft, _stage_fixed_preview
    from capitalguard.application.services.creation_service import RecommendationValidationError
    from capitalguard.interfaces.telegram.text_signal_handler import new_preview_state, seed_draft_from_preview
    from capitalguard.interfaces.telegram.ui_texts import build_review_text_with_price, build_trade_card_text

    monkeypatch.setenv('ALERT_SPOT_FEED_ENABLED', '1')
    services = build_services()
    alert, creator, service = (services[key] for key in ('alert_service', 'creation_service', 'lifecycle_service'))
    db = plan_pg_session

    @contextmanager
    def activation_session():
        from sqlalchemy.orm import Session
        with Session(db.get_bind()) as session:
            yield session

    monkeypatch.setattr(creation_module, 'session_scope', activation_session)
    announce = AsyncMock()
    monkeypatch.setattr(creation_module, '_publish_symbol_event', announce)
    monkeypatch.setattr(creator, '_notify_user_trade_update', AsyncMock())
    analyst = UserRepository(db).find_or_create(telegram_id=990341, first_name='Plan analyst')
    analyst.user_type, analyst.is_active = UserType.ANALYST, True
    trader = UserRepository(db).find_or_create(telegram_id=990342, first_name='Paper follower')
    trader.is_active = True
    db.flush()
    db.add(Channel(analyst_id=analyst.id, telegram_channel_id=-1025, title='Isolated plan test', is_active=True))
    db.commit()
    state = new_preview_state('', dict(asset='BNBUSDT', side='LONG', market='Spot', entry=100,
      entry_terms=[{'price':'100','weight':'50'}, {'price':'95','weight':'50'}], entry_kind='LADDER',
      stop_loss=80, stop_close='1h', targets=[{'price':110,'close_percent':100}]), analyst.telegram_user_id, None)
    state['order_type'] = 'LIMIT'
    draft = seed_draft_from_preview(state)
    draft['target_channel_ids'] = {-1025}
    _stage_fixed_preview(draft, analyst.telegram_user_id, {'order_type': 'LIMIT', 'entry': str(draft['entry'])})
    review = build_review_text_with_price(draft)
    assert all(part in review for part in ('100', '95', '50%', '97.5', '110', 'SL: 80', 'H1 close', '10 دقائق')) and 'Entry Price:' not in review

    def spot_point(seq, at, price):
        return dict(_point(seq, at, price), plan_first_trade_id=seq * 2, plan_last_trade_id=seq * 2 + 1)

    stale = dict(draft, stop_loss=79)
    with pytest.raises(RecommendationValidationError, match='signed preview'):
        await _save_reviewed_draft(creator, str(analyst.telegram_user_id), db, stale)
    created, _ = await _save_reviewed_draft(creator, str(analyst.telegram_user_id), db, draft)
    rec_id = created.id
    db.commit()
    row = db.get(Recommendation, rec_id)
    assert row.is_shadow and row.native_eligible_at is None and row.entry_plan_terms == draft['entry_plan_terms']
    revision = row.native_acceptance_revision
    db.commit()  # Release the shadow-row lock before the independent activation transaction.
    await creator.background_publish_and_index(rec_id, analyst.id, set())
    announce.assert_awaited_once_with('BNBUSDT', 'Spot', required=True)
    db.refresh(row)
    assert not row.is_shadow and alert.active_triggers['BNBUSDT:Spot'][0]['id'] == rec_id
    import asyncio
    alert.price_queue = asyncio.Queue()
    streamer = alert._build_price_streamer()
    streamer.set_active_triggers_ref(alert.active_triggers)
    await streamer._sync_plan_streams()
    owner = streamer.plan_evidence.for_item(rec_id)
    assert owner is not None and owner.live_fence() is None
    await streamer._handle_price(dict(spot_point(1, 3_999_999, 101), market='Spot'), source_market='Spot')
    binding = service.bind_live_plan_fence(db, rec_id, revision, owner)
    assert binding is not None
    db.commit()
    assert owner.adopt_live_fence(rec_id, revision, *binding)
    # Only the already published recommendation can be followed, never a guessed private ID.
    assert not (await creator.create_trade_from_recommendation('990342', rec_id, db))['success']
    db.add(PublishedMessage(recommendation_id=rec_id, telegram_channel_id=-1025, telegram_message_id=11))
    create_delivery = PublicationDelivery(recommendation_id=rec_id, telegram_channel_id=-1025,
        telegram_message_id=11, operation='CREATE', status='SENT', idempotency_key='scope-check-real-create')
    db.add(create_delivery)
    db.commit()
    bound_source = resolve_plan_source(db, create_delivery.id)
    assert bound_source is not None
    grant = PlanSourceGrant(actor_telegram_id=990342, source=bound_source)
    # A public row does not authorize use of the same grant for a different actor.
    assert not (await creator.create_trade_from_recommendation('990341', rec_id, db, plan_source_grant=grant))['success']
    followed = await creator.create_trade_from_recommendation('990342', rec_id, db, plan_source_grant=grant)
    assert followed['success']
    db.commit()
    follower = db.get(UserTrade, followed['trade_id'])
    assert follower.tracking_kind == 'WATCH' and follower.entry_plan_terms == draft['entry_plan_terms']
    assert follower.source_plan_delivery_id == create_delivery.id
    assert follower.watched_channel.telegram_channel_id == -1025
    assert alert.build_trigger_data_from_orm(follower) is None
    for seq, when, price in [(2, 4_100_000, 100), (3, 7_100_000, 95), (4, 7_190_000, 79), (5, 7_200_002, 78)]:
        owner.observe_point('Spot', spot_point(seq, when, price))
    evidence_id, stored, window, points, bars = await owner.recover(rec_id, revision)
    request = dict(revision=revision, evidence_item_id=evidence_id, stored=stored, window=window, points=points)
    assert not await service.stage_native_stage_b(db, rec_id, **request)
    db.commit()
    assert not await service.stage_native_stage_b(db, rec_id, **request)
    db.commit()
    owner.observe_candle('Spot', _live_candle(market='Spot'))
    bars = (await owner.recover(rec_id, revision))[-1]
    assert await service.stage_native_stage_b(db, rec_id, final_candle=bars, **request)
    db.commit()
    projected = creator.repo._to_entity_from_user_trade(follower)
    card = await build_trade_card_text(projected, 'CapitalGuardTest', raise_on_error=True)
    assert 'متابعة خطة المصدر' in card and 'العائد السعري الموزون' in card and '-18.92%' in card
    assert '97.5' in card and '100%' in card
    deliveries = db.query(PublicationDelivery).filter_by(recommendation_id=rec_id, operation='UPDATE').all()
    assert [entry.telegram_channel_id for entry in deliveries] == [-1025]
    assert follower.pnl_percentage is None and follower.close_price is None  # source evidence, never a personal exit


def test_dynamic_scope_reuses_duplicate_keys_caps_pressure_and_preserves_existing_owners():
    from capitalguard.application.services.native_stage_b_recovery import LivePlanEvidenceRegistry

    registry = LivePlanEvidenceRegistry()
    candidates = [dict(id=i, plan_scope=('Spot', symbol, 60_000)) for i, symbol in enumerate(
        ['AAAUSDT', 'BBBUSDT', 'CCCUSDT', 'DDDUSDT', 'EEEUSDT'], 1)]
    candidates += [dict(id=6, plan_scope=('Spot', 'AAAUSDT', 60_000)),
                   dict(id=7, plan_scope=('Futures', 'AAAUSDT', 60_000))]
    # Spot feed off admits only the Futures scope now; it is retained after.
    assert registry.reconcile(candidates, spot_feed_available=False) == frozenset({('Futures', 'AAAUSDT', '1m')})
    offered = registry.reconcile(candidates, spot_feed_available=True)
    assert len(offered) == 4 and registry.capped_count == 2
    first = registry.for_item(1)
    assert first is not None and first is registry.for_item(6)
    assert registry.for_item(5) is None and registry.for_item(7) is not None
    registry.reconcile(candidates[1:], spot_feed_available=True)
    assert registry.for_item(6) is first  # Removing an overlapping claimant does not churn its provider stream.
    offer_after = registry.reconcile([c for c in candidates if c['id'] not in {1, 6}], spot_feed_available=True)
    assert ('Spot', 'AAAUSDT', '1m') not in offer_after and ('Spot', 'DDDUSDT', '1m') in offer_after and registry.capped_count == 1


def test_target_before_any_fill_holds_then_later_touch_does_not_erase_that_prefix():
    for observations in ([110], [110, 100, 95, 80]):
        assessment = _evidence(observations)
        assert assessment.status == 'ORDER_UNPROVED' and assessment.reason == 'TARGET_BEFORE_ANY_PROVED_FILL'
        assert assessment.effects == ()
    ordinary = _evidence([100, 110, 95, 80])
    assert [event.kind for event in ordinary.effects] == ['FILL', 'TARGET', 'STOP']


def test_startup_reads_committed_plan_scope_but_does_not_admit_shadow_rows():
    from types import SimpleNamespace
    from capitalguard.application.services.native_stage_b_recovery import live_plan_trigger

    row = SimpleNamespace(id=1, native_order_kind='PLAN', native_acceptance_revision='telegram-plan:approved',
                          entry_plan_terms=PLAN.as_terms(), asset='BNBUSDT', market='Spot', is_shadow=True)
    assert live_plan_trigger(row) is None
    assert live_plan_trigger(row, committed_handoff=True) == {'id': 1, 'plan_scope': ('Spot', 'BNBUSDT', None)}
    row.is_shadow = False
    assert live_plan_trigger(row) == {'id': 1, 'plan_scope': ('Spot', 'BNBUSDT', None)}


@pytest.mark.asyncio
async def test_compact_checkpoint_handles_100k_exact_points_before_closed_bar_and_refuses_forged_resume(plan_pg_session):
    from capitalguard.application.services.native_stage_b_recovery import BoundedLivePlanEvidence
    from capitalguard.infrastructure.db.models import Recommendation

    db = plan_pg_session
    close_plan = EntryPlan.from_terms(PLAN.as_terms()['legs'], 3_600_000)
    service, rec_id, _ = _accepted_plan(db, 'BNBUSDT', close_plan)
    rev = 'telegram-plan:pressure-case'
    row = db.get(Recommendation, rec_id)
    row.native_acceptance_revision, row.native_eligible_at, row.market = rev, None, 'Spot'
    row.events[0].event_data = {'reviewed_entry_plan': True, 'revision': rev}
    db.commit()
    owner = BoundedLivePlanEvidence('Spot', 'BNBUSDT', '1h', point_limit=520)

    def observe(seq, when, price):
        owner.observe_point('Spot', dict(_point(seq, when, price), plan_first_trade_id=seq * 2,
                                        plan_last_trade_id=seq * 2 + 1))

    observe(1, 3_999_999, 101)
    marker, interval = service.bind_live_plan_fence(db, rec_id, rev, owner)
    db.commit()
    assert owner.adopt_live_fence(rec_id, rev, marker, interval)
    observe(2, 4_100_000, 100)
    observe(3, 4_100_001, 95)

    async def consume():
        evidence_id, stored, window, points, bars, checkpoint = await owner.recover_slice(rec_id, rev)
        changed = await service.stage_native_stage_b(db, rec_id, revision=rev, evidence_item_id=evidence_id,
            stored=stored, window=window, points=points, plan_checkpoint=checkpoint, final_candle=bars)
        db.commit()
        progress = db.get(Recommendation, rec_id).native_entry_progress
        if progress['checkpoint'] == service._native_stage_b_point_record(points[-1]):
            assert owner.acknowledge_slice(rec_id, stored, points[-1])
        return changed

    assert not await consume() and await consume()
    assert len(owner._points) == 1
    holder = db.get(Recommendation, rec_id)
    original_cut = holder.native_entry_progress['cut']
    for seq in range(4, 100_004):
        observe(seq, 4_100_001 + seq * 8, 95)
        if seq % 500 == 3:
            assert not await consume()  # No effect, but this exact bounded slice is durably verified.
            assert len(owner._points) == 1 and owner.held_reason is None
    assert holder.native_entry_progress['cut'] == original_cut
    assert len(holder.native_entry_progress['verified_prefix_sha256']) == 64
    assert holder.native_entry_progress['checkpoint']['last_trade_id'] == 200_007
    assert [event.event_type for event in sorted(holder.events, key=lambda event: event.id)] == [
        'CREATED_PENDING', 'ACTIVATED', 'ENTRY_LEG_FILLED']
    restart = BoundedLivePlanEvidence('Spot', 'BNBUSDT', '1h')
    assert not restart.adopt_live_fence(rec_id, rev, marker, interval)  # No historical prefix invented after boot.
    observe(100_004, 7_190_000, 79)
    observe(100_005, 7_200_002, 78)
    assert not await consume()  # A trade watermark is not the closed bar.
    owner.observe_candle('Spot', _live_candle(market='Spot'))
    evidence_id, stored, window, points, bars, checkpoint = await owner.recover_slice(rec_id, rev)
    altered = replace(checkpoint, last_trade_id=checkpoint.last_trade_id + 1)
    assert not await service.stage_native_stage_b(db, rec_id, revision=rev, evidence_item_id=evidence_id,
        stored=stored, window=window, points=points, plan_checkpoint=altered, final_candle=bars)
    db.commit()
    assert await consume()
    assert holder.native_entry_progress['cut'] == original_cut
    finals = [event for event in holder.events if event.event_type == 'FINAL_CLOSE']
    assert len(finals) == 1 and finals[0].event_data['funded_share'] == '100'


@pytest.mark.asyncio
async def test_existing_spot_backfill_rejoins_exact_checkpoint_only_after_sealed_resync():
    from capitalguard.application.services.native_stage_b_recovery import BoundedLivePlanEvidence
    from capitalguard.infrastructure.market.ws_client import BinanceSpotWSClient

    owner = BoundedLivePlanEvidence('Spot', 'BNBUSDT', '1h')
    owner.observe_point('Spot', dict(_point(1, 3_999_999, 101), plan_first_trade_id=2, plan_last_trade_id=3))
    fence = owner.live_fence_record('telegram-plan:resume', owner.live_fence())
    assert owner.adopt_live_fence(4, 'telegram-plan:resume', fence, 3_600_000)
    owner.observe_point('Spot', {'symbol': 'BNBUSDT', 'control': 'plan_connection_lost'})
    assert await owner.recover_slice(4, 'telegram-plan:resume') is None
    gets = []

    async def existing_backfill(symbol, from_id, limit):
        gets.append((symbol, from_id, limit))
        assert await owner.recover_slice(4, 'telegram-plan:resume') is None
        return [dict(a=2, T=4_100_000, p='100', f=4, l=5), dict(a=3, T=4_200_000, p='95', f=6, l=7)]

    log = []
    client = BinanceSpotWSClient(rest_get=existing_backfill)
    await client.update_plan_kline_scopes([('BNBUSDT', '1h')])
    client.current_symbols = {'bnbusdt'}
    client._last_agg_id['BNBUSDT'] = 1
    client._observed_head['BNBUSDT'] = 3

    async def receive(payload):
        owner.observe_point(payload['market'], payload)
        log.append(payload)
        if payload.get('control') != 'resync_done':
            assert await owner.recover_slice(4, 'telegram-plan:resume') is None

    client.handler = receive
    await client._backfill_symbol('BNBUSDT')
    assert gets == [('BNBUSDT', 2, client._BACKFILL_PAGE_LIMIT)]
    assert log[-1]['plan_resync_through'] == 3
    _item, accepted, window, points, bars, _checkpoint = await owner.recover_slice(4, 'telegram-plan:resume')
    assert accepted.original.prior.sequence == 1 and window.through == 3
    assert [(point.sequence, point.price, point.first_trade_id, point.last_trade_id) for point in points] == [
        (2, D(100), 4, 5), (3, D(95), 6, 7)]
    assert bars == () and owner.live_fence() is None  # No fresh acceptance on old replay alone.


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['collapsed', 'missing_individual_trade', 'false_end'])
async def test_spot_recovery_still_holds_when_replay_is_collapsed_incomplete_or_unsealed(case):
    from capitalguard.application.services.native_stage_b_recovery import BoundedLivePlanEvidence

    owner = BoundedLivePlanEvidence('Spot', 'BNBUSDT', '1h')
    owner.observe_point('Spot', dict(_point(1, 3_999_999, 101), plan_first_trade_id=2, plan_last_trade_id=3))
    assert owner.bind(1, 'qualified', 'Spot', 'BNBUSDT', 4_000_000)
    owner.observe_point('Spot', {'control': 'resync_start', 'symbol': 'BNBUSDT'})
    data = dict(_point(2, 4_100_000, 100), plan_first_trade_id=4, plan_last_trade_id=5,
                plan_exact_replay=True, replay=True)
    if case == 'collapsed':
        data['window'] = 2
    if case == 'missing_individual_trade':
        data['plan_first_trade_id'] = 5
    owner.observe_point('Spot', data)
    owner.observe_point('Spot', {'control': 'resync_done', 'symbol': 'BNBUSDT',
                                 'plan_resync_through': 3 if case == 'false_end' else 2})
    assert owner.held_reason is not None and await owner.recover_slice(1, 'qualified') is None
