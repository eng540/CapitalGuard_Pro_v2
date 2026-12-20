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
