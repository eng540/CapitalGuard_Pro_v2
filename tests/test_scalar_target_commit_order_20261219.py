"""Commit-order proofs against the scalar evaluator/production lifecycle with disposable PostgreSQL."""
import asyncio
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
import os
from pathlib import Path
import subprocess
import sys
import threading
from unittest.mock import MagicMock

import pytest
from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from tests.test_trailing_startup_product_20261218 import pg_server, pg_target  # noqa: F401


def child(url, phase):
    checked = make_url(url)
    assert not checked.host and checked.database.startswith('cg_test_restart_')
    # Same disposable-cluster proof as the trailing harness (shared
    # pg_server fixture): socket dir name, not a fixed /tmp prefix,
    # so an in-tree basetemp is not rejected by every child.
    socket_dir = Path(checked.query['host'])
    assert (socket_dir.name.startswith('product-trailing-pg')
            and socket_dir.name.removeprefix('product-trailing-pg').isdigit())
    os.environ.update(DATABASE_URL=url, ENV='test', TELEGRAM_BOT_TOKEN='123:fake_token')
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
    from capitalguard.application.strategy.engine import StrategyEngine
    from capitalguard.infrastructure.db import uow
    from capitalguard.infrastructure.db.models import (ExitStrategyEnum, PublicationDelivery, PublishedMessage,
        Recommendation, RecommendationEvent, RecommendationStatusEnum, UserTrade, UserTradeEvent, UserTradeStatusEnum)
    from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

    terminal = phase in {'terminal-final-target', 'terminal-full-partial'}
    slot_check = phase.startswith('protected-hit-')
    tp1, tp2 = {'price':'110','close_percent':100 if phase == 'terminal-full-partial' else 40}, {'price':'140','close_percent':60}
    if phase in ('edit-first-predecessor', 'edit-first-zero-predecessor'):
        tp1 = {**tp1, 'price':'150', 'close_percent':0 if phase == 'edit-first-zero-predecessor' else 40}
    if phase == 'capped-declared-share':
        tp1, tp2 = {**tp1, 'close_percent':70}, {**tp2, 'close_percent':30}
    if phase == 'protected-hit-rounded-price-alias':
        tp1 = {**tp1, 'price':'110.000000000000001'}
    if phase == 'protected-hit-recorded-zero':
        tp1, tp2 = {**tp1, 'close_percent':0}, {**tp2, 'close_percent':100}
    targets = [tp1] if terminal or phase == 'edit-first-added-later' else [tp1, tp2]
    if phase == 'protected-hit-legacy-native-ambiguous':
        tp2 = {'price':'110','close_percent':30}
        targets = [tp1, tp2, {'price':'140','close_percent':30}]
    follower_id = None
    uow.create_tables()
    with uow.session_scope() as session:
        owner = UserRepository(session).find_or_create(telegram_id=5021, first_name='Offline')
        rec = Recommendation(analyst_id=owner.id, asset='BTCUSDT', market='Futures', side='LONG', entry=D(100),
            stop_loss=D(95), targets=targets, status=RecommendationStatusEnum.ACTIVE,
            open_size_percent=D(100), exit_strategy=ExitStrategyEnum.CLOSE_AT_FINAL_TP)
        session.add(rec)
        session.flush()
        rid = rec.id
        session.add(PublishedMessage(recommendation_id=rid, telegram_channel_id=-1005021, telegram_message_id=7))
        if phase.startswith('protected-hit-legacy-'):
            hit = {'mode':'AUTO','price':110.0}
            partial = {**hit,'lifecycle_close_percent':40.0}
            if phase.startswith('protected-hit-legacy-native-'):
                rec.native_order_kind = 'LIMIT'
                rec.native_acceptance_revision = 'offline-native-terms'
                hit = {'mode':'NATIVE_LIMIT','price':110.0,'contract_price':'110','revision':'offline-native-terms',
                       'sequence':8,'venue_ts_ms':1890000000000}
                if phase == 'protected-hit-legacy-native-missing-link':
                    hit.pop('sequence')
                partial = {**hit,'price':'110','original_close_percent':'40','lifecycle_close_percent':40.0}
                if phase == 'protected-hit-legacy-native-rounded-share':
                    partial['original_close_percent'] = 40.0  # rounded projection is not exact text proof
            if phase == 'protected-hit-legacy-auto-unrelated':
                from capitalguard.domain.scalar_crossing import scalar_crossing_fields
                hit.update(scalar_crossing_fields(None))
            session.add(RecommendationEvent(recommendation_id=rid, event_type='TP1_HIT', event_data=hit))
            if phase == 'protected-hit-legacy-interleaved':
                session.add(RecommendationEvent(recommendation_id=rid, event_type='TP_UPDATED', event_data={'mode':'MANUAL'}))
            if phase not in ('protected-hit-legacy-missing-share', 'protected-hit-legacy-auto-unrelated'):
                rec.open_size_percent = D(60)
                session.add(RecommendationEvent(recommendation_id=rid, event_type='PARTIAL', event_data=partial))
            if phase == 'protected-hit-legacy-native-ambiguous':
                rec.open_size_percent = D(30)
                session.add(RecommendationEvent(recommendation_id=rid, event_type='TP2_HIT', event_data=hit))
                session.add(RecommendationEvent(recommendation_id=rid, event_type='PARTIAL',
                    event_data={**partial, 'original_close_percent':'30', 'lifecycle_close_percent':30.0}))
        if terminal:
            user = UserRepository(session).find_or_create(telegram_id=5022, first_name='Offline follower')
            follower = UserTrade(user_id=user.id, source_recommendation_id=rid, source_type='TRACKED_RECOMMENDATION',
                asset='BTCUSDT', side='LONG', entry=D(100), stop_loss=D(95), targets=targets,
                status=UserTradeStatusEnum.ACTIVATED, activated_at=datetime.now(timezone.utc), open_size_percent=D(100))
            session.add(follower)
            session.flush()
            follower_id = follower.id

    notifications = []
    repo, notifier = RecommendationRepository(), MagicMock()
    async def offline_private(recipient, text):
        notifications.append((recipient, text, db()[0]))
    notifier.send_private_text = offline_private
    outbox = PublicationOutboxService(repo, notifier)
    lifecycle = LifecycleService(repo, notifier, outbox_service=outbox)
    editor = LifecycleService(repo, notifier, outbox_service=outbox)
    alert = AlertService(lifecycle, MagicMock(), repo, StrategyEngine(lifecycle))
    assert asyncio.run(alert.build_triggers_index())
    old = alert.active_triggers['BTCUSDT:Futures'][0]

    def db():
        with uow.independent_read_session() as session:
            rec = session.get(Recommendation, rid)
            events = [(e.id, e.event_type, e.event_data) for e in session.query(RecommendationEvent)
                .filter_by(recommendation_id=rid).order_by(RecommendationEvent.id)]
            deliveries = [(d.operation, d.payload_json['text']) for d in session.query(PublicationDelivery)
                .filter(PublicationDelivery.recommendation_id == rid, PublicationDelivery.operation.in_(('REPLY','CLOSE')))
                .order_by(PublicationDelivery.id)]
            return rec.status.value, rec.open_size_percent, rec.exit_price, rec.targets, events, deliveries

    def edit(targets):
        async def apply():
            with uow.session_scope() as session:
                await editor.update_targets_for_user_async(rid, '5021', targets, session)
        asyncio.run(apply())

    def manual_close():
        asyncio.run(editor.close_recommendation_async(rid, '5021', D(125)))

    def effect(snapshot):
        return [(kind, payload) for _, kind, payload in snapshot[4] if kind in {'TP1_HIT','PARTIAL','FINAL_CLOSE'}]

    async def evaluate(trigger, price):
        assert (await alert._evaluate_core_triggers(trigger, D(price), D(price), D(price))) == []

    marked, release = threading.Event(), threading.Event()
    if phase == 'capped-declared-share':
        from capitalguard.application.services.scalar_target_terms import HIT_TARGET_CHANGED, require_preserved_hit_targets
        async def reduce_before_target():
            with uow.session_scope() as session:
                await editor.partial_close_async(rid,'5021',D(40),D(105),session,triggered_by='MANUAL')
        asyncio.run(reduce_before_target())
        assert db()[:3] == ('ACTIVE',D(60),None)
        asyncio.run(evaluate(old,110))
        ended = db()
        assert ended[:3] == ('CLOSED',D(0),D(110)) and ended[3][0]['close_percent'] == 70
        hit = next(payload for _,kind,payload in ended[4] if kind=='TP1_HIT')
        assert [(kind,data.get('lifecycle_close_percent')) for kind,data in effect(ended)] == [
            ('PARTIAL',40),('TP1_HIT',None),('PARTIAL',60),('FINAL_CLOSE',None)]
        assert ended[4][-1][2]['reason'] == 'PARTIAL_FINAL'
        assert D(hit['scalar_target_commit']['declared_close_percent']) == 70
        assert D(hit['scalar_target_commit']['partial_close_percent']) == 60
        later = {**tp2,'price':'145'}
        with uow.independent_read_session() as session:
            events = session.query(RecommendationEvent).filter_by(recommendation_id=rid).all()
            require_preserved_hit_targets(events,[tp1,later])
            with pytest.raises(ValueError,match=HIT_TARGET_CHANGED):
                require_preserved_hit_targets(events,[{**tp1,'close_percent':60},later])
        # Existing lifecycle contract: closed records still refuse any target edit.
        for replacement in ([tp1,later],[{**tp1,'close_percent':60},later]):
            with pytest.raises(ValueError, match='Closed'):
                edit(replacement)
            assert db() == ended
    elif slot_check:
        def edit_snapshot():
            with uow.independent_read_session() as session:
                row = session.get(Recommendation, rid)
                deliveries = session.query(PublicationDelivery).filter_by(recommendation_id=rid).order_by(PublicationDelivery.id)
                return db(), row.updated_at, [(d.id, d.operation, d.payload_json) for d in deliveries]

        if not phase.startswith('protected-hit-legacy-'):
            asyncio.run(evaluate(old, D(tp1['price'])))
        if phase == 'protected-hit-legacy-auto-unrelated':
            # Not a production call path: use the real partial writer to create a separate
            # effect and prove identical price/mode/empty provenance is not a target link.
            async def unrelated():
                with uow.session_scope() as session:
                    await lifecycle.partial_close_async(rid,'5021',D(25),D(110),session,triggered_by='AUTO')
            asyncio.run(unrelated())
        before = edit_snapshot()
        first = before[0]
        assert [kind for kind, _ in effect(first)][0] == 'TP1_HIT'
        new_tp2 = {'price':'145','close_percent':tp2['close_percent']}
        proposed = {
            'protected-hit-different-price': [{**tp1, 'price':'111'}, new_tp2],
            'protected-hit-rounded-price-alias': [{**tp1, 'price':'110'}, new_tp2],
            'protected-hit-different-share': [{**tp1, 'close_percent':35}, new_tp2],
            'protected-hit-removed': [new_tp2],
            'protected-hit-legacy-auto-unrelated': [{**tp1,'close_percent':25},new_tp2],
            'protected-hit-legacy-native-ambiguous': [tp1,tp2,{'price':'145','close_percent':30}],
        }.get(phase, [tp1, new_tp2])
        if phase in ('protected-hit-different-price','protected-hit-different-share','protected-hit-removed',
                     'protected-hit-rounded-price-alias', 'protected-hit-legacy-missing-share', 'protected-hit-legacy-interleaved',
                     'protected-hit-legacy-paired', 'protected-hit-legacy-auto-unrelated',
                     'protected-hit-legacy-native-missing-link', 'protected-hit-legacy-native-ambiguous',
                     'protected-hit-legacy-native-rounded-share'):
            if phase == 'protected-hit-rounded-price-alias':
                assert effect(first)[0][1]['price'] == 110.0 and D(tp1['price']) != D('110')
            from capitalguard.interfaces.telegram.management_handlers import _user_error_text
            with pytest.raises(ValueError) as rejected:
                edit(proposed)
            text = _user_error_text(rejected.value)
            assert 'لا يمكن تعديل' in text and 'لم يُحفظ أي تغيير' in text, text
            assert edit_snapshot() == before
        else:
            edit(proposed)
            after = edit_snapshot()[0]
            assert after[3] == proposed and after[4][:len(first[4])] == first[4]
            assert after[4][-1][1] == 'TP_UPDATED' and effect(after) == effect(first)
            assert asyncio.run(alert.build_triggers_index())
            edited = alert.active_triggers['BTCUSDT:Futures'][0]
            assert 'TP1_HIT' in edited['processed_events'] and 'TP2_HIT' not in edited['processed_events']
            assert edited['targets'][1]['price'] == D(145)
            if phase != 'protected-hit-legacy-native-paired':
                asyncio.run(evaluate(edited, 145))
                final = db()
                assert final[:3] == ('CLOSED',D(0),D(145)) and final[4][:len(first[4])] == first[4]
                assert sum(kind == 'TP2_HIT' for _, kind, _ in final[4]) == 1
    elif phase in {'hit-first', 'manual-close-after-hit'}:
        editor_ident = threading.get_ident()
        def first_commit(_session):
            # after_commit also fires on SAVEPOINT release (begin_nested);
            # only a real commit is visible to the second connection.
            # The writer side is identified by exclusion: the edit/manual
            # close below runs on this (editor) thread, while the tick
            # evaluation's DB write runs on its worker thread. (The
            # resource batch moved that write off the evaluating thread,
            # so the old tp-writer thread-name match never fires.)
            if _session.in_nested_transaction():
                return
            if threading.get_ident() != editor_ident and not marked.is_set():
                marked.set()  # PostgreSQL has committed; a second connection can now edit.
                assert release.wait(8)
        event.listen(Session, 'after_commit', first_commit)
        try:
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix='tp-writer') as pool:
                writer = pool.submit(asyncio.run, evaluate(old, 110))
                try:
                    assert marked.wait(8)
                    boundary = db()
                    assert [kind for kind, _ in effect(boundary)][0] == 'TP1_HIT'
                    if phase == 'manual-close-after-hit':
                        manual_close()
                    else:
                        # Edit only the remaining targets: retain TP1 verbatim and remove the unreached TP2.
                        edit([tp1])
                finally:
                    release.set()
                writer.result(10)
        finally:
            event.remove(Session, 'after_commit', first_commit)
        after = db()
        if phase == 'manual-close-after-hit':
            assert boundary[:3] == ('ACTIVE', D(60), None), (boundary, after)
            assert after[:3] == ('CLOSED', D(0), D(125))
            assert [kind for kind, _ in effect(after)] == ['TP1_HIT','PARTIAL','FINAL_CLOSE']
            assert effect(after)[:2] == effect(boundary) and after[4][:2] == boundary[4]
            assert effect(after)[1][1]['lifecycle_close_percent'] == 40
            assert effect(after)[2][1]['reason'] == 'MANUAL_CLOSE'
            assert [kind for kind,_ in after[5]] == ['REPLY','REPLY','CLOSE']
            print('SCALAR_TARGET_COMMIT_ORDER_PROVEN', phase)
            return
        assert after[:4] == ('ACTIVE', D(60), None, [tp1]), (boundary, after)
        assert [kind for kind, _ in effect(after)] == ['TP1_HIT','PARTIAL'], (boundary, after)
        assert [kind for kind, _ in effect(boundary)] == ['TP1_HIT','PARTIAL'], boundary
        assert boundary[:3] == ('ACTIVE', D(60), None)
        assert effect(after) == effect(boundary) and after[4][:2] == boundary[4]
        assert effect(after)[1][1]['lifecycle_close_percent'] == 40 and effect(after)[1][1]['price'] == 110
        assert len(after[5]) == 3 and all(kind != 'CLOSE' for kind, _ in after[5]), after
        assert sum('تحقّق الهدف 1' in text for _, text in after[5]) == 1
        edit([tp1, {'price':'145', 'close_percent':60}])
        assert asyncio.run(alert.build_triggers_index())
        asyncio.run(evaluate(alert.active_triggers['BTCUSDT:Futures'][0], 145))
        settled = db()
        assert settled[:3] == ('CLOSED', D(0), D(145)), settled
        assert settled[4][:2] == boundary[4]  # TP1 and its original 40% were not rewritten
        assert [kind for _, kind, _ in settled[4] if kind in ('TP2_HIT','PARTIAL','FINAL_CLOSE')] == [
            'PARTIAL','TP2_HIT','PARTIAL','FINAL_CLOSE']
    elif terminal:
        observations = []
        def first_complete(_session):
            # after_commit also fires on SAVEPOINT release (begin_nested);
            # terminal effects must share the first real commit.
            if _session.in_nested_transaction():
                return
            if not observations:
                observations.append((db(), list(notifications)))
        event.listen(Session, 'after_commit', first_complete)
        try:
            asyncio.run(evaluate(old, 110))
        finally:
            event.remove(Session, 'after_commit', first_complete)
        after = db()
        assert observations == [(after, [])]
        # Declared-remainder contract (owner, outputs E review): a single
        # written 40% share leaves the declared 60% remainder open at the
        # final target; only the 100% phase is terminal here.
        declared_remainder = tp1['close_percent'] < 100
        assert after[:3] == (('ACTIVE', D(60), None) if declared_remainder
                             else ('CLOSED', D(0), D(110)))
        total = effect(after)
        assert [kind for kind, _ in total] == (['TP1_HIT','PARTIAL'] if declared_remainder
                                               else ['TP1_HIT','PARTIAL','FINAL_CLOSE'])
        assert total[1][1]['lifecycle_close_percent'] == tp1['close_percent']
        if not declared_remainder:
            assert total[2][1]['reason'] == 'PARTIAL_FINAL'
        assert [kind for kind,_ in after[5]] == (['REPLY','REPLY'] if declared_remainder
                                                 else ['REPLY','REPLY','CLOSE'])
        with uow.independent_read_session() as session:
            follower = session.get(UserTrade, follower_id)
            if declared_remainder:
                assert (follower.status, follower.open_size_percent) == (
                    UserTradeStatusEnum.ACTIVATED, D(60))
            else:
                assert (follower.status, follower.open_size_percent, follower.close_price, follower.pnl_percentage) == (
                    UserTradeStatusEnum.CLOSED,D(0),D(110),D(10))
                # A 100% partial + 0% final is a complete ledger: weighted, not incomplete.
                assert follower.pnl_basis == 'WEIGHTED_EXITS'
            follower_events = [e.event_type for e in session.query(UserTradeEvent).filter_by(user_trade_id=follower_id).order_by(UserTradeEvent.id)]
            assert follower_events == (['SOURCE_PARTIAL'] if declared_remainder
                                       else ['SOURCE_PARTIAL','SOURCE_CLOSED'])
        # outputs-C: follower private notices are durable outbox rows,
        # not direct sends (notifications stays empty until the worker
        # dispatches). The compound partial+close stages both in event
        # order; the unpublished partial is superseded by the close, so
        # exactly one live notice (the close) remains to send.
        assert notifications == []
        with uow.independent_read_session() as session:
            follower_notices = [(d.status, d.payload_json['notice_event_seq'],
                                 d.telegram_channel_id, d.payload_json['text'])
                for d in session.query(PublicationDelivery)
                .filter_by(operation='FOLLOWER_NOTICE', user_trade_id=follower_id)
                .order_by(PublicationDelivery.id)]
        if declared_remainder:
            assert [(status, seq, chat) for status, seq, chat, _ in follower_notices] == [
                ('PENDING', 1, 5022)], follower_notices
            assert 'إغلاق جزئي' in follower_notices[0][3]
        else:
            assert [(status, seq, chat) for status, seq, chat, _ in follower_notices] == [
                ('FAILED', 1, 5022), ('PENDING', 2, 5022)], follower_notices
            assert 'إغلاق جزئي' in follower_notices[0][3] and 'أُغلقت التوصية المصدر' in follower_notices[1][3]
    elif phase == 'rollback-after-hit-stage':
        async def fail_partial(*args, **kwargs):
            with uow.independent_read_session() as session:
                # The handler reached the real partial-writer boundary while TP1 is staged.
                assert session.get(Recommendation, rid).open_size_percent == D(100)
            raise RuntimeError('injected failure before partial writer')
        lifecycle.partial_close_async = fail_partial
        original = db()
        asyncio.run(evaluate(old, 110))
        assert db() == original and not notifications
    elif phase == 'unchanged-multi-target-window':
        asyncio.run(evaluate(old, 150))
        after = db()
        assert after[:3] == ('CLOSED',D(0),D(140))
        assert [kind for _,kind,_ in after[4]] == ['TP1_HIT','PARTIAL','TP2_HIT','PARTIAL','FINAL_CLOSE']
        actuals = [payload['lifecycle_close_percent'] for _,kind,payload in after[4] if kind == 'PARTIAL']
        assert actuals == [40,60]
        assert [kind for kind,_ in after[5]] == ['REPLY','REPLY','REPLY','REPLY','CLOSE']
    else:
        original = lifecycle.process_tp_hit_event
        async def park(*args, **kwargs):
            marked.set()  # the price worker has selected the old target; the writer has not locked the row.
            assert await asyncio.to_thread(release.wait, 8)
            return await original(*args, **kwargs)
        lifecycle.process_tp_hit_event = park
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='tp-writer') as pool:
            writer = pool.submit(asyncio.run, evaluate(old, 140 if phase in ('edit-first-predecessor','edit-first-zero-predecessor') else 110))
            try:
                assert marked.wait(8)
                if phase == 'edit-first-only-later':
                    new_tp2 = {**tp2,'price':'145'}
                    edit([tp1,new_tp2])
                    boundary = db()
                elif phase == 'edit-first-removed-later':
                    edit([tp1])
                    boundary = db()
                elif phase == 'edit-first-added-later':
                    edit([tp1,tp2])
                    boundary = db()
                elif phase in ('edit-first-predecessor','edit-first-zero-predecessor'):
                    edit([{**tp1,'price':'135'},tp2])
                    boundary = db()
                elif phase == 'manual-close-first':
                    manual_close()
                    boundary = db()
                    assert boundary[:3] == ('CLOSED', D(0), D(125))
                else:
                    new_tp1 = {'price':'115' if phase in ('edit-first-price','edit-first-aba') else '110', 'close_percent':25}
                    edit([new_tp1, tp2])
                    if phase == 'edit-first-aba':
                        edit([tp1, tp2])
                        new_tp1 = tp1
                    boundary = db()
                    assert [kind for _, kind, _ in boundary[4]] == ['TP_UPDATED'] * (2 if phase == 'edit-first-aba' else 1)
            finally:
                release.set()
            writer.result(10)
        after = db()
        if phase == 'edit-first-only-later':
            assert boundary[:3] == ('ACTIVE',D(100),None) and not effect(boundary)
            assert after[:4] == ('ACTIVE',D(60),None,[tp1,new_tp2]), (boundary,after)
            assert [k for k,_ in effect(after)] == ['TP1_HIT','PARTIAL']
            assert effect(after)[0][1]['price'] == 110 and effect(after)[1][1]['lifecycle_close_percent'] == 40
            asyncio.run(alert._refresh_index_if_mutated('BTCUSDT:Futures'))
            fresh_trigger = alert.active_triggers['BTCUSDT:Futures'][0]
            asyncio.run(evaluate(fresh_trigger,109))
            asyncio.run(evaluate(fresh_trigger,140))
            assert db() == after and not any(k == 'TP2_HIT' for _,k,_ in after[4])
            print('SCALAR_TARGET_COMMIT_ORDER_PROVEN',phase)
            return
        if phase == 'edit-first-zero-predecessor':
            assert not effect(boundary)
            # Written shares 0+60: the declared 40% remainder stays open.
            assert after[:3] == ('ACTIVE',D(40),None), (boundary,after)
            assert [k for _,k,_ in after[4]] == ['TP_UPDATED','TP2_HIT','PARTIAL']
            assert effect(after)[0][1]['lifecycle_close_percent'] == 60
            print('SCALAR_TARGET_COMMIT_ORDER_PROVEN',phase)
            return
        if phase in ('edit-first-removed-later','edit-first-added-later','edit-first-predecessor'):
            assert after == boundary and after[:3] == ('ACTIVE',D(100),None) and not effect(after)
            asyncio.run(alert._refresh_index_if_mutated('BTCUSDT:Futures'))
            asyncio.run(evaluate(alert.active_triggers['BTCUSDT:Futures'][0],140 if phase=='edit-first-predecessor' else 110))
            fresh_result = db()
            if phase in ('edit-first-added-later', 'edit-first-removed-later'):
                # Removed-later leaves one written 40% share: its declared
                # 60% remainder stays open at the final target.
                assert fresh_result[:3] == ('ACTIVE',D(60),None)
            else:
                assert fresh_result[:3] == ('CLOSED',D(0),D(140))
            assert fresh_result[4][:len(boundary[4])] == boundary[4]
            print('SCALAR_TARGET_COMMIT_ORDER_PROVEN',phase)
            return
        if phase == 'manual-close-first':
            assert after == boundary and [kind for kind, _ in effect(after)] == ['FINAL_CLOSE']
            print('SCALAR_TARGET_COMMIT_ORDER_PROVEN', phase)
            return
        assert after == boundary and not effect(after), (boundary, after)
        assert after[:3] == ('ACTIVE', D(100), None)
        assert 'BTCUSDT:Futures' in alert._mutated_keys
        asyncio.run(alert._refresh_index_if_mutated('BTCUSDT:Futures'))
        fresh = alert.active_triggers['BTCUSDT:Futures'][0]
        asyncio.run(evaluate(fresh, D(new_tp1['price'])))
        accepted = db()
        assert accepted[:3] == ('ACTIVE', D(100 - new_tp1['close_percent']), None)
        assert [kind for kind, _ in effect(accepted)] == ['TP1_HIT','PARTIAL']
        assert effect(accepted)[0][1]['price'] == float(new_tp1['price'])
        assert len(accepted[5]) == len(boundary[5]) + 2 and sum('تحقّق الهدف 1' in text for _, text in accepted[5]) == 1
    print('SCALAR_TARGET_COMMIT_ORDER_PROVEN', phase)


def run(pg_target, phase):
    proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), pg_target, phase],
                          env={'PATH':os.environ.get('PATH',''), 'PYTHONPATH':'src:.'},
                          capture_output=True, text=True, timeout=35)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f'SCALAR_TARGET_COMMIT_ORDER_PROVEN {phase}' in proc.stdout


def test_pg_scalar_target_hit_first_keeps_committed_partial_and_prevents_retroactive_final(pg_target):
    run(pg_target, 'hit-first')


@pytest.mark.parametrize('phase', ['edit-first-price', 'edit-first-size', 'edit-first-aba'])
def test_pg_scalar_target_edit_first_rejects_stale_candidate(pg_target, phase):
    run(pg_target, phase)


@pytest.mark.parametrize('phase', ['terminal-final-target', 'terminal-full-partial'])
def test_pg_scalar_target_terminal_effects_share_first_commit(pg_target, phase):
    run(pg_target, phase)


def test_pg_scalar_target_rolls_back_staged_hit_on_partial_failure(pg_target):
    run(pg_target, 'rollback-after-hit-stage')


def test_pg_scalar_target_unchanged_multi_target_window_keeps_order(pg_target):
    run(pg_target, 'unchanged-multi-target-window')


@pytest.mark.parametrize('phase', ['manual-close-after-hit', 'manual-close-first'])
def test_pg_scalar_target_respects_manual_close_commit_order(pg_target, phase):
    run(pg_target, phase)


@pytest.mark.parametrize('phase', ['protected-hit-different-price','protected-hit-different-share','protected-hit-removed',
    'protected-hit-rounded-price-alias','protected-hit-legacy-missing-share','protected-hit-legacy-interleaved',
    'protected-hit-legacy-paired','protected-hit-legacy-auto-unrelated','protected-hit-legacy-native-missing-link',
    'protected-hit-legacy-native-ambiguous','protected-hit-legacy-native-rounded-share'])
def test_pg_scalar_target_edit_rejects_changed_or_unproven_hit_slot(pg_target, phase):
    run(pg_target, phase)


@pytest.mark.parametrize('phase', ['protected-hit-keep-and-edit-next',
    'protected-hit-legacy-native-paired','protected-hit-recorded-zero'])
def test_pg_scalar_target_edit_preserves_hit_and_accepts_unhit_change(pg_target, phase):
    run(pg_target, phase)


def test_pg_scalar_target_edit_later_does_not_invalidate_unchanged_hit(pg_target):
    run(pg_target,'edit-first-only-later')


@pytest.mark.parametrize('phase', ['edit-first-removed-later','edit-first-added-later'])
def test_pg_scalar_target_edit_invalidates_finality_change(pg_target, phase):
    run(pg_target,phase)


def test_pg_scalar_target_edit_preceding_allocation_invalidates_later_candidate(pg_target):
    run(pg_target,'edit-first-predecessor')


def test_pg_scalar_target_edit_zero_share_predecessor_does_not_invalidate_later_candidate(pg_target):
    run(pg_target,'edit-first-zero-predecessor')


def test_pg_scalar_target_capped_share_preserves_declared_slot_without_reopening_closed(pg_target):
    run(pg_target,'capped-declared-share')


if __name__ == '__main__':
    child(*sys.argv[1:])
