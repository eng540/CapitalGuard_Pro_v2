"""Recorded outcome evidence belongs to the exact owned, ordinary trade."""
from contextlib import nullcontext
from datetime import timedelta
from decimal import Decimal
from inspect import unwrap
import json

import pytest
from fastapi import HTTPException

from capitalguard.application.services import closed_results_archive as archive
from capitalguard.domain.entities import RecommendationStatus, UserTradeStatus
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent
from capitalguard.interfaces.api.routers import webapp
from tests.test_closed_results_archive import ACTOR, AT, OTHER, _read, _request, accounts  # noqa: F401
from tests.test_stage_e_private_export import _rec


def _trade(db, owner, ref, *, value=None, basis=None, status=UserTradeStatus.CLOSED, active=AT, source=None, open_pct='0'):
    trade = UserTrade(user_id=owner.id, public_ref=ref, asset='BTCUSDT', market='Spot', side='LONG',
        entry=Decimal(100), stop_loss=Decimal(90), targets=[{'price': 110, 'close_percent': 60}, {'price': 120, 'close_percent': 40}],
        status=status, closed_at=AT if status == UserTradeStatus.CLOSED else None, activated_at=active,
        pnl_percentage=None if value is None else Decimal(value), pnl_basis=basis, source_recommendation_id=source,
        open_size_percent=Decimal(open_pct))
    db.add(trade)
    db.flush()
    return trade


def _event(db, trade, step, type_, **data):
    db.add(UserTradeEvent(user_trade_id=trade.id, event_type=type_, event_timestamp=AT + timedelta(minutes=step), event_data=data))
    db.flush()


def _detail(db, patch, ref, actor=ACTOR):
    patch.setattr(webapp, 'session_scope', lambda: nullcontext(db))
    db.expire_all()  # Each production detail request reads a fresh session.
    return unwrap(webapp.get_owned_trader_recommendation_detail)(actor, ref, _request())['item']


def test_exact_closed_result_matches_the_same_archive_projection_even_outside_window(db_session, accounts, monkeypatch):
    mine, _ = accounts
    _trade(db_session, mine, 'OWN-WEIGHTED-ZERO', value='0', basis='WEIGHTED_EXITS')
    _trade(db_session, mine, 'OWN-LEGACY', value='-2.50')
    _trade(db_session, mine, 'OWN-INCOMPLETE', value='3', basis='EXITS_INCOMPLETE')
    _trade(db_session, mine, 'OWN-UNCONFIRMED', value='1', basis='OTHER')
    _trade(db_session, mine, 'OWN-UNENTERED', value='0', active=None)
    _trade(db_session, mine, 'OWN-MISSING', value=None)
    expected = {'OWN-WEIGHTED-ZERO':'WEIGHTED_COMPLETE','OWN-LEGACY':'LAST_EXIT_ONLY','OWN-INCOMPLETE':'EXITS_INCOMPLETE',
                'OWN-UNCONFIRMED':'UNCONFIRMED', 'OWN-UNENTERED':'NO_RESULT','OWN-MISSING':'NO_RESULT'}
    rows = json.loads(_read(ACTOR, ACTOR).body)['reports'][0]['items']
    for row in rows:
        item = _detail(db_session, monkeypatch, row['detail_ref'])['recorded_result']
        closed = item['closed']
        assert closed == {key: row[key] for key in ('value','basis','coverage','reason')}
        assert closed['coverage'] == expected[row['detail_ref']]
        assert item['partial_exit'] is None and item['target_exits'] == []
    assert Decimal(_detail(db_session, monkeypatch, 'OWN-WEIGHTED-ZERO')['recorded_result']['closed']['value']) == 0
    monkeypatch.setattr(archive, 'ARCHIVE_LIMIT', 1)
    assert [row['detail_ref'] for row in json.loads(_read(ACTOR, ACTOR).body)['reports'][0]['items']] == ['OWN-MISSING']
    assert _detail(db_session, monkeypatch, 'OWN-WEIGHTED-ZERO')['recorded_result']['closed']['coverage'] == 'WEIGHTED_COMPLETE'


def test_stored_partial_is_one_exit_and_never_the_total_or_source_return(db_session, accounts, monkeypatch):
    mine, _ = accounts
    trade = _trade(db_session, mine, 'OWN-OPEN', status=UserTradeStatus.ACTIVATED, open_pct='55')
    _event(db_session, trade, 1, 'MANUAL_PARTIAL_CLOSE', mode='MANUAL', amount=15, price='100', pnl=0,
           remaining_open_size_percent=85, internal='private-1')
    _event(db_session, trade, 2, 'SOURCE_PARTIAL', mode='AUTO', amount=8, price='112', pnl=99, internal='private-2')
    _event(db_session, trade, 3, 'MANUAL_PARTIAL_CLOSE', mode='MANUAL', amount=22, price='115', pnl=15,
           remaining_open_size_percent=55, internal='private-3')
    item = _detail(db_session, monkeypatch, trade.public_ref)
    result = item['recorded_result']
    assert result['closed'] is None and item['open_size_percent'] == 55
    assert result['partial_exit'] == {'share_pct': '22', 'value': '15', 'time': (AT + timedelta(minutes=3)).isoformat()}
    assert not any(f'private-{i}' in json.dumps(result) for i in range(1, 4))
    _event(db_session, trade, 4, 'MANUAL_PARTIAL_CLOSE', mode='MANUAL', amount='not-recorded', price='110', pnl=10)
    assert _detail(db_session, monkeypatch, trade.public_ref)['recorded_result']['partial_exit'] is None


def test_target_amount_is_only_projected_when_the_record_proves_a_nonterminal_owned_execution(db_session, accounts, monkeypatch):
    mine, _ = accounts
    open_trade = _trade(db_session, mine, 'OWN-OPEN', status=UserTradeStatus.ACTIVATED, open_pct='58')
    _event(db_session, open_trade, 1, 'TP1_HIT', mode='AUTO', price='110', amount=42)
    _event(db_session, open_trade, 2, 'TP2_HIT', mode='REPLAY', price='120', amount=40)
    _event(db_session, open_trade, 3, 'SOURCE_TP3_HIT', mode='AUTO', price='125', amount=10)
    amount = _detail(db_session, monkeypatch, open_trade.public_ref)['recorded_result']['target_exits']
    assert amount == [{'target_number':1, 'share_pct':'42', 'time':(AT + timedelta(minutes=1)).isoformat()}]
    closed_trade = _trade(db_session, mine, 'OWN-CLOSED', value='9', basis='WEIGHTED_EXITS')
    _event(db_session, closed_trade, 1, 'TP1_HIT', mode='AUTO', price='110', amount=42)
    _event(db_session, closed_trade, 2, 'SL_HIT', mode='AUTO', price='100', pnl=9)
    assert _detail(db_session, monkeypatch, closed_trade.public_ref)['recorded_result']['target_exits'] == amount
    terminal = _trade(db_session, mine, 'OWN-TERMINAL', value='10', basis='WEIGHTED_EXITS')
    _event(db_session, terminal, 1, 'TP2_HIT', mode='AUTO', price='120', amount=40)
    assert _detail(db_session, monkeypatch, terminal.public_ref)['recorded_result']['target_exits'] == []
    _event(db_session, open_trade, 4, 'TP1_HIT', mode='AUTO', price='110', amount=41)
    assert _detail(db_session, monkeypatch, open_trade.public_ref)['recorded_result']['target_exits'] == []


def test_paper_shadow_and_foreign_refs_never_inherit_personal_result(db_session, accounts, monkeypatch):
    mine, other = accounts
    shadow = _rec(db_session, mine.id, RecommendationStatus.CLOSED)
    shadow.is_shadow = True
    db_session.flush()
    paper = _rec(db_session, mine.id, RecommendationStatus.CLOSED)
    from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX
    paper.native_acceptance_revision = f'{PAPER_REVISION_PREFIX}fixture'
    db_session.flush()
    for ref, source in [('OWN-SHADOW', shadow.id), ('OWN-PAPER', paper.id)]:
        _trade(db_session, mine, ref, source=source, value='40', basis='WEIGHTED_EXITS')
        assert 'recorded_result' not in _detail(db_session, monkeypatch, ref)
    _trade(db_session, other, 'OTHER-PRIVATE', value='55', basis='WEIGHTED_EXITS')
    for ref in ('OTHER-PRIVATE','DOES-NOT-EXIST'):
        with pytest.raises(HTTPException) as exc:
            _detail(db_session, monkeypatch, ref)
        assert (exc.value.status_code,exc.value.detail) == (404,'Recommendation was not found')
    assert _detail(db_session, monkeypatch, 'OTHER-PRIVATE', actor=OTHER)['recorded_result']['closed']['coverage'] == 'WEIGHTED_COMPLETE'
