"""Only established historical review offers simulation, never a new creation draft."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.interfaces.telegram import historical_forwarding_handler as hfh
from capitalguard.interfaces.telegram import text_signal_handler as tsh
from capitalguard.interfaces.telegram.keyboards import review_final_keyboard
from tests.test_forward_text_draft_card_20261208 import fp


def buttons(markup):
    return [button.callback_data for row in markup.inline_keyboard for button in row]


@pytest.mark.parametrize('source', [None, 'image'])
def test_no_historical_action_in_new_preview_and_final_creation_review(source):
    draft = tsh.new_preview_state('synthetic', {'asset': 'LINKUSDT'}, 1, None)
    draft['source'] = source
    for markup in (tsh.preview_keyboard(draft), review_final_keyboard('fixture-create')):
        assert not any(':hist:' in action or ':rr:' in action or 'IMPORT_HISTORICAL' in action for action in buttons(markup))
    # ن2: approve is hidden while the order type is unresolved; expecting it
    # requires a resolved type — LIMIT here, named explicitly.
    assert draft['order_type'] is None
    assert not any(':ok:' in action for action in buttons(tsh.preview_keyboard(draft)))
    draft['order_type'] = 'LIMIT'
    assert any(':ok:' in action for action in buttons(tsh.preview_keyboard(draft)))


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['hist', 'rr'])
async def test_stale_creation_card_cannot_start_a_historical_handoff(monkeypatch, action):
    draft = tsh.new_preview_state('synthetic', {'asset': 'LINKUSDT'}, 1, None)
    monkeypatch.setattr(tsh, '_is_analyst_user', lambda *_: True)
    handoff = AsyncMock(side_effect=AssertionError('new preview cannot run replay'))
    monkeypatch.setattr(tsh, '_handoff_to_historical', handoff)
    query = SimpleNamespace(data=f'txtrec:{action}:{draft["pid"]}', answer=AsyncMock())
    ctx = SimpleNamespace(user_data={tsh.PREVIEW_KEY: draft})
    await tsh.text_signal_callback(SimpleNamespace(callback_query=query), ctx)
    handoff.assert_not_awaited()
    assert query.answer.await_args.kwargs['show_alert']
    assert tsh.get_preview(ctx) is draft


@pytest.mark.asyncio
async def test_forwarded_review_retains_existing_historical_actions(monkeypatch):
    draft = fp()
    draft['edit_reason'] = 'documented correction fixture'
    assert any(':rr:' in action for action in buttons(tsh.preview_keyboard(draft)))
    assert any(action.endswith(':IMPORT_HISTORICAL') for action in buttons(
        hfh._preview_action_markup(31, {'IMPORT_HISTORICAL', 'DISMISS'})))
    handoff = AsyncMock()
    monkeypatch.setattr(tsh, '_handoff_to_historical', handoff)
    query = SimpleNamespace(data=f'txtrec:rr:{draft["pid"]}', answer=AsyncMock())
    ctx = SimpleNamespace(user_data={tsh.PREVIEW_KEY: draft})
    await tsh.text_signal_callback(SimpleNamespace(callback_query=query), ctx)
    handoff.assert_awaited_once()
