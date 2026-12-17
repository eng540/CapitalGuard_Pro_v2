"""Retired manual MARKET remains readable as historical provenance, never writable."""
from tests.reviewed_creation_fixture import persist_reviewed_fixture
from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import creation_service as core
from capitalguard.application.services.telegram_market_entry import MANUAL
from capitalguard.interfaces.telegram import conversation_handlers as ch


def harness(monkeypatch, quotes, *, active=True, chat='private', forward=False):
    user = SimpleNamespace(id=1, telegram_user_id=42, user_type=core.UserTypeEntity.ANALYST, is_active=active)
    monkeypatch.setattr(ch, 'independent_read_session', lambda: nullcontext(object()))
    monkeypatch.setattr(ch, 'UserRepository', lambda _: SimpleNamespace(find_by_telegram_id=lambda id: user if id==42 else None))
    monkeypatch.setattr(core, 'UserRepository', lambda _: SimpleNamespace(find_by_telegram_id=lambda id: user if id==42 else None))
    monkeypatch.setattr(core.IdentityService, 'recommendation_identity', lambda *_: ('REC-SYNTHETIC', 1))
    monkeypatch.setattr(ch, 'ChannelRepository', lambda _: SimpleNamespace(list_by_analyst=lambda *_a, **_k: []))
    price = SimpleNamespace(get_cached_price=AsyncMock(side_effect=quotes))
    creation = core.CreationService.__new__(core.CreationService)
    creation.price_service, creation.outbox_service = price, None
    creation.repo = SimpleNamespace(_to_entity=lambda row: row)
    creation.schedule_activation_after_commit = MagicMock()
    monkeypatch.setattr(ch, 'get_service', lambda _ctx, name, _type: {'creation_service': creation, 'price_service': price}[name])
    monkeypatch.setattr(ch, 'handle_timeout', AsyncMock(return_value=False))
    draft = {'asset':'BTCUSDT', 'market':'Futures', 'side':'LONG', 'order_type':'MARKET'}
    ctx = SimpleNamespace(user_data={ch.DRAFT_KEY: draft})
    actor = SimpleNamespace(id=42, is_bot=False)
    message = SimpleNamespace(reply_text=AsyncMock(), reply_html=AsyncMock(), forward_origin=object() if forward else None)
    update = SimpleNamespace(effective_user=actor, effective_chat=SimpleNamespace(type=chat), message=message,
                             effective_message=message, callback_query=None)
    return SimpleNamespace(creator=creation, price=price, actor=actor, draft=draft, ctx=ctx, update=update,
                           user=user, db=MagicMock(), message=message)



def event_data(h):
    return h.db.add.call_args_list[1].args[0].event_data


@pytest.mark.asyncio
async def test_old_direct_market_manual_fallback_cannot_allocate_any_row(monkeypatch):
    h = harness(monkeypatch, [None])
    with pytest.raises(core.RecommendationValidationError, match='reviewed venue price.*LIMIT'):
        await persist_reviewed_fixture(h.creator, '42', h.db, **h.draft,
            entry=Decimal('97'), stop_loss=Decimal('80'), targets=[{'price':Decimal('110'),'close_percent':100}])
    h.db.add.assert_not_called()
    h.creator.schedule_activation_after_commit.assert_not_called()
    h.price.get_cached_price.assert_not_awaited()


def test_historical_manual_market_label_is_read_only_and_preserved():
    from capitalguard.interfaces.telegram.ui_texts import _build_strategy_block

    historical_event = {"entry_source":MANUAL, "mode":"MARKET", "entry":"97.00000001", "execution_evidence":False}
    row = SimpleNamespace(entry=Decimal('97.00000001'), stop_loss=Decimal('80'),
                          events=[SimpleNamespace(event_type='CREATED_ACTIVE', event_data=historical_event.copy())])
    assert '97.00000001' in _build_strategy_block(row)
    assert 'يدوي' in _build_strategy_block(row)
    assert row.events[0].event_data == historical_event
