"""M3: the web detail-by-ref read returns 404 for a tracked (WATCH) item of the owner, in every status, like the list does.
A personal trade (NULL or PERSONAL kind) is still served. Another user's ref stays 404."""
import asyncio
from contextlib import nullcontext
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.api.routers import webapp


@pytest.fixture
def setup(db_session, monkeypatch):
    monkeypatch.setattr(webapp, "require_core_service_key", lambda _h: None)
    monkeypatch.setattr(webapp, "session_scope", lambda: nullcontext(db_session))
    admin_flags = []
    def _fake_serialize(t, *, is_admin=False):
        admin_flags.append(is_admin)
        return {"public_ref": t.public_ref, "kind": t.tracking_kind, "is_admin": is_admin}
    monkeypatch.setattr(webapp, "_serialize_trade_read_model", _fake_serialize)
    user = UserRepository(db_session).find_or_create(telegram_id=97001, first_name="D", is_active=True)
    other = UserRepository(db_session).find_or_create(telegram_id=97002, first_name="O", is_active=True)
    rows = {}
    for i, (kind, st) in enumerate([(None, UserTradeStatus.ACTIVATED), ("PERSONAL", UserTradeStatus.WATCHLIST),
                                    ("WATCH", UserTradeStatus.WATCHLIST), ("WATCH", UserTradeStatus.CANCELLED),
                                    ("WATCH", UserTradeStatus.ACTIVATED)]):
        t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"), targets=[],
                      status=st, tracking_kind=kind, public_ref=f"TR-D{i}")
        db_session.add(t)
        rows[i] = t
    db_session.add(UserTrade(user_id=other.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"), targets=[],
                             status=UserTradeStatus.ACTIVATED, tracking_kind=None, public_ref="TR-OTHER"))
    db_session.commit()
    return SimpleNamespace(req=SimpleNamespace(headers={"authorization": "x"}), admin_flags=admin_flags)


def _get(setup, ref, tg=97001):
    return asyncio.run(webapp.get_owned_trader_recommendation_detail(tg, ref, setup.req))


@pytest.mark.parametrize("ref", ["TR-D0", "TR-D1"])
def test_a_personal_trade_is_served(setup, ref):
    item = _get(setup, ref)["item"]
    assert item["public_ref"] == ref
    # The detail read passes is_admin explicitly; this actor (97001)
    # is not the configured admin, so the serializer must see False.
    assert item["is_admin"] is False
    assert setup.admin_flags == [False]


@pytest.mark.parametrize("ref", ["TR-D2", "TR-D3", "TR-D4"])
def test_a_watch_item_is_404_in_every_status(setup, ref):
    with pytest.raises(HTTPException) as e:
        _get(setup, ref)
    assert e.value.status_code == 404


def test_another_users_ref_stays_404(setup):
    with pytest.raises(HTTPException) as e:
        _get(setup, "TR-OTHER")
    assert e.value.status_code == 404
