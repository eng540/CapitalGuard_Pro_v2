"""Product startup, disposable SQL and injected market data only."""
import asyncio
from decimal import Decimal as D
import os
from pathlib import Path
import selectors
import json
import logging
from collections import Counter
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.sql.dml import Insert, Update, Delete


def child(path, phase, stamp, gate=None):
    if path.startswith('postgresql+psycopg://'):
        url = make_url(path)
        # Disposable-cluster proof is the fixture's own socket dir
        # (product-trailing-pg<N> under the pytest basetemp), not a
        # fixed /tmp prefix: basetemp may live inside the work tree
        # (TMPDIR in-tree), where a /tmp literal rejects every child.
        socket_dir = Path(url.query['host'])
        assert (not url.host and url.database.startswith('cg_test_restart_')
                and socket_dir.name.startswith('product-trailing-pg')
                and socket_dir.name.removeprefix('product-trailing-pg').isdigit())
    else:
        path = f'sqlite:///{path}'
    os.environ.update(ENV='test', TELEGRAM_BOT_TOKEN='123:fake_token', DATABASE_URL=path)
    from sqlalchemy.orm import Session
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
    from capitalguard.application.strategy.engine import CloseAction, StrategyEngine
    from capitalguard.infrastructure.db import uow
    from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage, Recommendation, RecommendationEvent, RecommendationStatusEnum, UserTrade, UserTradeEvent, UserTradeStatusEnum
    from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
    from capitalguard.infrastructure.sched.price_streamer import PriceStreamer

    short = 'short' in phase
    px = lambda n: D(200) - D(n) if short else D(n)
    market, symbol = ('Spot' if 'spot' in phase else 'Futures'), 'BTCUSDT'
    if market == 'Spot':
        os.environ.update(ALERT_SPOT_FEED_ENABLED='1', ALERT_SCALAR_SPOT_CUTOVER_UTC='2026-01-01T00:00:00Z')
    key = symbol + ':' + market
    follower_case = phase in ('followers', 'followers-card-failure', 'followers-targets')
    if phase.startswith('seed') or phase == 'bench' or follower_case:
        uow.create_tables()
        with uow.session_scope() as session:
            user = UserRepository(session).find_or_create(telegram_id=7911, first_name='Offline')
            rec = Recommendation(analyst_id=user.id, asset=symbol, market=market, side='SHORT' if short else 'LONG',
                                 entry=D(100), stop_loss=px(95), targets=[{'price':'50' if short else '300','close_percent':100}],
                                 status=RecommendationStatusEnum.ACTIVE, profit_stop_active=True,
                                 profit_stop_mode='TRAILING', profit_stop_trailing_value=D(10), profit_stop_trailing_unit='price_distance')
            session.add(rec)
            session.flush()
            session.add(PublishedMessage(recommendation_id=rec.id, telegram_channel_id=-1009990001, telegram_message_id=20))
            if follower_case:
                for tg_id in (7912, 7913):
                    follower = UserRepository(session).find_or_create(telegram_id=tg_id, first_name='Offline follower')
                    session.add(UserTrade(user_id=follower.id, source_recommendation_id=rec.id,
                                          source_type='TRACKED_RECOMMENDATION', status=UserTradeStatusEnum.ACTIVATED,
                                          market=market, asset=symbol, side='LONG', entry=D(100), stop_loss=D(95),
                                          targets=[{'price': '300', 'close_percent': 100}]))
            if phase == 'bench':
                from capitalguard.application.services.recommendation_audit_evidence import ELIGIBLE, effective_terms
                session.add(RecommendationEvent(recommendation_id=rec.id, event_type=ELIGIBLE,
                    event_data={'schema': 1, 'revision': 1, 'terms': effective_terms(rec)}))
    db_pause_phase = phase.startswith('db-pause-')
    promoted_startup = phase == 'startup-success-overflow'
    prepare_results = []
    initial_proof_started, release_initial_proof = threading.Event(), threading.Event()
    bounded_read_probe = phase == 'regression-refresh'
    periodic_probe = phase.startswith('periodic-')
    do_periodic_cycle = periodic_probe and '-without-sync-' not in phase
    manual_after_snapshot = phase == 'periodic-manual-during-read'
    periodic_manual = periodic_probe and 'manual' in phase
    hung_read_probe = phase == 'db-pause-pending-read'
    advancing_probe = phase == 'db-pause-advancing'
    if db_pause_phase:
        with uow.session_scope() as session:
            owner = session.query(Recommendation).filter_by(asset=symbol).one().analyst_id
            session.add(Recommendation(analyst_id=owner, asset='ETHUSDT', market=market, side='LONG', entry=D(100),
                stop_loss=D(95), targets=[{'price':'300', 'close_percent':100}], status=RecommendationStatusEnum.ACTIVE))

    def persisted_checkpoint():
        with uow.independent_read_session() as session:
            return getattr(session.query(Recommendation).filter_by(asset=symbol).one(), 'trailing_restart_checkpoint', None)
    def query():
        with uow.independent_read_session() as session:
            if session.bind is not None \
                    and session.bind.dialect.name == 'postgresql':
                # One snapshot for status/events/deliveries: under
                # READ COMMITTED each statement sees a new snapshot,
                # so a racing winner committing between the event
                # read and the delivery count produced the impossible
                # ACTIVE + no close event + one close delivery
                # (CI run 53133172104).  The writer commits all
                # three atomically; the reader must observe them
                # atomically too.
                session.connection(execution_options={
                    'isolation_level': 'REPEATABLE READ'})
            r = session.query(Recommendation).filter_by(asset=symbol).one()
            rows = session.query(RecommendationEvent).filter_by(recommendation_id=r.id).order_by(RecommendationEvent.id).all()
            return (r.status.value, r.stop_loss, [e.event_data for e in rows if e.event_type == 'SL_UPDATED'],
                    [e.event_data for e in rows if e.event_type == 'FINAL_CLOSE'],
                    session.query(PublicationDelivery).filter_by(recommendation_id=r.id, operation='CLOSE').count())
    if phase.startswith('verify-point-'):
        expected = int(phase.rsplit('-', 1)[1])
        status, stop, moves, closes, notices = query()
        assert status == 'ACTIVE' and stop == D(90 + expected) and len(moves) == expected - 9
        assert persisted_checkpoint()['point']['sequence'] == moves[-1]['trailing_resume_seq'] == expected
        assert not closes and not notices
        return
    if phase in ('seed-crash-before', 'seed-crash-after'):
        def before_commit(session):
            # Only interrupt the writer's transaction for the second move.
            for row in session.identity_map.values():
                if isinstance(row, Recommendation):
                    cp = row.__dict__.get('trailing_restart_checkpoint')
                    if cp and cp['point']['sequence'] == 11:
                        if phase == 'seed-crash-before':
                            session.flush()
                            os._exit(73)
                        session.info['exit_after_trailing_commit'] = True
        def after_commit(session):
            if session.info.get('exit_after_trailing_commit'):
                os._exit(74)
        event.listen(Session, 'before_commit', before_commit)
        event.listen(Session, 'after_commit', after_commit)
    if phase == 'verify-race':
        status, stop, moves, closes, n = query()
        assert status == 'CLOSED' and stop == D(101) and len(moves) == 2 and len(closes) == n == 1
        return
    repo = RecommendationRepository()
    notifier = MagicMock()
    life = LifecycleService(repo, notifier, outbox_service=PublicationOutboxService(repo, notifier))
    engine = StrategyEngine(life)
    alert = AlertService(life, SimpleNamespace(get_cached_price=AsyncMock(return_value=None)), repo, engine)
    life.alert_service = alert
    if follower_case:
        notifier.edit_recommendation_card_by_ids = AsyncMock(return_value=True)
        if phase == 'followers-card-failure':
            def refuse_card(*args, **kwargs):
                raise RuntimeError('test: unable to enqueue the card')
            life.outbox_service.enqueue_operation = refuse_card
    if phase == 'followers-targets':
        async def amend_targets():
            with uow.session_scope() as session:
                rid = session.query(Recommendation.id).scalar()
                await life.update_targets_for_user_async(rid, '7911', [
                    # price keeps full Decimal precision; shares are written
                    # at the stored 0.01% precision (finer shares are refused
                    # explicitly at edit, never rounded silently)
                    {'price': '250.12345678', 'close_percent': D('14.12')},
                    {'price': '300', 'close_percent': D('85.88')},
                ], session)
        asyncio.run(amend_targets())
        with uow.independent_read_session() as session:
            rec = session.query(Recommendation).one()
            trades = session.query(UserTrade).order_by(UserTrade.id).all()
            mirrors = session.query(UserTradeEvent).order_by(UserTradeEvent.user_trade_id).all()
            expected = [{'price': '250.12345678', 'close_percent': '14.12'},
                        {'price': '300', 'close_percent': '85.88'}]
            assert rec.targets == expected and [t.targets for t in trades] == [expected] * 2
            assert [(m.user_trade_id, m.event_type, m.event_data['targets']) for m in mirrors] == [
                (t.id, 'SOURCE_TARGETS_UPDATED', expected) for t in trades]
        print('ATOMIC_NESTED_DECIMAL_TARGETS', flush=True)
        return
    completed = threading.Event()
    db_failed = threading.Event()
    pending_read, finish_read = threading.Event(), threading.Event()
    proof_started, finish_proof = threading.Event(), threading.Event()
    outages = threading.Event()
    if db_pause_phase:
        outages.set()
    affected_notices, notices_seen = [], threading.Event()
    if db_pause_phase or bounded_read_probe:
        class PauseLog(logging.Handler):
            def emit(self, record):
                msg = record.getMessage()
                if msg.startswith(('TRAILING_DB_PAUSE ', 'TRAILING_DB_PAUSE_REPLAY_PROVEN ', 'TRAILING_RESTART_GAP_UNRECOVERED ')):
                    affected_notices.append(msg)
                    if msg.startswith('TRAILING_DB_PAUSE '):
                        notices_seen.set()
        logging.getLogger().addHandler(PauseLog())
        level = logging.INFO if (phase == 'db-pause-complete' or hung_read_probe) else logging.WARNING
        logging.getLogger('capitalguard.application.services.alert_service').setLevel(level)
    nominated = threading.Event()
    release = threading.Event()
    exceptions = []
    label = None
    counts = {name: Counter() for name in ('moves', 'flat', 'close')}
    written = set()
    if phase == 'bench':
        def count_statement(conn, cursor, statement, parameters, context, executemany):
            sql = getattr(context.compiled, 'statement', None)
            if label and isinstance(sql, (Insert, Update, Delete)):
                counts[label][f'{type(sql).__name__}:{sql.table.name}'] += 1
                written.add(conn)
        def count_commit(conn):
            if conn in written and label:
                counts[label]['commits_with_dml'] += 1
                written.discard(conn)
        event.listen(uow.engine, 'after_cursor_execute', count_statement)
        event.listen(uow.engine, 'commit', count_commit)
    assert asyncio.run(alert.build_triggers_index())

    deferred_peaks = []
    if phase == 'seed-deferred':
        original_move = life.update_sl_for_user_async
        async def omit_one_write(*args, **kwargs):
            if kwargs.get('new_sl') == D(101):
                deferred_peaks.append(D(kwargs['trailing_state']['highest']))
                return None  # counterexample only: no change to product persistence
            return await original_move(*args, **kwargs)
        life.update_sl_for_user_async = omit_one_write
    original_latest = alert._trailing_latest
    original_refresh = alert.build_triggers_index_preserving_state
    def local_latest(rec_id):
        if db_pause_phase and outages.is_set():
            if hung_read_probe and not pending_read.is_set():
                pending_read.set()
                assert finish_read.wait(10)
            raise RuntimeError('synthetic failure of the current row read')
        return original_latest(rec_id)
    alert._trailing_latest = local_latest
    async def local_refresh():
        if ((db_pause_phase or bounded_read_probe) and outages.is_set()
                and asyncio.current_task() is alert._symbol_workers.get(key)):
            db_failed.set()
            return False
        return await original_refresh()
    alert.build_triggers_index_preserving_state = local_refresh
    sync_gate = periodic_done = None
    parked_read, release_read, arm_park = threading.Event(), threading.Event(), threading.Event()
    if periodic_probe:
        original_sync = alert._run_index_sync
        original_build = alert.build_triggers_index
        original_read = alert._read_trigger_index

        async def scheduled_sync():
            nonlocal sync_gate, periodic_done
            sync_gate, periodic_done = asyncio.Event(), asyncio.Event()
            await sync_gate.wait()
            await original_sync(interval_seconds=.01)  # real periodic path, test clock only

        def read_with_park():
            snapshot = original_read()
            if manual_after_snapshot and arm_park.is_set() and not parked_read.is_set():
                assert snapshot[key][0]['stop_loss'] == D(101)
                parked_read.set()
                assert release_read.wait(5)
            return snapshot

        async def observe_periodic_build():
            built = await original_build()
            if asyncio.current_task() is alert._index_sync_task:
                assert built
                periodic_done.set()
                await asyncio.Future()  # keep the second cycle out of this ordered fixture
            return built

        alert._run_index_sync = scheduled_sync
        alert._read_trigger_index = read_with_park
        alert.build_triggers_index = observe_periodic_build
    observed_order, old_peak_on_next_live, periodic_peak_on_live = [], [], []
    original_evaluate = alert._evaluate_strategy_actions
    async def observe_eval(key, triggers, tick):
        if key == symbol + ':' + market:
            if phase == 'regression-no-write' and tick['agg_id'] == 14:
                current_memory = engine.snapshot_item(1)
                old_peak_on_next_live.append(current_memory is not None and D(current_memory['highest']) >= D(111))
            if periodic_probe and tick['agg_id'] == 14:
                state = engine.snapshot_item(1)
                periodic_peak_on_live.append(D(state['lowest' if short else 'highest']) if state else None)
            observed_order.append(tick['agg_id'])
        return await original_evaluate(key, triggers, tick)
    alert._evaluate_strategy_actions = observe_eval
    if promoted_startup:
        original_prepare = alert._prepare_trailing_restart
        async def observe_prepare(key, point, **kw):
            reason, fence, tape = await original_prepare(key, point, **kw)
            prepare_results.append((kw.get('not_after'), reason, fence is not None, len(tape)))
            return reason, fence, tape
        alert._prepare_trailing_restart = observe_prepare
    original_dispatch = alert._dispatch_actions
    async def dispatch(actions, triggers, **kw):
        if (phase in ('handoff-manual', 'handoff-still-valid', 'handoff-duplicate', 'regression-refresh')
                and not nominated.is_set() and any(isinstance(a, CloseAction) for a in actions)):
            if phase == 'handoff-duplicate':
                assert kw['trailing_point'].sequence == 12 and observed_order == [12]
            else:
                assert kw['trailing_point'].sequence == 13 and observed_order == [12, 13]
            nominated.set()
            assert await asyncio.to_thread(release.wait, 10)
        if phase in ('manual', 'manual-aba') and kw.get('trailing_fence') and any(isinstance(a, CloseAction) for a in actions):
            nominated.set()
            assert await asyncio.to_thread(release.wait, 10)
        return await original_dispatch(actions, triggers, **kw)
    alert._dispatch_actions = dispatch
    original_target = life.process_tp_hit_event
    async def hold_target(*args, **kwargs):
        if phase == 'handoff-target-manual' and kwargs.get('trailing_fence') is not None:
            nominated.set()
            assert await asyncio.to_thread(release.wait, 10)
        return await original_target(*args, **kwargs)
    life.process_tp_hit_event = hold_target

    class OfflinePriceStreamer(PriceStreamer):
        def start(self, loop):
            self.source_client = self.client_for_market(market)
            self.rest_entered, self.release_rest = asyncio.Event(), asyncio.Event()
            self.source_client._rest_get = self.rest
            self.source_client.handler = self.receive
            loop.create_task(self.tape())
        def stop(self):
            pass
        async def receive(self, data):
            await self._handle_price(data, source_market=market)
        async def rest(self, requested_symbol, after, limit):
            if promoted_startup:
                assert requested_symbol == symbol
                if not initial_proof_started.is_set():
                    initial_proof_started.set()
                    assert await asyncio.to_thread(release_initial_proof.wait, 5)
                def price(n):
                    if n == 11:
                        return '111'
                    if n == 12:
                        return '101.5'  # valid before 120, stale close if replayed after 120
                    return '110' if n < 1001 else '120'
                return [{'a':n,'T':stamp+n,'p':price(n)} for n in range(after, min(after+limit,1101))]
            if db_pause_phase:
                if advancing_probe and not proof_started.is_set():
                    proof_started.set()
                    assert await asyncio.to_thread(finish_proof.wait, 10)
                assert requested_symbol == symbol
                through = 1100
                prices = {11:'111', 12:'101.5', 15:'100.5'}
                rows = [{'a':n, 'T':stamp+n, 'p':prices.get(n,'110')}
                        for n in range(after, min(after+limit, through+1))
                        if not (phase == 'db-pause-gap' and n == 16)]
                return rows
            assert requested_symbol == symbol and after == (10 if phase.startswith('deferred-') else 11)
            if gate is not None:
                print('PREFIX_REQUESTED', flush=True)
                for _ in range(200):
                    if Path(gate).exists():
                        break
                    await asyncio.sleep(0.05)
                assert Path(gate).exists()
            if phase == 'buffered-safe':
                self.rest_entered.set()
                await self.release_rest.wait()
            if phase in ('gap', 'deferred-gap'):
                return [{'a': after, 'T': stamp + after, 'p': str(px(111 if after == 11 else 110))}]
            if phase == 'deferred-complete':
                return [{'a': i, 'T': stamp + i, 'p': p} for i, p in [(10, '110'), (11, '111'), (12, '100.5')]]
            middle = {'safe-flat': '109.5', 'target-boundary': '300', 'handoff-manual': '101.5', 'handoff-close': '101.5',
                      'handoff-target': '101.5', 'handoff-still-valid': '101.5', 'handoff-target-manual': '101.5', 'regression-refresh': '101.5', 'regression-no-write': '101.5'}.get(phase, '101.5' if ('safe' in phase or periodic_probe) else '100.5')
            return [{'a': 11, 'T': stamp + 11, 'p': str(px(111))}, {'a': 12, 'T': stamp + 12, 'p': str(px(middle))}]
        async def inject(self, n, price):
            await self.source_client._route_tick({'symbol': symbol, 'agg_id': n, 'venue_ts': stamp+n, 'price': float(px(price))})
        async def drain(self):
            await asyncio.wait_for(alert.price_queue.join(), 8)
            if queue := alert._symbol_queues.get(key):
                await asyncio.wait_for(queue.join(), 8)
        async def emit(self, n, price):
            await self.inject(n, price)
            await self.drain()
        async def tape(self):
            nonlocal label
            try:
                if db_pause_phase or promoted_startup:
                    # The test driver controls ingress and coordinates the pause.
                    return
                if phase == 'bench':
                    await self.emit(10, 109)  # warm channel identity/card refs before counting
                    label = 'moves'
                    for i in range(6):
                        await self.emit(11+i, D(110) + D(i) / D(10000))
                    label = 'flat'
                    for i in range(6):
                        await self.emit(17+i, '110.0005' if i % 2 else 109)
                    label = 'close'
                    await self.emit(23, '99.5')
                    label = None
                elif follower_case:
                    await self.emit(10, D('110.12345678'))
                elif phase == 'seed-unanchored':
                    await self.emit(10, 104)  # new high, candidate 94 cannot improve the existing stop 95
                elif phase.startswith('seed'):
                    await self.emit(10, 110)
                    await self.emit(11, 111)
                    if phase == 'seed-flat':
                        await self.emit(12, '109.5')  # already observed; did not make a stop change
                elif phase == 'unanchored':
                    await self.emit(13, 103)
                elif periodic_probe:
                    from capitalguard.application.services.trailing_restart import latest_event_id
                    def committed_terms():
                        with uow.independent_read_session() as session:
                            rec = session.query(Recommendation).filter_by(asset=symbol).one()
                            return rec.id, latest_event_id(session, rec.id), rec.stop_loss

                    async def edit_after_read():
                        writer = LifecycleService(repo, notifier, outbox_service=PublicationOutboxService(repo, notifier))
                        await writer.update_sl_for_user_async(original[0], None, D(98))
                        after_edit = committed_terms()
                        assert after_edit[1] > original[1] and after_edit[2] == D(98)

                    await self.emit(13, 110)
                    original = committed_terms()
                    restored_peak = 'lowest' if short else 'highest'
                    assert original[2] == px(101) and D(engine.snapshot_item(1)[restored_peak]) == px(111)
                    assert observed_order == [12, 13]
                    assert sync_gate is not None and periodic_done is not None
                    generation = alert._index_generation
                    if do_periodic_cycle:
                        arm_park.set()
                        sync_gate.set()
                        if manual_after_snapshot:
                            assert await asyncio.to_thread(parked_read.wait, 5)
                            try:
                                assert committed_terms() == original
                                await edit_after_read()
                            finally:
                                release_read.set()
                        await asyncio.wait_for(periodic_done.wait(), 5)
                        assert alert._index_generation > generation
                        # The older review head lost valid memory here, even if version did not change.
                        retained_peak = D(engine.snapshot_item(1)[restored_peak])
                    else:
                        retained_peak = D(engine.snapshot_item(1)[restored_peak])
                    if not manual_after_snapshot:
                        assert committed_terms() == original
                        if periodic_manual:
                            await edit_after_read()
                    if periodic_manual:
                        # Both edit timings deliberately leave the worker with a stale published index.
                        assert alert.active_triggers[key][0]['stop_loss'] == D(101)
                    await self.emit(14, '100.5')
                    result = query()
                    if periodic_manual:
                        assert result[:2] == ('ACTIVE', D(98)) and result[3:] == ([], 0), result
                        assert periodic_peak_on_live == [D(100)], periodic_peak_on_live
                    else:
                        assert result[:2] == ('CLOSED', px(101)) and len(result[3]) == result[4] == 1, result
                        assert D(str(result[3][0]['price'])) == px('100.5')
                        assert result[3][0]['venue_crossing']['agg_trade_id'] == '14'
                        assert periodic_peak_on_live == [px(111)], periodic_peak_on_live
                    assert retained_peak == px(111), (retained_peak, query())
                elif phase == 'regression-no-write':
                    await self.emit(13, 110)
                    assert observed_order == [12,13] and query()[:2] == ('ACTIVE', D(101))
                    assert D(engine.snapshot_item(1)['highest']) == D(111)
                    nominated.set()
                    assert await asyncio.to_thread(release.wait, 10)
                    await self.emit(14, '100.5')
                    await self.emit(15, '100.5')
                elif bounded_read_probe:
                    await self.emit(13, '100.5')
                    for _ in range(300):
                        if any('first=13 through=13' in msg for msg in affected_notices):
                            break
                        await asyncio.sleep(.01)
                    if any('first=13 through=13' in msg for msg in affected_notices):
                        await self.emit(14, '100.5')
                        assert query()[:2] == ('ACTIVE', D(98)) and query()[3:] == ([], 0)
                        await self.emit(15, 97)
                elif phase == 'handoff-duplicate':
                    await self.emit(11, 111)
                    await self.emit(12, '100.5')
                    assert query()[:2] == ('ACTIVE', D(98)) and query()[3:] == ([], 0)
                elif phase == 'buffered-safe':
                    await self.inject(13, 110)
                    await asyncio.wait_for(self.rest_entered.wait(), 5)
                    await self.inject(14, 110)
                    await asyncio.wait_for(alert.price_queue.join(), 5)
                    assert observed_order == []
                    assert query()[:2] == ('ACTIVE', D(101))
                    self.release_rest.set()
                    await self.drain()
                    assert observed_order == [12, 13, 14]
                else:
                    live_price = {'gap': '100.5', 'deferred-gap': '100.5', 'handoff-manual': '100.5',
                                  'handoff-close': '100.5', 'handoff-target': '300', 'handoff-still-valid': '97', 'handoff-target-manual': '300'}.get(phase, 110)
                    await self.emit(13, live_price)
                    if phase == 'handoff-manual':
                        active, stop, moves, closes, notices = query()
                        assert (active, stop, closes, notices) == ('ACTIVE', D(98), [], 0), (active, stop, closes, notices)
                        assert len(moves) == 3 and moves[-1]['mode'] == 'MANUAL'
                        assert all(move.get('trailing_resume_seq') != 13 for move in moves)
                        assert persisted_checkpoint()['point']['sequence'] == 11
                    if phase != 'deferred-gap':
                        await self.emit(14, 110)
            except Exception as exc:
                exceptions.append(exc)
            finally:
                completed.set()

    async def no_cache():
        await asyncio.Future()  # No Redis or outbound operations in the fixture
    alert._build_price_streamer = lambda: OfflinePriceStreamer(alert.price_queue, repo)
    alert._price_cache_flush_loop = no_cache
    alert.start()
    if promoted_startup:
        until = time.monotonic() + 8
        while alert.streamer is None or not hasattr(alert.streamer, 'source_client'):
            assert time.monotonic() < until
            time.sleep(.01)
        async def ingress(seq, value):
            await alert.streamer.source_client._route_tick({'symbol':symbol, 'agg_id':seq,
                'venue_ts':stamp+seq, 'price':float(value)})
        def drive(coro):
            return asyncio.run_coroutine_threadsafe(coro, alert._bg_loop).result(8)
        drive(ingress(13, 110))
        assert initial_proof_started.wait(5)
        async def force_promotion():
            for seq in range(14,1101):
                await ingress(seq, 110 if seq < 1001 else 120)
            await alert.price_queue.join()
            q = alert._symbol_queues[key]
            assert 1100-13+1 > q.maxsize and q.qsize() == 0 and q.trailing_check_in_progress
            pause = q.trailing_db_pause
            assert (pause.first, pause.through) == (14,1100)
        drive(force_promotion())
        assert not prepare_results and not observed_order
        assert query()[:2] == ('ACTIVE', D(101)) and query()[3:] == ([],0)
        release_initial_proof.set()
        async def await_resume():
            for _ in range(600):
                if len(observed_order) >= 1089:
                    break
                await asyncio.sleep(.01)
            assert observed_order == list(range(12, 1101)), observed_order[:20]
            await ingress(1101, 111)
            await alert.price_queue.join()
            await alert._symbol_queues[key].join()
        drive(await_resume())
    if db_pause_phase:
        until = time.monotonic() + 5
        while alert._bg_loop is None or alert.streamer is None or not hasattr(alert.streamer, 'source_client'):
            assert time.monotonic() < until
            time.sleep(.01)
        async def ingress(sym, seq, value):
            await alert.streamer.source_client._route_tick({'symbol':sym,'agg_id':seq,'venue_ts':stamp+seq,'price':float(value)})
        def drive(coro):
            return asyncio.run_coroutine_threadsafe(coro, alert._bg_loop).result(10)
        drive(ingress(symbol, 13, 110))
        if hung_read_probe:
            assert pending_read.wait(5) and not db_failed.is_set() and not notices_seen.is_set()
        else:
            assert notices_seen.wait(5) and db_failed.wait(5)
        async def burst():
            for seq in range(14, 1101):
                await ingress(symbol, seq, '100.5' if seq == 15 else 110)
            # Simulate stream controls while the paused symbol is holding more than a full worker queue.
            await alert.price_queue.put({'control':'resync_start', 'symbol':symbol, 'market':market})
            await alert.price_queue.put({'control':'resync_done', 'symbol':symbol, 'market':market})
            await ingress('ETHUSDT', 90, '94.5')
            await alert.price_queue.join()
            if eth_q := alert._symbol_queues.get('ETHUSDT:Futures'):
                await eth_q.join()
            pause = alert._symbol_queues[key].trailing_db_pause
            q = alert._symbol_queues[key]
            assert 1100 - 13 + 1 > q.maxsize
            return pause.first, pause.through, q.qsize(), pause.newest_live['agg_id']
        assert drive(burst()) == ((14 if hung_read_probe else 13), 1100, 0, 1100)
        if hung_read_probe:
            # ETH already passed while the first BTC database read is still pending.
            assert notices_seen.is_set() and not db_failed.is_set() and not finish_read.is_set()
        with uow.independent_read_session() as s:
            other = s.query(Recommendation).filter_by(asset='ETHUSDT').one()
            assert other.status == RecommendationStatusEnum.CLOSED and other.exit_price == D('94.5')
            rid = s.query(Recommendation).filter_by(asset=symbol).one().id
        assert query()[:2] == ('ACTIVE', D(101)) and query()[3:] == ([], 0) and not observed_order
        if phase == 'db-pause-manual':
            manual_writer = LifecycleService(repo, notifier, outbox_service=PublicationOutboxService(repo, notifier))
            asyncio.run(manual_writer.update_sl_for_user_async(rid, None, D(98)))
        if hung_read_probe:
            finish_read.set()
            assert db_failed.wait(5)
        outages.clear()
        if advancing_probe:
            assert proof_started.wait(5)
            async def advance():
                await ingress(symbol, 1101, '100.5')
                await alert.price_queue.join()
                assert alert._symbol_queues[key].trailing_db_pause.through == 1101
            drive(advance())
            finish_proof.set()
        end = 1101 if advancing_probe else 1100
        while not any(f'first=13 through={end}' in msg for msg in affected_notices):
            assert time.monotonic() < until + 10, affected_notices
            time.sleep(.01)
        async def live_check():
            if phase != 'db-pause-complete' and not hung_read_probe:
                await ingress(symbol, end+1, '100.5')
                await alert.price_queue.join()
                if q := alert._symbol_queues.get(key):
                    await q.join()
                if phase == 'db-pause-manual':
                    assert query()[:2] == ('ACTIVE', D(98)) and query()[3:] == ([], 0)
                    await ingress(symbol, 1102, 97)
                    await alert.price_queue.join()
                    if q := alert._symbol_queues.get(key):
                        await q.join()
            else:
                # Wait across the normal event-loop work; no external clock assumptions.
                for _ in range(300):
                    if query()[0] == 'CLOSED':
                        break
                    await asyncio.sleep(.01)
        drive(live_check())
    if bounded_read_probe or phase == 'regression-no-write':
        assert nominated.wait(10)
        with uow.independent_read_session() as s0:
            rid = s0.query(Recommendation).filter_by(asset=symbol).one().id
        if bounded_read_probe:
            manual = LifecycleService(repo, notifier, outbox_service=PublicationOutboxService(repo, notifier))
            asyncio.run(manual.update_sl_for_user_async(rid, None, D(98)))
            outages.set()
        else:
            alert.schedule_rebuild_index = lambda: True  # commit patches stop; rebuild occurs after probe
            asyncio.run(life.update_sl_for_user_async(rid, None, D(98)))
        release.set()
        if bounded_read_probe:
            assert db_failed.wait(5)
            time.sleep(.25)  # probe the original head after the guarded writer and failed rebuild
            assert query()[:2] == ('ACTIVE', D(98)) and query()[3:] == ([], 0), query()
            assert notices_seen.is_set()
            outages.clear()
    if phase in ('manual', 'manual-aba', 'handoff-manual', 'handoff-still-valid', 'handoff-duplicate', 'handoff-target-manual'):
        assert nominated.wait(10)
        with uow.independent_read_session() as s:
            rid = s.query(Recommendation).one().id
        if phase in ('manual', 'handoff-manual', 'handoff-still-valid', 'handoff-duplicate', 'handoff-target-manual'):
            asyncio.run(life.update_sl_for_user_async(rid, None, D(98)))
            assert query()[:2] == ('ACTIVE', D(98))
            if phase.startswith('handoff-'):
                assert query()[3:] == ([], 0)
        else:
            for distance in (D(9), D(10)):
                asyncio.run(life.set_exit_strategy_async(rid, None, 'TRAILING', trailing_value=distance, trailing_unit='price_distance'))
        release.set()
    assert completed.wait(20) and not exceptions, exceptions
    status, stop, moves, closes, notices = query()
    if promoted_startup:
        assert prepare_results == [(None,None,True,1), (13,None,True,1088)], prepare_results
        assert observed_order == list(range(12, 1102)), observed_order[:20]
        assert status == 'ACTIVE' and stop == D(110) and closes == [] and notices == 0
        assert [m.get('trailing_resume_seq') for m in moves] == [10,11,1001]
        print('STARTUP_PROMOTION_ONCE_ORDERED', json.dumps({'checked':prepare_results,
            'first':observed_order[0],'last':observed_order[-1],'count':len(observed_order),
            'stop':str(stop),'close_count':notices,'upgrades':[m.get('trailing_resume_seq') for m in moves]}),flush=True)
    elif periodic_probe:
        print('PERIODIC_REBUILD_KEEPS_TERMS_FENCE', flush=True)
    elif db_pause_phase:
        assert status == 'CLOSED' and len(closes) == notices == 1
        assert sum(msg.startswith('TRAILING_DB_PAUSE ') for msg in affected_notices) == 1
        ev = closes[0]['venue_crossing']
        if phase == 'db-pause-complete' or hung_read_probe:
            assert ev['source'] == 'ORDERED_REPLAY_AGGTRADE' and ev['agg_trade_id'] == '15'
            assert observed_order[:4] == [12, 13, 14, 15] and closes[0]['price'] == 100.5
        elif phase == 'db-pause-gap':
            assert ev['source'] == 'LIVE_AGGTRADE' and ev['agg_trade_id'] == '1101'
            assert observed_order == [1101] and any('SOURCE_PREFIX_UNPROVEN' in msg for msg in affected_notices)
        elif advancing_probe:
            assert ev['source'] == 'LIVE_AGGTRADE' and ev['agg_trade_id'] == '1102'
            assert observed_order == [1102] and any('INGRESS_ADVANCED_OUTSIDE_PROOF' in msg for msg in affected_notices)
        else:
            assert ev['source'] == 'LIVE_AGGTRADE' and ev['agg_trade_id'] == '1102'
            assert observed_order == [1101,1102] and stop == D(98) and closes[0]['price'] == 97
            assert any('NO_DURABLE_ANCHOR' in msg for msg in affected_notices)
        print('ISOLATED_BOUNDED_PAUSE_ONE_CLOSE', json.dumps(affected_notices), flush=True)
    elif bounded_read_probe:
        assert status == 'CLOSED' and stop == D(98) and len(closes) == notices == 1
        assert closes[0]['price'] == 97 and closes[0]['venue_crossing']['agg_trade_id'] == '15'
        assert observed_order == [12,13,14,15]  # 13 rejected; the uncertified version cannot claim its effect
        assert len(moves) == 3 and moves[-1]['mode'] == 'MANUAL'
        assert any('TRAILING_DB_PAUSE ' in msg for msg in affected_notices)
        print('INDEX_FAILURE_DOES_NOT_REEVALUATE_STALE_STOP', flush=True)
    elif phase == 'regression-no-write':
        assert status == 'ACTIVE' and stop == D(98) and not closes and notices == 0, (status, stop, moves, closes, notices)
        assert len(moves) == 3 and moves[-1]['mode'] == 'MANUAL'
        assert persisted_checkpoint()['point']['sequence'] == 11
        assert old_peak_on_next_live == [False]
        print('NO_WRITING_FIRST_LIVE_DOES_NOT_DROP_FENCE', flush=True)
    elif follower_case:
        expect_stop = D('100.12345678')
        with uow.independent_read_session() as session:
            trades = session.query(UserTrade).order_by(UserTrade.id).all()
            events = session.query(UserTradeEvent).order_by(UserTradeEvent.user_trade_id).all()
            deliveries = session.query(PublicationDelivery).order_by(PublicationDelivery.id).all()
            stored = (status, stop, [t.stop_loss for t in trades])
            assert stored == ('ACTIVE', expect_stop, [expect_stop] * 2), stored
            assert len(moves) == 1 and D(moves[0]['new']) == expect_stop and moves[0]['mode'] == 'TRAILING'
            source_events = [e for e in events if e.event_type == 'SOURCE_SL_UPDATED']
            assert [e.user_trade_id for e in source_events] == [t.id for t in trades]
            events = source_events
            assert all(e.event_type == 'SOURCE_SL_UPDATED' and
                       {k: e.event_data.get(k) for k in
                        ('source_recommendation_id', 'mode', 'stop_loss', 'new')} ==
                       {'source_recommendation_id': t.source_recommendation_id,
                        'mode': 'TRAILING', 'stop_loss': str(expect_stop), 'new': str(expect_stop)}
                       for e, t in zip(events, trades))  # C adds trailing-notice reference fields
            if phase == 'followers-card-failure':
                # Failing every enqueue cannot roll back the source/follower
                # move; private notices leave durable intents instead.
                assert deliveries == []
                intents = [e for e in session.query(UserTradeEvent).all()
                           if e.event_type == 'PRIVATE_NOTICE_INTENT']
                assert len(intents) == 2
                assert all(e.event_data['private_notice_intent']['state'] == 'pending'
                           for e in intents)
            else:
                # Outputs-C: live reply + analyst/follower private notices
                # + card update, all durable in the one box.
                assert [(d.operation, d.status) for d in deliveries] == [
                    ('REPLY', 'PENDING'), ('FOLLOWER_NOTICE', 'PENDING'),
                    ('FOLLOWER_NOTICE', 'PENDING'), ('FOLLOWER_NOTICE', 'PENDING'),
                    ('UPDATE', 'PENDING')]
                update = deliveries[-1]
                delivery_id = update.id
                entity = repo._to_entity(repo.get(session, update.recommendation_id))
        if phase == 'followers':
            result = asyncio.run(life.outbox_service._deliver_one(delivery_id, entity))
            assert result['bucket'] == 'success', result
            notifier.edit_recommendation_card_by_ids.assert_awaited_once()
            edit_args = notifier.edit_recommendation_card_by_ids.await_args.args
            assert edit_args[:2] == (-1009990001, 20) and edit_args[2].stop_loss.value == expect_stop
            with uow.independent_read_session() as session:
                delivery = session.get(PublicationDelivery, delivery_id)
                assert (delivery.status, delivery.attempts, delivery.telegram_message_id) == ('SENT', 1, 20)
        else:
            notifier.edit_recommendation_card_by_ids.assert_not_awaited()
        assert closes == [] and notices == 0   # no extra channel reply or close
        print('ATOMIC_FOLLOWER_STOPS_' + phase.upper(), flush=True)
    elif phase == 'bench':
        assert status == 'CLOSED' and stop == D('100.0005') and len(moves) == 7 and len(closes) == notices == 1
        assert closes[0]['venue_crossing']['agg_trade_id'] == '23'
        print(json.dumps({'measurements': counts, 'outbox_close_rows': notices, 'stop_moves': len(moves),
                          'final_stop': str(stop), 'exit_price': closes[0]['price'],
                          'event_json_bytes': sum(len(json.dumps(m, separators=(',', ':')).encode()) for m in moves[1:]),
                          'current_checkpoint_json_bytes': (len(json.dumps(cp, separators=(',', ':')).encode())
                                                            if (cp := persisted_checkpoint()) is not None else 0)}, sort_keys=True), flush=True)
    elif phase in ('seed-unanchored', 'unanchored'):
        assert status == 'ACTIVE' and stop == D(95) and not closes and not notices and not moves
        expected_peak = D(104) if phase.startswith('seed') else D(103)
        assert D(engine.snapshot_item(1)['highest']) == expected_peak
        print(f'UNANCHORED_PEAK_{expected_peak}', flush=True)
    elif phase == 'seed-deferred':
        assert status == 'ACTIVE' and stop == D(100) and len(moves) == 1 and not closes and not notices
        assert deferred_peaks == [D(111)]
        assert moves[-1]['trailing_resume_seq'] == persisted_checkpoint()['point']['sequence'] == 10
        print('DEFERRED_FIXTURE_PERSISTED_ONLY_100', flush=True)
    elif phase == 'deferred-gap':
        assert status == 'ACTIVE' and stop == D(100) and len(moves) == 1 and not closes and not notices
        print('SAME_GAP_AND_LIVE_PRICE_BUT_DEFERRED_STOP_MISSES_CLOSE', flush=True)
    elif phase.startswith('seed'):
        assert status == 'ACTIVE' and stop == px(101) and not closes and notices == 0 and len(moves) == 2
        cp = persisted_checkpoint()
        assert moves[-1]['trailing_resume_seq'] == cp['point']['sequence'] == 11 and D(cp['highest']) == max(D(100), px(111)) and D(cp['lowest']) == min(D(100), px(111))
        print('SEED_PERSISTED', flush=True)
    elif 'safe' in phase:
        assert status == 'ACTIVE' and stop == px(101) and not closes and notices == 0
        state = engine.snapshot_item(1)
        assert D(state['highest']) == max(D(100), px(111)) and D(state['lowest']) == min(D(100), px(111))
        print('OPEN_WITH_PEAK', flush=True)
    elif phase in ('manual', 'manual-aba', 'handoff-manual', 'handoff-duplicate'):
        assert status == 'ACTIVE' and not closes and notices == 0
        if phase in ('manual', 'handoff-manual', 'handoff-duplicate'):
            if phase == 'handoff-duplicate':
                assert observed_order == [12, 12]
            if phase == 'handoff-manual':
                assert observed_order[:3] == [12, 13, 13]  # same tick, once retried against current terms
            assert any(e.get('mode') == 'MANUAL' and D(e['new']) == D(98) for e in moves)
        else:
            assert persisted_checkpoint() is None
            assert len(moves) == 2 and stop == D(101)
        print('STALE_REPLAY_REFUSED', flush=True)
    elif phase == 'handoff-still-valid':
        assert status == 'CLOSED' and stop == D(98) and len(closes) == notices == 1
        assert closes[0]['price'] == 97 and closes[0]['venue_crossing']['agg_trade_id'] == '13'
        assert observed_order[:3] == [12, 13, 13]
        print('ONE_LIVE_CLOSE_AFTER_REFRESH', flush=True)
    elif phase in ('handoff-target', 'handoff-target-manual'):
        if phase == 'handoff-target-manual':
            assert observed_order[:3] == [12, 13, 13]  # target refused under lock and evaluated again live
        assert status == 'CLOSED' and len(closes) == notices == 1
        with uow.independent_read_session() as session:
            assert session.query(RecommendationEvent).filter_by(event_type='TP1_HIT').count() == 1
        print('ONE_LIVE_TARGET_CLOSE', flush=True)
    elif phase == 'target-boundary':
        assert status == 'ACTIVE' and stop == D(101) and not closes and notices == 0
        print('TARGET_BOUNDARY_FALLBACK', flush=True)
    elif gate is not None and str(
            alert.__dict__.get('_evaluation_checkpoint_outcomes', {})
            .get(key, '')).startswith('lease_held:'):
        # Two-worker race loser: fenced by the winner's lease before
        # evaluating, so it wrote nothing and cannot promise the
        # winner has committed yet at its own final read (the exact
        # CI exit-1: lease held, then CLOSED/notices assertion while
        # the winner was still committing).  Prove the fence itself
        # -- blocked, no grant, seed moves only, and either the
        # pre-close or the winner's one-close state, never a second
        # close -- and let verify-race prove the final one close.
        assert key in alert._evaluation_checkpoint_blocked
        assert key not in alert._lease_grants()
        assert stop == px(101) and len(moves) == 2
        assert (status, len(closes), notices) in (
            ('ACTIVE', 0, 0), ('CLOSED', 1, 1)), (status, closes, notices)
        print('LEASE_HELD_FENCED', flush=True)
    else:
        assert status == 'CLOSED' and stop == px(101) and len(closes) == notices == 1
        crossing = closes[0]['venue_crossing']
        expected = ('LIVE_AGGTRADE', '13') if phase in ('gap', 'handoff-close') else ('ORDERED_REPLAY_AGGTRADE', '12')
        assert (crossing['source'], crossing['agg_trade_id']) == expected
        print('ONE_CLOSE_' + crossing['source'], flush=True)
    os._exit(0)  # simulate process restart without transferring any in-memory state


@pytest.fixture(scope='module')
def pg_server(tmp_path_factory):
    pgserver = pytest.importorskip('pgserver')
    pytest.importorskip('psycopg')
    from sqlalchemy import create_engine
    root = tmp_path_factory.mktemp('product-trailing-pg')
    server = pgserver.get_server(root, cleanup_mode='stop')
    url = make_url(server.get_uri()).set(drivername='postgresql+psycopg')
    assert not url.host and Path(url.query['host']).is_relative_to(root)
    engine = create_engine(url, isolation_level='AUTOCOMMIT')
    try:
        yield url, engine
    finally:
        engine.dispose()
        server.cleanup()


def child_args(target, phase, stamp, gate=None):
    args = [sys.executable, str(Path(__file__).resolve()), target, phase, str(stamp)]
    return args + [str(gate)] if gate is not None else args


ENV = {'PATH': os.environ.get('PATH', ''), 'PYTHONPATH': 'src:.'}


def expire_lease_before_restart(target):
    """Simulate the crashed incarnation's lease TTL passing in the
    database clock before the restart incarnation starts.

    The seed child exits via os._exit (crash, no stop/release), so
    its path lease stays active: a restart must not steal it from
    a possibly-live owner, and takeover is lawful only after
    expiry/release (worker-lease contract, same DB-clock expiry
    the checkpoint crash-replay suite uses).  Expiring here is
    the passage of that TTL, not a weakening of any assertion:
    every phase assertion below is unchanged."""
    from sqlalchemy import create_engine, inspect, text
    url = target if target.startswith('postgresql') else f'sqlite:///{target}'
    engine = create_engine(url)
    try:
        if not inspect(engine).has_table('path_leases'):
            return
        past = ("CURRENT_TIMESTAMP - interval '1 second'"
                if engine.dialect.name == 'postgresql'
                else "datetime('now', '-1 second')")
        with engine.begin() as conn:
            conn.execute(text(
                f'UPDATE path_leases SET expires_at = {past}'))
    finally:
        engine.dispose()


def run(target, phase, stamp):
    if not phase.startswith(('seed', 'bench', 'followers', 'verify')):
        expire_lease_before_restart(target)
    proc = subprocess.run(child_args(target, phase, stamp), env=ENV, text=True, capture_output=True, timeout=30)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    return proc.stdout, proc.stderr


@pytest.mark.parametrize('phase, expected', [('cross', 'ONE_CLOSE_ORDERED_REPLAY_AGGTRADE'),
    ('safe', 'OPEN_WITH_PEAK'), ('gap', 'ONE_CLOSE_LIVE_AGGTRADE'), ('manual', 'STALE_REPLAY_REFUSED')])
def test_sqlite_real_engine_startup(tmp_path, phase, expected):
    target = str(tmp_path / 'local.db')
    stamp = int(time.time() * 1000) + 30000
    assert 'SEED_PERSISTED' in run(target, 'seed', stamp)[0]
    out, err = run(target, phase, stamp)
    assert expected in out
    if phase in ('gap', 'manual', 'manual-aba', 'target-boundary', 'handoff-manual', 'handoff-still-valid', 'handoff-duplicate', 'handoff-target-manual'):
        assert 'TRAILING_RESTART_GAP_UNRECOVERED' in err


@pytest.fixture
def pg_target(pg_server):
    url, engine = pg_server
    db = 'cg_test_restart_' + os.urandom(8).hex()
    with engine.connect() as admin:
        admin.exec_driver_sql(f'CREATE DATABASE {db}')
    try:
        yield url.set(database=db).render_as_string(hide_password=False)
    finally:
        with engine.connect() as admin:
            admin.exec_driver_sql(f'DROP DATABASE {db} WITH (FORCE)')


@pytest.mark.parametrize('phase, expected', [('cross', 'ONE_CLOSE_ORDERED_REPLAY_AGGTRADE'),
    ('safe-short', 'OPEN_WITH_PEAK'), ('cross-short', 'ONE_CLOSE_ORDERED_REPLAY_AGGTRADE'),
    ('gap', 'ONE_CLOSE_LIVE_AGGTRADE'), ('manual', 'STALE_REPLAY_REFUSED'),
    ('manual-aba', 'STALE_REPLAY_REFUSED'), ('cross-spot', 'ONE_CLOSE_ORDERED_REPLAY_AGGTRADE'),
    ('target-boundary', 'TARGET_BOUNDARY_FALLBACK'), ('buffered-safe', 'OPEN_WITH_PEAK'),
    ('handoff-manual', 'STALE_REPLAY_REFUSED'), ('handoff-close', 'ONE_CLOSE_LIVE_AGGTRADE'),
    ('handoff-target', 'ONE_LIVE_TARGET_CLOSE'), ('handoff-still-valid', 'ONE_LIVE_CLOSE_AFTER_REFRESH'),
    ('handoff-duplicate', 'STALE_REPLAY_REFUSED'), ('handoff-target-manual', 'ONE_LIVE_TARGET_CLOSE')])
def test_pg_real_engine_startup(pg_target, phase, expected):
    stamp = int(time.time() * 1000) + 30000
    assert 'SEED_PERSISTED' in run(pg_target, 'seed-short' if 'short' in phase else 'seed-spot' if 'spot' in phase else 'seed', stamp)[0]
    out, err = run(pg_target, phase, stamp)
    assert expected in out
    if phase in ('gap', 'manual', 'manual-aba', 'target-boundary', 'handoff-manual', 'handoff-still-valid', 'handoff-duplicate'):
        assert 'TRAILING_RESTART_GAP_UNRECOVERED' in err


@pytest.mark.parametrize('phase', ['followers', 'followers-card-failure'])
def test_pg_trailing_move_commits_both_followers_and_keeps_card_failure_isolated(pg_target, phase):
    out, err = run(pg_target, phase, int(time.time() * 1000) + 30000)
    assert 'ATOMIC_FOLLOWER_STOPS_' + phase.upper() in out
    if phase == 'followers-card-failure':
        assert 'Stop edit COMMITTED; channel card update failed' in err


def test_pg_source_target_edit_persists_nested_decimal_for_both_followers(pg_target):
    out, _ = run(pg_target, 'followers-targets', int(time.time() * 1000) + 30000)
    assert 'ATOMIC_NESTED_DECIMAL_TARGETS' in out


@pytest.mark.parametrize('phase', ['cross', 'handoff-close'])
def test_pg_workers_race_on_existing_writer(pg_target, tmp_path, phase):
    stamp = int(time.time() * 1000) + 30000
    run(pg_target, 'seed', stamp)
    # Restart takeover is lawful only after the crashed seed
    # incarnation's lease expires in the database clock; the two
    # racers then race the CAS acquisition itself.
    expire_lease_before_restart(pg_target)
    gate = tmp_path / 'release'
    processes = []
    try:
        for _ in range(2):
            p = subprocess.Popen(child_args(pg_target, phase, stamp, gate), env=ENV, text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            processes.append(p)
            with selectors.DefaultSelector() as selector:
                selector.register(p.stdout, selectors.EVENT_READ)
                assert selector.select(timeout=10) and p.stdout.readline().strip() == 'PREFIX_REQUESTED'
        gate.touch()
        outputs = [p.communicate(timeout=30) for p in processes]
        assert [p.returncode for p in processes] == [0, 0], outputs
        # Exactly one racer owns the path: the loser is fenced by
        # name (lease held / stale terms), never a second writer;
        # verify-race below proves one close and two moves total.
        # The lease-held loser is a first-class race result (it
        # proves its own fence in-child), not a failed close.
        markers = [out.strip() for out, _ in outputs]
        assert all(marker.startswith('ONE_CLOSE_')
                   or marker == 'LEASE_HELD_FENCED'
                   for marker in markers), outputs
        assert any(marker.startswith('ONE_CLOSE_') for marker in markers), outputs
        assert any('TERMS_VERSION_CHANGED' in err or 'SCOPE_VERSION_CHANGED' in err
                   or 'lease held by' in err for _, err in outputs)
        run(pg_target, 'verify-race', stamp)
    finally:
        for p in processes:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=10)


@pytest.mark.parametrize('seed_phase, recovery, result', [
    ('seed-flat', 'safe-flat', 'OPEN_WITH_PEAK'),
    ('seed-unanchored', 'unanchored', 'UNANCHORED_PEAK_103'),
])
def test_pg_no_stop_move_before_restart(pg_target, seed_phase, recovery, result):
    stamp = int(time.time() * 1000) + 30000
    out, _ = run(pg_target, seed_phase, stamp)
    assert ('UNANCHORED_PEAK_104' if seed_phase == 'seed-unanchored' else 'SEED_PERSISTED') in out
    out, err = run(pg_target, recovery, stamp)
    assert result in out
    if recovery == 'unanchored':
        assert 'NO_DURABLE_ANCHOR' in err


def test_recovery_does_not_add_dml_statements_or_remove_existing_writes(tmp_path):
    out, _ = run(str(tmp_path / 'measure.db'), 'bench', int(time.time() * 1000) + 30000)
    data = json.loads(out)
    # Outputs-C: grouped/superseded notices and identity refs change the
    # write shape (fewer delivery inserts and commits, catalog/ref rows).
    assert data['measurements']['moves'] == {
        'Insert:channel_catalog': 1, 'Insert:publication_deliveries': 3,
        'Insert:recommendation_channel_refs': 1,
        'Insert:recommendation_events': 12,
        'Insert:scoped_identity_counters': 2,
        'Update:recommendations': 6, 'commits_with_dml': 7,
    }
    assert data['measurements']['flat'] == {} and data['outbox_close_rows'] == 1


@pytest.mark.parametrize('coverage, marker', [
    ('gap', 'SAME_GAP_AND_LIVE_PRICE_BUT_DEFERRED_STOP_MISSES_CLOSE'),
    ('complete', 'ONE_CLOSE_ORDERED_REPLAY_AGGTRADE'),
])
def test_pg_deferring_effect_depends_on_source_coverage(pg_target, coverage, marker):
    stamp = int(time.time() * 1000) + 30000
    assert 'DEFERRED_FIXTURE_PERSISTED_ONLY_100' in run(pg_target, 'seed-deferred', stamp)[0]
    out, err = run(pg_target, 'deferred-' + coverage, stamp)
    assert marker in out
    assert ('SOURCE_PREFIX_UNPROVEN' in err) is (coverage == 'gap')


@pytest.mark.parametrize('phase, returncode, expected', [('seed-crash-before', 73, 10), ('seed-crash-after', 74, 11)])
def test_pg_checkpoint_and_upgrade_are_one_transaction(pg_target, phase, returncode, expected):
    stamp = int(time.time() * 1000) + 30000
    p = subprocess.run(child_args(pg_target, phase, stamp), env=ENV, text=True, capture_output=True, timeout=30)
    assert p.returncode == returncode, (p.stdout, p.stderr)
    run(pg_target, f'verify-point-{expected}', stamp)


def test_pg_migration_adds_nullable_jsonb_and_refuses_lossy_downgrade(pg_target):
    from importlib.util import module_from_spec, spec_from_file_location
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine
    spec = spec_from_file_location('local_trailing_cp_migration', Path('alembic/versions/20261218_trailing_restart_checkpoint.py'))
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine(pg_target)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql('CREATE TABLE recommendations (id integer PRIMARY KEY, stop_loss numeric(20,8))')
            conn.exec_driver_sql('INSERT INTO recommendations (id, stop_loss) VALUES (1, 95)')
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
            assert conn.exec_driver_sql('SELECT pg_typeof(trailing_restart_checkpoint)::text, trailing_restart_checkpoint FROM recommendations').one() == ('jsonb', None)
            assert conn.exec_driver_sql('SELECT stop_loss FROM recommendations WHERE id=1').scalar_one() == D(95)
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()  # empty checkpoint permits a clean rollback
                migration.upgrade()
            conn.exec_driver_sql("UPDATE recommendations SET trailing_restart_checkpoint = '{\"schema\":1}'::jsonb WHERE id=1")
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)), pytest.raises(RuntimeError, match='Refusing to remove'):
                migration.downgrade()
            assert conn.exec_driver_sql('SELECT trailing_restart_checkpoint FROM recommendations').scalar_one() == {'schema': 1}
    finally:
        engine.dispose()


@pytest.mark.parametrize('phase', ['db-pause-complete', 'db-pause-gap', 'db-pause-manual',
                                   'db-pause-pending-read', 'db-pause-advancing'])
def test_pg_trailing_db_pause_bounds_and_resume(pg_target, phase):
    stamp = int(time.time() * 1000) + 30000
    run(pg_target, 'seed', stamp)
    out, err = run(pg_target, phase, stamp)
    assert 'ISOLATED_BOUNDED_PAUSE_ONE_CLOSE' in out
    assert out.count('TRAILING_DB_PAUSE scope=BTCUSDT:Futures') == 1

@pytest.mark.parametrize('phase, witness', [
    ('regression-refresh', 'INDEX_FAILURE_DOES_NOT_REEVALUATE_STALE_STOP'),
    ('regression-no-write', 'NO_WRITING_FIRST_LIVE_DOES_NOT_DROP_FENCE'),
])
def test_pg_trailing_guard_regressions(pg_target, phase, witness):
    stamp = int(time.time() * 1000) + 30000
    run(pg_target, 'seed', stamp)
    out, _ = run(pg_target, phase, stamp)
    assert witness in out

@pytest.mark.parametrize('phase', ['periodic-clean', 'periodic-clean-short', 'periodic-manual-after-sync',
    'periodic-manual-during-read', 'periodic-without-sync-clean', 'periodic-without-sync-manual'])
def test_pg_periodic_rebuild_keeps_trailing_terms_fence(pg_target, phase):
    stamp = int(time.time() * 1000) + 30000
    run(pg_target, 'seed-short' if 'short' in phase else 'seed', stamp)
    out, _ = run(pg_target, phase, stamp)
    assert 'PERIODIC_REBUILD_KEEPS_TERMS_FENCE' in out

def test_pg_successful_startup_queue_promotion_resumes_one_ordered_tape(pg_target):
    stamp = int(time.time() * 1000) + 30000
    run(pg_target, 'seed', stamp)
    out, _ = run(pg_target, 'startup-success-overflow', stamp)
    assert 'STARTUP_PROMOTION_ONCE_ORDERED' in out
    print(out.strip())

if __name__ == '__main__':
    _, path, phase, stamp, *gate = sys.argv
    child(path, phase, int(stamp), *gate)
