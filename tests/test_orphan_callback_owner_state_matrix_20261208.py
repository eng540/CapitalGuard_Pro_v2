"""_answer_orphan_creation_callback: every cell of (owner_state given?, live state known?, state == owner?) is pinned, so removing
any one of the three conditions in `owner_state is None or state is None or state == owner_state` fails a test."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.telegram import management_handlers as mh


def _run(monkeypatch, owner_state, live_state):
    monkeypatch.setattr(ch, "_creation_conversation_active", lambda u, c: True)
    monkeypatch.setattr(ch, "_creation_conversation_state", lambda u, c: live_state)
    q = SimpleNamespace(id="cb1", answer=AsyncMock())
    ctx = SimpleNamespace(user_data={})
    asyncio.run(mh._answer_orphan_creation_callback(SimpleNamespace(callback_query=q), ctx, owner_state=owner_state))
    return q.answer.await_count


@pytest.mark.parametrize("owner,live,answered", [
    (5, 5, 0),        # live conversation is in the button's owner state: it owns the click
    (5, 3, 1),        # live but in another step: stale click, answered
    (5, None, 0),     # live conversation with no readable state: never steal the click (pins `state is None`)
    (None, 3, 0),     # wizard step with no single owner state: live conversation owns it (pins `owner_state is None`)
    (None, None, 0),
])
def test_live_conversation_matrix(monkeypatch, owner, live, answered):
    assert _run(monkeypatch, owner, live) == answered


def test_no_live_conversation_always_answers(monkeypatch):
    monkeypatch.setattr(ch, "_creation_conversation_active", lambda u, c: False)
    q = SimpleNamespace(id="cb2", answer=AsyncMock())
    asyncio.run(mh._answer_orphan_creation_callback(SimpleNamespace(callback_query=q), SimpleNamespace(user_data={}), owner_state=5))
    assert q.answer.await_count == 1
