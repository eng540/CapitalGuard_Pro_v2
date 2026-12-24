"""Audit 2026-12-04: a history card says when its PnL is an older last-exit record or has unrecorded exits."""
import types

import pytest

from capitalguard.interfaces.telegram.keyboards import build_open_recs_keyboard


class _Price:
    async def get_cached_price(self, *a, **k):
        return None


def _item(basis):
    return types.SimpleNamespace(id=1, asset="BTCUSDT", side="LONG", entry=100, exit_price=110, final_pnl_percentage=10.0,
                                 is_user_trade=True, pnl_basis=basis, status=types.SimpleNamespace(value="CLOSED"),
                                 orm_status_value="CLOSED")


def _texts(kb):
    return " ".join(b.text for row in kb.inline_keyboard for b in row)


@pytest.mark.asyncio
@pytest.mark.parametrize("basis,expected,absent", [
    ("LEGACY_LAST_EXIT", "العائد (سجل قديم بآخر خروج):", None),
    ("EXITS_INCOMPLETE", "العائد (بيانات جزئية):", None),
    ("WEIGHTED_EXITS", "العائد: +10.00%", "سجل قديم"),
])
async def test_basis_label(basis, expected, absent):
    kb = await build_open_recs_keyboard([_item(basis)], 1, _Price(), "history")
    t = _texts(kb)
    assert expected in t
    if absent:
        assert absent not in t and "بيانات جزئية" not in t
