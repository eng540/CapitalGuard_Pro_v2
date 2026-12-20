"""Real PostgreSQL crash-boundary proofs for the exact Web-owned command path."""
import asyncio
import json
from decimal import Decimal
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services import web_command_service as commands
from capitalguard.application.services.web_command_service import WebCommandService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, WebCommandAudit
from capitalguard.interfaces.api.routers import webapp
from tests.test_closed_results_archive import _request
from tests.test_pg_lifecycle_webcommand_locks import _seed
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401


ACTOR = 4242
REF = 'TRD-TESTLOCK0000000000000001'
KEY = 'owned-pg-fixture-attempt-01'


class SimulatedDisconnect(RuntimeError):
    pass


def _command(factory, trade_id, on_price=None):
    life = LifecycleService(None, notifier=None)
    life._notify_trade_event = AsyncMock()
    price = AsyncMock(return_value=110.0, side_effect=on_price)
    arguments = dict(actor_telegram_id=ACTOR, public_ref=REF, idempotency_key=KEY, lifecycle_service=life,
        close_percent=Decimal(25), price_service=SimpleNamespace(get_cached_price=price))
    run = WebCommandService().partial_close_user_trade

    def snapshot():
        with factory() as observer:
            row = observer.scalar(select(WebCommandAudit).where(WebCommandAudit.idempotency_key == KEY))
            return (row.status if row else None, observer.get(UserTrade, trade_id).open_size_percent,
                observer.scalar(select(func.count(UserTradeEvent.id)).where(UserTradeEvent.user_trade_id == trade_id)))

    return run, arguments, price, life._notify_trade_event, snapshot


@pytest.mark.parametrize('failure', ['after_reservation', 'after_flush_before_terminal_commit', 'after_terminal_commit'])
def test_crash_boundaries_leave_exactly_one_terminal_outcome_or_an_unrepeatable_intent(factory, monkeypatch, failure):
    _, trade_id = _seed(factory)
    def at_price(*args, **kwargs):
        assert snapshot() == ('PENDING', Decimal(100), 0)
        if failure == 'after_reservation':
            raise SimulatedDisconnect(failure)
        return 110.0
    run, arguments, price, notified, snapshot = _command(factory, trade_id, at_price)
    assert snapshot() == (None, Decimal(100), 0)
    with factory() as writing:
        commit = writing.commit
        count = 0
        def at_commit():
            nonlocal count
            count += 1
            if count == 1:
                return commit()
            assert count == 2
            writing.flush()
            # Even after the effect and receipt have been flushed, a new PostgreSQL
            # connection sees only the durable intent and neither change.
            assert writing.get(UserTrade, trade_id).open_size_percent == Decimal(75)
            row = writing.scalar(select(WebCommandAudit).where(WebCommandAudit.idempotency_key == KEY))
            assert row.status == 'COMPLETED'
            assert snapshot() == ('PENDING', Decimal(100), 0)
            if failure == 'after_terminal_commit':
                commit()
            raise SimulatedDisconnect(failure)
        monkeypatch.setattr(writing, 'commit', at_commit)
        with pytest.raises(SimulatedDisconnect, match=failure):
            asyncio.run(run(writing, **arguments))

    monkeypatch.setattr(webapp.settings, 'API_KEY', 'fixture-key')
    monkeypatch.setattr(webapp.settings, 'WEB_PERSONAL_READS_ENABLED', True)
    monkeypatch.setattr(webapp, 'independent_read_session', factory)
    pointer = webapp.UserTradeOutcomeRequest(actor_telegram_id=ACTOR, public_ref=REF, action='partial', idempotency_key=KEY, review_value=Decimal(25))
    read = unwrap(webapp.read_owned_user_trade_command_outcome)
    recovered = json.loads(read(ACTOR, pointer, _request()).body)
    different = pointer.model_copy(update={"review_value": Decimal(20)})
    assert json.loads(read(ACTOR, different, _request()).body) == {"state": "CONFLICT", "action": "partial", "receipt": None}
    if failure == 'after_terminal_commit':
        assert snapshot() == ('COMPLETED', Decimal(75), 1)
        assert recovered == {'state':'CONFIRMED','action':'partial','receipt':{
            'status':'ACTIVATED','closed_percent':25,'remaining_open_size_percent':75,'partial_close_price':110}}
        with factory() as retry:
            assert asyncio.run(run(retry, **arguments))['remaining_open_size_percent'] == 75
    else:
        assert snapshot() == ('PENDING', Decimal(100), 0)
        assert recovered == {'state':'UNCONFIRMED','action':'partial','receipt':None}
        with factory() as retry, pytest.raises(commands.WebTradeAttemptUnconfirmed):
            asyncio.run(run(retry, **arguments))
    with factory() as retry, pytest.raises(commands.WebTradeAttemptConflict):
        asyncio.run(run(retry, **{**arguments, 'close_percent': Decimal(20)}))
    price.assert_awaited_once()
    notified.assert_not_awaited()  # These injected disconnects all precede post-commit dispatch.


def test_committed_refusal_survives_new_session_and_changed_provider(factory, monkeypatch):
    _, trade_id = _seed(factory)
    run, arguments, price, notified, snapshot = _command(factory, trade_id, lambda *_a, **_k: None)
    with factory() as writing, pytest.raises(commands.WebTradeAttemptRefused):
        asyncio.run(run(writing, **arguments))
    assert snapshot() == ('REFUSED', Decimal(100), 0)
    price.side_effect = None
    with factory() as retry, pytest.raises(commands.WebTradeAttemptRefused):
        asyncio.run(run(retry, **arguments))
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'fixture-key')
    monkeypatch.setattr(webapp.settings, 'WEB_PERSONAL_READS_ENABLED', True)
    monkeypatch.setattr(webapp, 'independent_read_session', factory)
    pointer = webapp.UserTradeOutcomeRequest(actor_telegram_id=ACTOR, public_ref=REF, action='partial', idempotency_key=KEY, review_value=Decimal(25))
    read = unwrap(webapp.read_owned_user_trade_command_outcome)
    assert json.loads(read(ACTOR, pointer, _request()).body) == {'state':'REFUSED','action':'partial','receipt':None}
    price.assert_awaited_once()
    notified.assert_not_awaited()


@pytest.mark.parametrize('action,method,status,review,receipt,event_type,event_fields', [
    ('close','close_user_trade','ACTIVATED',None,{'status':'CLOSED','close_price':110.12345679},'MANUAL_CLOSE', {'price':'110.12345679'}),
    ('partial','partial_close_user_trade','ACTIVATED',Decimal('25.00'),{'status':'ACTIVATED','closed_percent':25,'remaining_open_size_percent':75,'partial_close_price':110.12345679},
        'MANUAL_PARTIAL_CLOSE', {'amount':25, 'remaining_open_size_percent':75, 'price':'110.12345679'}),
    ('breakeven','move_user_trade_stop_to_breakeven','ACTIVATED',None,{'status':'ACTIVATED','stop_loss':100},'MANUAL_STOP_MOVED_TO_BREAKEVEN', {'new_stop_loss':'100'}),
    ('entry','update_pending_user_trade_entry','PENDING_ACTIVATION',Decimal('101.00000001'),{'status':'PENDING_ACTIVATION','entry':101.00000001},
        'MANUAL_PENDING_ENTRY_UPDATED',{'new_entry':'101.00000001'}),
    ('cancel','cancel_pending_user_trade','PENDING_ACTIVATION',None,{'status':'CANCELLED'},'PENDING_CANCELLED', {'prior_status':'PENDING_ACTIVATION'}),
])
def test_each_real_lifecycle_stores_one_effect_event_and_exact_receipt_after_response_loss(
    factory, monkeypatch, action, method, status, review, receipt, event_type, event_fields):
    _, trade_id = _seed(factory, status=status)
    life = LifecycleService(None, notifier=None)
    # Only downstream quote and notification transports are doubled.
    life._fetch_breakeven_price = AsyncMock(return_value=Decimal(110))
    life._notify_trade_event = AsyncMock()
    price = AsyncMock(return_value=110.123456785)
    run = getattr(WebCommandService(), method)
    args = dict(actor_telegram_id=ACTOR, public_ref=REF, idempotency_key=KEY, lifecycle_service=life)
    if action in ('close', 'partial'):
        args['price_service'] = SimpleNamespace(get_cached_price=price)
    if action == 'partial':
        args['close_percent'] = review
    if action == 'entry':
        args['entry'] = review

    def snapshot():
        with factory() as observer:
            trade = observer.get(UserTrade, trade_id)
            events = observer.scalars(select(UserTradeEvent).where(UserTradeEvent.user_trade_id == trade_id)).all()
            row = observer.scalar(select(WebCommandAudit).where(WebCommandAudit.idempotency_key == KEY))
            return (trade.entry, trade.stop_loss, trade.open_size_percent, trade.close_price, trade.status.value), events, row

    initial, _, _ = snapshot()
    with factory() as writing:
        original_commit = writing.commit
        commits = 0
        def lose_response():
            nonlocal commits
            commits += 1
            if commits == 1:
                original_commit()
                unchanged, none, reservation = snapshot()
                assert unchanged == initial and not none and reservation.status == 'PENDING'
                return
            assert commits == 2
            writing.flush()
            unchanged, none, reservation = snapshot()
            assert unchanged == initial and not none and reservation.status == 'PENDING'
            original_commit()
            raise SimulatedDisconnect('committed before response')
        monkeypatch.setattr(writing, 'commit', lose_response)
        with pytest.raises(SimulatedDisconnect, match='committed before response'):
            asyncio.run(run(writing, **args))

    final, events, result = snapshot()
    assert final != initial and final[-1] == receipt['status']
    for position, key in enumerate(('entry', 'stop_loss', 'remaining_open_size_percent', 'close_price')):
        if key in receipt:
            assert final[position] == Decimal(str(receipt[key]))
    assert len(events) == 1 and events[0].event_type == event_type
    for key, value in event_fields.items():
        assert events[0].event_data[key] == value
    assert result.status == 'COMPLETED'
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'fixture-key')
    monkeypatch.setattr(webapp.settings, 'WEB_PERSONAL_READS_ENABLED', True)
    monkeypatch.setattr(webapp, 'independent_read_session', factory)
    pointer = webapp.UserTradeOutcomeRequest(actor_telegram_id=ACTOR, public_ref=REF,
        action=action, idempotency_key=KEY, review_value=review)
    read = unwrap(webapp.read_owned_user_trade_command_outcome)
    assert json.loads(read(ACTOR, pointer, _request()).body) == {'state':'CONFIRMED','action':action,'receipt':receipt}
    with factory() as again:
        assert asyncio.run(run(again, **args)) == {k:v for k,v in result.response_json.items() if k != '_meta'}
    assert len(snapshot()[1]) == 1
    assert price.await_count == (1 if action in ('partial','close') else 0)
    assert life._fetch_breakeven_price.await_count == (1 if action == 'breakeven' else 0)
    life._notify_trade_event.assert_not_awaited()  # Simulated disconnect precedes dispatch.


def test_execution_rechecks_row_eligibility_after_durable_reservation(factory, monkeypatch):
    _, trade_id = _seed(factory)
    run, args, prices, notices, snapshot = _command(factory, trade_id)
    with factory() as writing:
        original = writing.commit
        phase = 0
        def commit_and_change_eligibility():
            nonlocal phase
            phase += 1
            original()
            if phase == 1:
                with factory.begin() as other:
                    other.get(UserTrade, trade_id).tracking_kind = 'WATCH'
        monkeypatch.setattr(writing, 'commit', commit_and_change_eligibility)
        with pytest.raises(commands.WebTradeAttemptRefused):
            asyncio.run(run(writing, **args))
    assert snapshot() == ('REFUSED', Decimal(100), 0)
    prices.assert_not_awaited()
    notices.assert_not_awaited()


@pytest.mark.parametrize('action,method,status,review,rounded,field', [
    ('partial', 'partial_close_user_trade', 'ACTIVATED', Decimal('24.995'), Decimal('25.00'), 'close_percent'),
    ('entry', 'update_pending_user_trade_entry', 'PENDING_ACTIVATION', Decimal('101.000000005'), Decimal('101.00000001'), 'entry'),
    ('entry', 'update_pending_user_trade_entry', 'PENDING_ACTIVATION', Decimal('101.000000010000000000000000000001'), Decimal('101.00000001'), 'entry'),
])
def test_unrepresentable_positive_review_is_not_replaced_with_a_rounded_trade(factory, monkeypatch, action, method, status, review, rounded, field):
    _, trade_id = _seed(factory, status=status)
    lifecycle = LifecycleService(None, notifier=None)
    lifecycle._notify_trade_event = AsyncMock()
    price = AsyncMock(return_value=110.0)
    run = getattr(WebCommandService(), method)
    args = dict(actor_telegram_id=ACTOR, public_ref=REF, idempotency_key=KEY, lifecycle_service=lifecycle, **{field: review})
    if action == 'partial':
        args['price_service'] = SimpleNamespace(get_cached_price=price)
    for _ in range(2):
        with factory() as session, pytest.raises(commands.WebTradeAttemptRefused):
            asyncio.run(run(session, **args))
    with factory() as session, pytest.raises(commands.WebTradeAttemptConflict):
        asyncio.run(run(session, **{**args, field: rounded}))
    with factory() as observer:
        trade = observer.get(UserTrade, trade_id)
        assert (trade.open_size_percent, trade.entry, trade.status.value) == (Decimal(100), Decimal(100), status)
        assert observer.scalar(select(func.count(UserTradeEvent.id)).where(UserTradeEvent.user_trade_id == trade_id)) == 0
        assert observer.scalar(select(WebCommandAudit.status).where(WebCommandAudit.idempotency_key == KEY)) == 'REFUSED'
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'fixture-key')
    monkeypatch.setattr(webapp.settings, 'WEB_PERSONAL_READS_ENABLED', True)
    monkeypatch.setattr(webapp, 'independent_read_session', factory)
    pointer = webapp.UserTradeOutcomeRequest(actor_telegram_id=ACTOR, public_ref=REF, action=action,
        idempotency_key=KEY, review_value=review)
    reader = unwrap(webapp.read_owned_user_trade_command_outcome)
    assert json.loads(reader(ACTOR, pointer, _request()).body) == {'state':'REFUSED','action':action,'receipt':None}
    assert json.loads(reader(ACTOR, pointer.model_copy(update={'review_value': rounded}), _request()).body) == {
        'state':'CONFLICT','action':action,'receipt':None,
    }
    price.assert_not_awaited()
    lifecycle._notify_trade_event.assert_not_awaited()
