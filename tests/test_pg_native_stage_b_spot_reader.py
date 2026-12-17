"""Sanitized Spot transport fixtures through the original alert and lifecycle path."""
from tests.reviewed_creation_fixture import persist_reviewed_fixture
import asyncio
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services import alert_service, creation_service
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.creation_service import CreationService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.native_stage_b_recovery import StageBSeries
from capitalguard.application.services.native_stage_b_spot import (
    OfflineSpotEvidenceReader, SpotEvidenceAnchor, SpotObservedHorizon,
)
from capitalguard.application.services.native_stage_b_spot_source import BoundedSpotEvidenceSource, SpotClockBound
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_pg_stage_b_native_evaluator import _accept, _events


@pytest.fixture
def path(factory, monkeypatch):
    rid = _accept(factory)
    series = StageBSeries('binance-spot-individual-trade', 'Spot', 'BTCUSDT', 'TRADE', 1)
    with factory() as session:
        rec = session.get(Recommendation, rid)
        rev = rec.native_acceptance_revision
    base_us = 1797182130123000
    state = {'market': 'Spot', 'generation': 1,
             'horizon': SpotObservedHorizon(series, 12, base_us - 100, base_us + 100)}
    state['rows'] = [dict(kind='INDIVIDUAL_TRADE', source=series.source, market='Spot', symbol=series.symbol,
                          id=seq, venue_time=base_us+delta, time_unit='us', price=price)
                     for seq, delta, price in [(10, -1001, '97'), (11, 101, '97'), (12, 102, '103')]]

    @contextmanager
    def db():
        with factory.begin() as session:
            yield session
    monkeypatch.setattr(alert_service, 'session_scope', db)
    monkeypatch.setattr(creation_service, 'session_scope', db)

    def load_anchor(item_id):
        with factory() as session:
            row = session.get(Recommendation, item_id)
            return SpotEvidenceAnchor(row.id, row.native_acceptance_revision, row.native_eligible_at,
                                      row.asset, state['market'], state['generation'], not row.is_shadow)

    def evaluate():
        # A fresh reader and evaluator each call simulates restart, with the
        # persisted writer state doing the binding, not a cache in this reader.
        life = LifecycleService(RecommendationRepository(), notifier=None)
        alert = AlertService(life, None, life.repo, StrategyEngine(life))
        if state.get('bounded_transport'):
            source = state['bounded_transport']
            clock = SpotClockBound(rid, rev, 1, base_us-100, base_us+100)
            alert.native_stage_b_evidence_owner = OfflineSpotEvidenceReader(
                load_anchor=load_anchor,
                load_batch=lambda a, _s: source.snapshot(anchor=a, clock=clock, fetch_recent=lambda _sym, _lim: [
                    dict(id=r['id'], time=r['venue_time'], price=r['price']) for r in state['rows']
                ]),
            )
        else:
            def load_rows(_anchor, _series, _horizon):
                after_anchor = state.get('after_anchor')
                if after_anchor is not None:
                    after_anchor()
                return state['rows']

            alert.native_stage_b_evidence_owner = OfflineSpotEvidenceReader(
                load_anchor=load_anchor, load_horizon=lambda _a, _s: state['horizon'],
                load_trade_rows=load_rows,
            )
        with factory() as session:
            trigger = alert.build_trigger_data_from_orm(session.get(Recommendation, rid))
        assert trigger['native_acceptance_revision'] == rev
        assert asyncio.run(alert._evaluate_core_triggers(trigger, Decimal(999), Decimal(1))) == []

    def handoff(announce_ok=True):
        life = LifecycleService(RecommendationRepository(), notifier=None)
        service = CreationService(life.repo, None, None, None)
        service.alert_service = AlertService(life, None, life.repo, StrategyEngine(life))
        service.alert_service.add_trigger_data = AsyncMock()
        service._notify_user_trade_update = AsyncMock()
        announce = AsyncMock(side_effect=None if announce_ok else RuntimeError('offline handoff unavailable'))
        monkeypatch.setattr(creation_service, '_publish_symbol_event', announce)
        with factory() as session:
            analyst_id = session.get(Recommendation, rid).analyst_id
        assert asyncio.run(service._activate_once(rid, analyst_id)) is announce_ok

    def progress():
        with factory() as session:
            return session.get(Recommendation, rid).native_entry_progress

    return rid, state, evaluate, progress, handoff


def test_spot_reader_handoff_and_restart_bind_exact_microsecond_cut(path, factory):
    rid, state, evaluate, progress, handoff = path
    evaluate()
    assert progress() is None
    handoff(False)
    evaluate()
    assert progress() is None
    handoff()
    state['rows'].reverse()  # arrival order cannot choose the crossing
    evaluate()
    saved = progress()
    assert saved['checkpoint'] is None
    assert saved['cut']['first_eligible']['venue_ts_us'] == 1797182130123101
    original = state['rows'][1]
    state['rows'][1] = dict(original, venue_time=original['venue_time'] - 1)
    state['horizon'] = replace(state['horizon'], latest_acceptance_us=original['venue_time'] - 2)
    evaluate()  # same ms and same price, different original microsecond
    assert progress() == saved and not _events(factory, rid)[2]
    state['rows'][1] = original
    evaluate()
    assert progress()['checkpoint']['venue_ts_us'] == 1797182130123102
    evaluate()
    assert len(_events(factory, rid)[2]) == 1


@pytest.mark.parametrize('failure', ['gap', 'horizon_missing', 'horizon_short', 'generation', 'market',
                                     'clock_ambiguous', 'bad_unit', 'order_reversed', 'no_clock', 'duplicate_conflict'])
def test_spot_reader_uncertain_evidence_leaves_no_effect_or_cursor(path, factory, failure):
    rid, state, evaluate, progress, handoff = path
    handoff()
    batch = state['rows']
    horizon = state['horizon']
    if failure == 'gap':
        del batch[1]
    elif failure == 'horizon_missing':
        state['horizon'] = replace(horizon, through=13)
    elif failure == 'horizon_short':
        state['horizon'] = replace(horizon, through=11)
    elif failure == 'generation':
        state['generation'] = 2
    elif failure == 'market':
        state['market'] = 'Futures'
    elif failure == 'clock_ambiguous':
        state['horizon'] = replace(horizon, latest_acceptance_us=batch[1]['venue_time'])
    elif failure == 'bad_unit':
        batch[1]['time_unit'] = 'ms'
    elif failure == 'order_reversed':
        batch[2]['venue_time'] = batch[1]['venue_time'] - 1
    elif failure == 'no_clock':
        state['horizon'] = None
    else:
        batch.append(dict(batch[1], price='98'))
    evaluate(); evaluate()
    assert progress() is None
    assert _events(factory, rid) == (RecommendationStatusEnum.PENDING, None, [])


def test_bounded_raw_transport_gap_after_restart_never_moves_committed_cursor(path, factory):
    rid, state, evaluate, progress, handoff = path
    handoff()
    transport = BoundedSpotEvidenceSource('BTCUSDT', 1)
    state['bounded_transport'] = transport
    last = state['rows'][-1]
    raw = dict(e='trade', s='BTCUSDT', t=last['id'], T=last['venue_time'], p=last['price'])
    assert transport.observe_stream_trade(raw, generation=1, time_unit='us')
    evaluate()
    saved = progress()
    assert saved['checkpoint'] is None
    # Reconnect, the latest page no longer contains the original pre-acceptance point.
    transport = state['bounded_transport'] = BoundedSpotEvidenceSource('BTCUSDT', 1)
    assert transport.observe_stream_trade(raw, generation=1, time_unit='us')
    original = state['rows'].pop(0)
    evaluate()
    assert progress() == saved and not _events(factory, rid)[2]
    state['rows'].insert(0, original)
    # Head matches, but the earlier observed point may not be replaced by
    # REST with a price that changes where the breakout is found.
    earlier = state['rows'][1]
    transport = state['bounded_transport'] = BoundedSpotEvidenceSource('BTCUSDT', 1)
    assert transport.observe_stream_trade(dict(e='trade', s='BTCUSDT', t=earlier['id'], T=earlier['venue_time'],
                                              p=earlier['price']), generation=1, time_unit='us')
    assert transport.observe_stream_trade(raw, generation=1, time_unit='us')
    state['rows'][1] = dict(earlier, price='100')
    evaluate()
    assert progress() == saved and not _events(factory, rid)[2]
    state['rows'][1] = earlier
    evaluate()
    assert progress()['checkpoint']['sequence'] == 12
    assert len(_events(factory, rid)[2]) == 1


def test_full_page_restart_cannot_advance_after_original_predecessor_is_evicted(path, factory):
    rid, state, evaluate, progress, handoff = path
    handoff()
    original = list(state['rows'])
    end = original[-1]
    full_page = [*original, *(dict(end, id=seq, venue_time=end['venue_time'] + seq - 12)
                              for seq in range(13, 510))]
    assert len(full_page) == BoundedSpotEvidenceSource.MAX_PAGE_ROWS

    def reconnect(page):
        source = state['bounded_transport'] = BoundedSpotEvidenceSource('BTCUSDT', 1)
        state['rows'] = page
        head = page[-1]
        assert source.observe_stream_trade(dict(e='trade', s='BTCUSDT', t=head['id'], T=head['venue_time'],
                                                p=head['price']), generation=1, time_unit='us')

    reconnect(full_page)
    evaluate()
    bound = progress()
    assert bound['bound_through'] == 509 and bound['checkpoint'] is None
    assert _events(factory, rid) == (RecommendationStatusEnum.PENDING, None, [])
    next_row = dict(end, id=510, venue_time=end['venue_time'] + 510 - 12)
    reconnect([*full_page[1:], next_row])  # head is fresh and exact, but prior ID 10 has rolled out
    evaluate()
    assert progress() == bound
    assert _events(factory, rid) == (RecommendationStatusEnum.PENDING, None, [])


def test_archive_replay_rechecks_real_writer_progress(path, factory):
    from datetime import date
    import hashlib

    from capitalguard.application.services.native_stage_b_spot_archive import (
        SpotArchiveIdentity, verify_spot_archive_replay,
    )

    rid, state, evaluate, progress, handoff = path
    handoff()
    evaluate()  # bind the cut
    evaluate()  # activate: checkpoint at the observed head
    saved = progress()
    assert saved['checkpoint']['sequence'] == 12
    with factory() as session:
        rec = session.get(Recommendation, rid)
        anchor = SpotEvidenceAnchor(rec.id, rec.native_acceptance_revision, rec.native_eligible_at,
                                    rec.asset, 'Spot', 1, not rec.is_shadow)
    lines = ['{},{},0.001,0.097,{},True,True'.format(r['id'], r['price'], r['venue_time'])
             for r in sorted(state['rows'], key=lambda r: r['id'])]
    content = ('\n'.join(lines) + '\n').encode()
    digest = hashlib.sha256(content).hexdigest()
    archive = SpotArchiveIdentity('BTCUSDT', date(2026, 12, 13), digest)
    result = verify_spot_archive_replay(anchor=anchor, progress=saved, archive=archive,
                                        expected_sha256=digest, content=content)
    assert result.scope == 'prefix-digests'
    assert (result.verified_committed, result.first_sequence, result.last_sequence) == (3, 10, 12)
    drifted = content.replace(str(state['rows'][1]['venue_time']).encode(),
                              str(state['rows'][1]['venue_time'] + 1).encode(), 1)
    drifted_digest = hashlib.sha256(drifted).hexdigest()
    assert verify_spot_archive_replay(anchor=anchor, progress=saved,
                                      archive=SpotArchiveIdentity('BTCUSDT', date(2026, 12, 13), drifted_digest),
                                      expected_sha256=drifted_digest, content=drifted) is None


@pytest.mark.parametrize('bound_already', [False, True])
@pytest.mark.parametrize('changed', ['revision', 'handoff'])
def test_spot_batch_rechecks_persisted_authority_after_reader_snapshot(path, factory, monkeypatch,
                                                                        bound_already, changed):
    rid, state, evaluate, progress, handoff = path
    handoff()
    if bound_already:
        evaluate()
    saved = progress()
    assert (saved is not None) is bound_already
    reader_ran = []

    def change_before_writer():
        reader_ran.append(True)
        with factory.begin() as session:
            row = session.get(Recommendation, rid)
            if changed == 'revision':
                row.native_acceptance_revision = 'replacement-revision'
            else:
                row.is_shadow = True

    writer_ran = []
    original = LifecycleService.stage_native_stage_b

    async def observe_writer(self, *args, **kwargs):
        result = await original(self, *args, **kwargs)
        writer_ran.append(result)
        return result

    monkeypatch.setattr(LifecycleService, 'stage_native_stage_b', observe_writer)
    state['after_anchor'] = change_before_writer
    evaluate()
    assert reader_ran == [True] and writer_ran == [False]
    assert progress() == saved
    assert _events(factory, rid) == (RecommendationStatusEnum.PENDING, None, [])
    with factory() as session:
        row = session.get(Recommendation, rid)
        if changed == 'revision':
            assert row.native_acceptance_revision == 'replacement-revision'
        else:
            assert row.is_shadow is True


def test_native_handoff_waits_for_outer_postgres_commit(factory, monkeypatch):
    from capitalguard.domain.entities import UserType
    from capitalguard.infrastructure.db.repository import UserRepository

    @contextmanager
    def db():
        with factory.begin() as session:
            yield session

    monkeypatch.setattr(creation_service, 'session_scope', db)
    announced = AsyncMock()
    monkeypatch.setattr(creation_service, '_publish_symbol_event', announced)
    repo = RecommendationRepository()
    life = LifecycleService(repo, notifier=None)
    svc = CreationService(repo, None, None, None)
    svc.native_stage_b_acceptance_enabled = True  # isolated fixture only
    svc.alert_service = AlertService(life, None, repo, StrategyEngine(life))
    svc.alert_service.add_trigger_data = AsyncMock()
    svc._notify_user_trade_update = AsyncMock()

    async def exercise():
        with factory() as session:
            user = UserRepository(session).find_or_create(telegram_id=880010, first_name='Fixture')
            user.user_type = UserType.ANALYST
            user.is_active = True
            session.flush()
            with session.begin_nested():
                entity, _ = await persist_reviewed_fixture(svc,
                    str(user.telegram_user_id), session, order_type='BREAKOUT', asset='BTCUSDT', market='Spot',
                    side='LONG', entry='100', stop_loss='90', targets=[{'price': '120', 'close_percent': 100}],
                )
                rid = entity.id
                svc.schedule_activation_after_commit(session, rid, user.id)
            assert not svc.__dict__.get('_activation_tasks')
            with factory() as independent:
                assert independent.get(Recommendation, rid) is None
            announced.assert_not_awaited()
            session.commit()
            tasks = tuple(svc._activation_tasks)
            assert len(tasks) == 1 and await asyncio.gather(*tasks) == [True]
        with factory() as independent:
            saved = independent.get(Recommendation, rid)
            assert saved.native_order_kind == 'BREAKOUT' and saved.is_shadow is False
            assert saved.status is RecommendationStatusEnum.PENDING and saved.native_entry_progress is None
        announced.assert_awaited_once_with('BTCUSDT', 'Spot', required=True)
        svc.alert_service.add_trigger_data.assert_awaited_once()

    asyncio.run(exercise())
