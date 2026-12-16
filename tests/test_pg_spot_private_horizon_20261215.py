"""Exact-horizon projection from the actual committed transaction, never provider I/O."""
import asyncio
from contextlib import contextmanager
from copy import deepcopy

import pytest

from capitalguard.application.services.audit_service import AuditService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
from capitalguard.infrastructure.db.models import Recommendation
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.interfaces.telegram.commands import _basis_flags_line
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_pg_native_spot_sequence import _point
from tests.test_pg_stage_b_native_evaluator import _accept


@pytest.mark.parametrize('alteration', ('none', 'missing', 'later_exit', 'wrong_case', 'wrong_revision',
                                        'wrong_fence', 'outside_horizon', 'ambiguous_effect'))
def test_paper_horizon_uses_owned_durable_activation_only(factory, alteration):
    rid = _accept(factory, paper=True)
    with factory.begin() as session:
        session.get(Recommendation, rid).is_shadow = False

    @contextmanager
    def read():
        with factory() as session:
            yield session

    repo = RecommendationRepository()
    owner = NativeSpotSequenceDispatch(LifecycleService(repo, None), read, factory.begin, paper_analyst=3696045)
    audit = AuditService(repo, UserRepository)
    def flag(session):
        return audit.get_recommendation_events_with_basis_for_user(rid, '3696045', session=session)[1]
    with factory() as session:
        assert flag(session)['paper_horizon'] == 'NOT_PROVED'
    first = (_point(40, '97'), _point(41, '98'))
    later = (*first, _point(42, '99'), _point(43, '101'))
    for points in (first, later, later):
        asyncio.run(owner.apply(owner.snapshot(), points))
    with factory() as session:
        rec = session.get(Recommendation, rid)
        progress = deepcopy(rec.native_entry_progress)
        revision = rec.native_acceptance_revision
        assert flag(session)['paper_horizon'] == 'PROVED'
        assert not session.new and not session.dirty and not session.deleted
        assert revision not in _basis_flags_line(flag(session)) and '43' not in _basis_flags_line(flag(session))
        if alteration == 'missing':
            progress.pop('acceptance_order')
        if alteration == 'later_exit':
            progress['acceptance_order']['effect'] = {'event': 'EXIT_BATCH', 'sequence': 58}
        if alteration == 'wrong_case':
            progress['cut']['recommendation_id'] += 1
        if alteration == 'wrong_revision':
            progress['acceptance_order']['revision'] = 'unrelated'
        if alteration == 'wrong_fence':
            progress['acceptance_order']['fence_sequence'] -= 1
        if alteration == 'outside_horizon':
            progress['acceptance_order']['verified_through'] = 42
        if alteration == 'ambiguous_effect':
            progress['acceptance_order']['effect']['sequence'] = 42
        rec.native_entry_progress = progress
        # Shape-only faults stay inside this disposable session and are rolled back.
        assert flag(session)['paper_horizon'] == ('PROVED' if alteration == 'none' else 'UNAVAILABLE')


def test_exact_owner_proof_distinguishes_fence_from_eligible_suffix_and_effect(factory, monkeypatch):
    import inspect
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from capitalguard.interfaces.telegram import commands
    from capitalguard.infrastructure.db.models import UserType
    from tests.test_pg_stage_b_native_evaluator import _events

    rid = _accept(factory, paper=True)
    from capitalguard.application.services.identity_service import IdentityService
    public_ref = IdentityService.public_ref('REC')
    with factory.begin() as session:
        rec = session.get(Recommendation, rid)
        rec.is_shadow = False
        rec.public_ref = public_ref
        unrelated = UserRepository(session).find_or_create(telegram_id=6555331, first_name='Unrelated')
        unrelated.user_type = UserType.ANALYST

    @contextmanager
    def read():
        with factory() as session:
            yield session

    repo = RecommendationRepository()
    audit = AuditService(repo, UserRepository)
    owner = NativeSpotSequenceDispatch(LifecycleService(repo, None), read, factory.begin, paper_analyst=3696045)
    monkeypatch.setattr(commands, 'get_service', lambda *a, **k: audit)

    def reply(tg=3696045, kind='private', exact=True, chat_id=None):
        with factory() as session:
            msg = SimpleNamespace(reply_html=AsyncMock())
            user = UserRepository(session).find_by_telegram_id(tg)
            update = SimpleNamespace(message=msg, effective_chat=SimpleNamespace(type=kind, id=tg if chat_id is None else chat_id))
            args = [public_ref, 'proof'] if exact else [str(rid), 'proof']
            asyncio.run(inspect.unwrap(commands.events_cmd)(update, SimpleNamespace(args=args), db_session=session, db_user=user))
            assert not session.new and not session.dirty and not session.deleted
            return msg.reply_html.await_args.args[0]

    def proof():
        with factory() as session:
            _, flags = audit.get_recommendation_events_with_basis_for_user(rid, '3696045', session=session, paper_proof=True)
            return flags['paper_proof']

    assert proof() == {'stage': 'NO_FENCE'}
    assert 'لا حد قبول محفوظ' in reply()
    assert 'لا حد قبول محفوظ' not in reply(tg=6555331)
    assert 'لا حد قبول محفوظ' not in reply(kind='group')
    assert 'لا حد قبول محفوظ' not in reply(exact=False)
    assert 'لا حد قبول محفوظ' not in reply(chat_id=6555331)
    first = (_point(9, '98'), _point(10, '100'))  # qualifying exact touch at the excluded fence
    asyncio.run(owner.apply(owner.snapshot(), first))
    assert proof() == {'stage': 'FENCE_ONLY', 'fence': 10}
    assert 'الحد المستبعد: 10' in reply()
    for bad in ((_point(10, '100'), _point(12, '105')), (_point(10, '95'), _point(11, '100'))):
        asyncio.run(owner.apply(owner.snapshot(), bad))
        assert proof() == {'stage': 'FENCE_ONLY', 'fence': 10}
        assert not _events(factory, rid)[2]
    later = (*first, _point(11, '103'), _point(12, '97'), _point(13, '103.00000000'))
    asyncio.run(owner.apply(owner.snapshot(), later))
    assert proof() == {'stage': 'CUT_BOUND', 'fence': 10, 'first': 11, 'bound': 13}
    assert not _events(factory, rid)[2]
    asyncio.run(owner.apply(owner.snapshot(), later))
    assert proof() == {'stage': 'ACTIVATION_PROVED', 'fence': 10, 'first': 11, 'bound': 13, 'through': 13,
                       'activation_sequence': 13, 'venue_ms': later[-1].venue_ts_ms,
                       'contract_price': '100.00000000', 'observed_price': '103.00000000'}
    assert len(_events(factory, rid)[2]) == 1
    out = reply()
    expected_proof_block = (
        'دليل الحالة الورقية: تفعيل أصيل محفوظ متسق مع حد القبول والنطاق المربوط لهذه المراجعة\n'
        'الحد المستبعد: 10 · أول تسلسل مؤهل: 11 · نهاية النطاق المربوط: 13\n'
        f'التفعيل: التسلسل 13 · أفق التحقق 13 · وقت الوسيط UTC ms: {later[-1].venue_ts_ms}\n'
        'سعر الدخول المكتوب: 100.00000000 · سعر الملاحظة: 103.00000000\n'
        'نطاق الإثبات: تطابق الحقول المحفوظة للكاتب لهذه المراجعة فقط؛ لا شهادة على استمرارية مصدر الوسيط أو حالة السوق'
    )
    assert expected_proof_block in out
    assert 'أفق قبول Spot الورقي: مثبت' in out  # consistent legacy heading stays in proof mode
    assert 'أول تسلسل مؤهل' not in reply(kind='group')
    with factory() as session:
        rec = session.get(Recommendation, rid)
        assert rec.native_acceptance_revision not in out
        assert rec.native_entry_progress['verified_prefix_sha256'] not in out
        evidence = deepcopy(rec.native_entry_progress)
        evidence['checkpoint']['sequence'] = 12  # inconsistent with the committed activation event
        rec.native_entry_progress = evidence
        _, flags = audit.get_recommendation_events_with_basis_for_user(rid, '3696045', session=session, paper_proof=True)
        assert flags['paper_proof'] == {'stage': 'UNAVAILABLE'}
        # The stronger structural failure suppresses the conflicting legacy horizon heading
        # across the entire proof reply; ordinary /events is unchanged.
        user = UserRepository(session).find_by_telegram_id(3696045)
        msg = SimpleNamespace(reply_html=AsyncMock())
        update = SimpleNamespace(message=msg, effective_chat=SimpleNamespace(type='private', id=3696045))
        asyncio.run(inspect.unwrap(commands.events_cmd)(update, SimpleNamespace(args=[public_ref, 'proof']), db_session=session, db_user=user))
        failure = msg.reply_html.await_args.args[0]
        assert 'الدليل المحفوظ غير كافٍ أو غير متسق' in failure
        assert 'أفق قبول Spot الورقي' not in failure
        assert 'الحد المستبعد' not in failure
        asyncio.run(inspect.unwrap(commands.events_cmd)(update, SimpleNamespace(args=[public_ref]), db_session=session, db_user=user))
        ordinary = msg.reply_html.await_args.args[0]
        assert 'أفق قبول Spot الورقي: مثبت' in ordinary
        assert 'دليل الحالة الورقية' not in ordinary


@pytest.mark.parametrize('via_entry_suffix', (False, True))
def test_original_paper_activation_proof_survives_partial_and_final_close(factory, via_entry_suffix):
    rid = _accept(factory, paper=True, targets=[
        {'price': '120', 'close_percent': 50}, {'price': '140', 'close_percent': 50},
    ])
    repo = RecommendationRepository()
    audit = AuditService(repo, UserRepository)
    writer = NativeSpotSequenceDispatch(LifecycleService(repo, None), factory, factory.begin, paper_analyst=3696045)

    def drive(*points):
        asyncio.run(writer.apply(writer.snapshot(), points))

    def read():
        with factory() as session:
            events, flags = audit.get_recommendation_events_with_basis_for_user(rid, '3696045', session=session, paper_proof=True)
            assert not session.new and not session.dirty and not session.deleted
            return events, flags, deepcopy(session.get(Recommendation, rid).native_entry_progress)

    fence = _point(10, '96')
    drive(fence)
    prefix = (fence, _point(11, '99'))
    if via_entry_suffix:
        for _ in range(3):
            drive(*prefix)
        assert read()[2]['spot_entry_cursor']['point']['sequence'] == 11
        prefix = ()  # the durable pending cursor now owns the original prefix
    prefix = (*prefix, _point(12, '101'), _point(13, '110'))
    for _ in range(3):
        drive(*prefix)
    _, active, _ = read()
    wanted = active['paper_proof']
    assert wanted['stage'] == 'ACTIVATION_PROVED' and wanted['activation_sequence'] == 12
    for _ in range(2):
        drive(_point(14, '119'), _point(15, '121'))
    events, partial, working = read()
    assert [e['type'] for e in events] == ['CREATED_PENDING', 'ACTIVATED', 'TP1_HIT', 'PARTIAL']
    assert working['acceptance_order']['effect'] == {'event': 'PARTIAL', 'sequence': 15}
    assert partial['paper_proof'] == wanted
    assert partial['activation_price_flag'] == 'STORED_EVENT'
    for _ in range(2):
        drive(_point(16, '89'))
    events, closed, working = read()
    assert [e['type'] for e in events] == ['CREATED_PENDING', 'ACTIVATED', 'TP1_HIT', 'PARTIAL', 'FINAL_CLOSE']
    assert working['acceptance_order']['effect'] == {'event': 'EXIT_BATCH', 'sequence': 16}
    assert closed['paper_proof'] == wanted
    assert closed['result_path'] == 'NATIVE_WEIGHTED'
    assert events[-1]['data']['remaining_close_percent'] == '50'
    with factory() as session:
        rec = session.get(Recommendation, rid)
        # An old row without the original retained receipt cannot use its
        # newer exit marker as evidence of the original activation.
        rec.native_entry_progress = {k: v for k, v in working.items() if k != 'spot_activation_receipt'}
        _, flags = audit.get_recommendation_events_with_basis_for_user(rid, '3696045', session=session, paper_proof=True)
        assert flags['paper_proof'] == {'stage': 'UNAVAILABLE'}
    with factory() as session:
        rec = session.get(Recommendation, rid)
        forged = deepcopy(working)
        forged['spot_activation_receipt']['acceptance_order']['revision'] = 'not-the-same-acceptance'
        rec.native_entry_progress = forged
        _, flags = audit.get_recommendation_events_with_basis_for_user(rid, '3696045', session=session, paper_proof=True)
        assert flags['paper_proof'] == {'stage': 'UNAVAILABLE'}
