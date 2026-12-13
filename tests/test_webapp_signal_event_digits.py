"""webapp.get_signal_details: an event type with TP and HIT but no digit is skipped with a
type-only DEBUG log; hit detection from well-formed events and the response shape are unchanged.
No current writer emits a digit-free TP...HIT event type (TP{n}_HIT only), so this pins the
defensive branch through the real endpoint function, not a reachable production defect."""
import asyncio
import contextlib
import logging
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest

from capitalguard.domain.entities import RecommendationStatus  # noqa: F401
from capitalguard.infrastructure.db.models import RecommendationStatusEnum
from capitalguard.interfaces.api.routers import webapp



def _entity(event_types):
    v = lambda x: NS(value=x)  # noqa: E731
    return NS(
        asset=v("BTCUSDT"), market="Futures", entry=v(Decimal("100")), stop_loss=v(Decimal("95")),
        side=v("LONG"), status=RecommendationStatusEnum.CLOSED,
        targets=NS(values=[NS(price=v(Decimal("110"))), NS(price=v(Decimal("120")))]),
        events=[NS(event_type=t, event_data={"price": "1"}, event_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc))
                for t in event_types],
    )


def _call(monkeypatch, event_types):
    repo = NS(get=lambda s, i: object(), _to_entity=lambda o: _entity(event_types))
    life = NS(repo=repo)
    price = NS(get_cached_price=lambda *a, **k: asyncio.sleep(0, result=105.0))
    monkeypatch.setattr(webapp, "session_scope", lambda: contextlib.nullcontext(object()))
    req = NS(app=NS(state=NS(services={"lifecycle_service": life, "price_service": price})))
    return asyncio.run(webapp.get_signal_details(1, req))


def _spy(monkeypatch):
    calls = []
    monkeypatch.setattr(webapp, "_log_swallowed", lambda lg, site, exc, **k: calls.append((site, type(exc).__name__, k.get("level"))))
    return calls


def test_digit_free_tp_hit_event_is_skipped_and_logged_type_only(monkeypatch):
    calls = _spy(monkeypatch)
    out = _call(monkeypatch, ["TP_HIT", "TP1_HIT"])
    assert out["ok"] is True
    assert [t["hit"] for t in out["signal"]["targets"]] == [True, False]  # TP1 from the digit event only
    assert calls == [("webapp:1561", "ValueError", logging.DEBUG)]


def test_no_swallow_for_well_formed_events(monkeypatch):
    calls = _spy(monkeypatch)
    out = _call(monkeypatch, ["TP2_HIT"])
    assert out["ok"] is True and [t["hit"] for t in out["signal"]["targets"]] == [False, True]
    assert calls == []


class _EvilType(str):
    """event_type whose digit scan raises `exc`; `TP`/`HIT` membership checks pass."""
    exc = None

    def __contains__(self, item):
        return True

    def __iter__(self):
        raise type(self).exc


def _call_evil(monkeypatch, exc):
    cls = type("E", (_EvilType,), {"exc": exc})
    repo = NS(get=lambda s, i: object(), _to_entity=lambda o: _entity([cls("TP_HIT")]))
    price = NS(get_cached_price=lambda *a, **k: asyncio.sleep(0, result=105.0))
    monkeypatch.setattr(webapp, "session_scope", lambda: contextlib.nullcontext(object()))
    req = NS(app=NS(state=NS(services={"lifecycle_service": NS(repo=repo), "price_service": price})))
    return asyncio.run(webapp.get_signal_details(1, req))


def test_non_valueerror_in_event_scan_is_not_swallowed_by_the_inner_except(monkeypatch):
    calls = _spy(monkeypatch)
    out = _call_evil(monkeypatch, RuntimeError)
    assert calls == [] and out["ok"] is False and out["error"] == "Internal error (RuntimeError)"


def test_cancellation_in_event_scan_propagates(monkeypatch):
    calls = _spy(monkeypatch)
    with pytest.raises(asyncio.CancelledError):
        _call_evil(monkeypatch, asyncio.CancelledError)
    assert calls == []
