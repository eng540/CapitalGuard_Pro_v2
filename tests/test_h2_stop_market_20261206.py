"""H2 (owner approved): STOP_MARKET activates when price crosses entry in the stop direction
(LONG: price >= entry, SHORT: price <= entry); LIMIT is unchanged. The activation price is the first observed price
meeting the condition (entry when the tick range crosses it, the nearest observed bound on a gap). STOP activation
and an SL/TP jump in one tick are processed in one pass: activate first, then SL/TP."""
from tests.reviewed_creation_fixture import persist_reviewed_fixture
import asyncio
from decimal import Decimal as D

import pytest

from capitalguard.application.services.alert_service import AlertService
from capitalguard.infrastructure.db.models import OrderTypeEnum as O, RecommendationStatusEnum as R


class _Life:
    def __init__(self):
        self.activations, self.tps, self.inval = [], [], []

    async def process_activation_event(self, item_id, activation_price=None, late=False):
        self.activations.append((item_id, activation_price, late))

    async def process_invalidation_event(self, item_id):
        self.inval.append(item_id)

    async def process_tp_hit_event(self, item_id, i, price):
        self.tps.append((item_id, i, price))


def _svc():
    s = AlertService.__new__(AlertService)
    s.lifecycle_service = _Life()
    s._mark_mutated = lambda t: None
    return s


def _rec(side, order, entry, sl, tps=("0",)):
    return {"id": 1, "item_type": "recommendation", "status": R.PENDING, "side": side, "order_type": order,
            "entry": D(entry), "stop_loss": D(sl), "targets": [{"price": D(t)} for t in tps], "processed_events": set()}


def _run(s, rec, high, low, close=None):
    return asyncio.run(s._evaluate_core_triggers(rec, D(high), D(low), None if close is None else D(close)))


# LONG STOP entry 100 sl 90: activates when price >= 100
@pytest.mark.parametrize("high,low,expect", [
    ("99", "95", None),            # untouched
    ("100", "98", D("100")),       # exact touch
    ("102", "98", D("100")),       # cross inside the tick
    ("105", "103", D("103")),      # gap above entry: first observed price (nearest bound)
])
def test_long_stop_activation(high, low, expect):
    s = _svc()
    s._first_eval_done = {("recommendation", 1)}  # not the first evaluation after start
    _run(s, _rec("LONG", O.STOP_MARKET, "100", "90"), high, low)
    got = [(p) for (_i, p, _l) in s.lifecycle_service.activations]
    assert got == ([] if expect is None else [expect])


@pytest.mark.parametrize("high,low,expect", [
    ("105", "101", None),
    ("102", "100", D("100")),
    ("102", "98", D("100")),
    ("97", "95", D("97")),
])
def test_short_stop_activation(high, low, expect):
    s = _svc()
    s._first_eval_done = {("recommendation", 1)}
    _run(s, _rec("SHORT", O.STOP_MARKET, "100", "110", ("90",)), high, low)
    got = [p for (_i, p, _l) in s.lifecycle_service.activations]
    assert got == ([] if expect is None else [expect])


def test_limit_semantics_unchanged():
    # Plan stage 5 unified contract: a first observation already beyond the
    # entry proves no touch (wrong-side LIMIT / gap while down) and does not
    # activate; activation needs price to actually reach the entry.
    s = _svc(); s._first_eval_done = {("recommendation", 1)}
    _run(s, _rec("LONG", O.LIMIT, "100", "90"), "99", "95")
    assert s.lifecycle_service.activations == []
    _run(s, _rec("LONG", O.LIMIT, "100", "90"), "100", "99")    # actual touch
    assert len(s.lifecycle_service.activations) == 1
    # Limit-side approach still activates when price comes down to entry.
    s = _svc()
    _run(s, _rec("LONG", O.LIMIT, "100", "90"), "105", "103")
    _run(s, _rec("LONG", O.LIMIT, "100", "90"), "99", "95")
    assert len(s.lifecycle_service.activations) == 1
    s2 = _svc(); s2._first_eval_done = {("recommendation", 1)}
    _run(s2, _rec("LONG", O.LIMIT, "100", "90"), "105", "103")  # above entry: not a LIMIT LONG touch
    assert s2.lifecycle_service.activations == []


def test_gap_and_first_evaluation_are_flagged_late():
    s = _svc(); s._first_eval_done = {("recommendation", 1)}
    _run(s, _rec("LONG", O.STOP_MARKET, "100", "90"), "102", "98")
    assert s.lifecycle_service.activations[0][2] is False          # clean cross at entry
    s = _svc(); s._first_eval_done = {("recommendation", 1)}
    _run(s, _rec("LONG", O.STOP_MARKET, "100", "90"), "105", "103")
    assert s.lifecycle_service.activations[0][2] is True           # gap
    s = _svc()
    _run(s, _rec("LONG", O.STOP_MARKET, "100", "90"), "102", "98")
    assert s.lifecycle_service.activations[0][2] is True           # first evaluation after process start


def test_stop_activation_and_tp_jump_in_one_tick_same_pass():
    s = _svc(); s._first_eval_done = {("recommendation", 1)}
    _run(s, _rec("LONG", O.STOP_MARKET, "100", "90", ("110",)), "112", "99")
    assert len(s.lifecycle_service.activations) == 1
    assert s.lifecycle_service.tps == [(1, 1, D("110"))]


def test_stop_activation_and_sl_jump_in_one_tick_activates_then_closes():
    s = _svc(); s._first_eval_done = {("recommendation", 1)}
    acts = _run(s, _rec("LONG", O.STOP_MARKET, "100", "90"), "101", "85", "88")
    assert len(s.lifecycle_service.activations) == 1 and s.lifecycle_service.inval == []
    assert [(a.reason) for a in acts] == ["SL_HIT"]


# ---- results are evaluated on the activation price (STOP), entry otherwise
def test_effective_entry_prefers_activation_price():
    import types
    from capitalguard.domain.financial_metrics import effective_entry
    assert effective_entry(types.SimpleNamespace(entry=D("100"), entry_activation_price=D("103"))) == D("103")
    assert effective_entry(types.SimpleNamespace(entry=D("100"), entry_activation_price=None)) == D("100")
    assert effective_entry(types.SimpleNamespace(entry=D("100"))) == D("100")  # entity/legacy row without the field


def test_analytics_win_rate_uses_activation_price():
    import types
    from capitalguard.application.services.analytics_service import AnalyticsService
    from capitalguard.domain.entities import RecommendationStatus as RS
    rec = types.SimpleNamespace(status=RS.CLOSED, exit_price=101.0, side="LONG", entry=D("100"),
                                entry_activation_price=D("103"))
    svc = AnalyticsService.__new__(AnalyticsService)
    svc.repo = types.SimpleNamespace(list_all_for_user=lambda s, user_telegram_id: [rec])
    # bought at 103 (gap), closed at 101: a loss, not the +1% that entry 100 would show
    assert svc.win_rate_for_user(None, 1) == 0.0
    rec.entry_activation_price = None
    assert svc.win_rate_for_user(None, 1) == 100.0


def test_activation_event_persists_price_and_late_flag(db_session):
    import asyncio
    from decimal import Decimal
    from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from contextlib import contextmanager
    import capitalguard.application.services.lifecycle_service as ls
    from capitalguard.infrastructure.db.models import Recommendation as _R
    rec = _R(analyst_id=1, asset="ETHUSDT", side="LONG", entry=D("2000"), stop_loss=D("1950"),
             targets=[{"price": "2100", "close_percent": 100.0}], status=R.PENDING, order_type=O.STOP_MARKET,
             market="Futures", is_shadow=False)
    db_session.add(rec)
    db_session.flush()

    @contextmanager
    def scope():
        yield db_session
    svc = LifecycleService.__new__(LifecycleService)
    svc.repo = __import__("capitalguard.infrastructure.db.repository", fromlist=["x"]).RecommendationRepository()
    async def noop(*a, **k):
        return None
    svc.notify_reply = noop
    async def flush(session, *a, **k):
        session.flush()
    svc._commit_and_dispatch = flush
    import pytest as _p
    mp = _p.MonkeyPatch(); mp.setattr(ls, "session_scope", scope)
    try:
        asyncio.run(svc.process_activation_event(rec.id, activation_price=D("2003"), late=True))
    finally:
        mp.undo()
    db_session.expire_all()
    row = db_session.query(Recommendation).filter_by(id=rec.id).one()
    assert row.status == R.ACTIVE and row.entry_activation_price == Decimal("2003") and row.entry_activation_late is True
    ev = db_session.query(RecommendationEvent).filter_by(recommendation_id=rec.id, event_type="ACTIVATED").one()
    assert ev.event_data["late"] is True and ev.event_data["activation_price"] == "2003"


# ---- creation: STOP with entry on the wrong side of the current price is rejected (fail closed without a price)
from unittest.mock import AsyncMock as _AM
from tests.test_p1_unified_activation_20261206 import _service, _analyst, PAYLOAD  # noqa: E402
from tests.test_reconcile_independent_session import registry  # noqa: E402,F401
from capitalguard.application.services.creation_service import RecommendationValidationError  # noqa: E402
from capitalguard.infrastructure.db.models import Recommendation as _Rec  # noqa: E402


def _stop(side, entry, sl, tp):
    return dict(PAYLOAD, order_type="STOP_MARKET", side=side, entry=D(entry), stop_loss=D(sl),
                targets=[{"price": D(tp), "close_percent": 100}])


@pytest.mark.parametrize("which", ["create", "preview"])
@pytest.mark.parametrize("payload,live,ok", [
    (_stop("LONG", "106", "100", "115"), 105.0, True),     # entry above price: a real stop entry
    (_stop("LONG", "100", "95", "110"), 105.0, False),     # entry below price: would trigger at once
    (_stop("LONG", "105", "100", "115"), 105.0, False),    # equal: wrong side
    (_stop("SHORT", "104", "110", "95"), 105.0, True),
    (_stop("SHORT", "106", "112", "95"), 105.0, False),
    (_stop("LONG", "106", "100", "115"), None, False),     # no price: fail closed
])
def test_stop_creation_side_check(registry, monkeypatch, which, payload, live, ok):
    s = registry()
    svc, _ann = _service(monkeypatch)
    svc.price_service.get_cached_price = _AM(return_value=live)
    analyst, _ch = _analyst(s, 880100 + (0 if which == "create" else 1))

    async def go():
        if which == "create":
            return await persist_reviewed_fixture(svc, str(analyst.telegram_user_id), s, **payload)
        return await svc.preview_recommendation_async(user_id=str(analyst.telegram_user_id), db_session=s, **payload)
    if ok:
        asyncio.run(go())
        if which == "create":
            assert s.query(_Rec).one().order_type == O.STOP_MARKET
    else:
        with pytest.raises(RecommendationValidationError) as ei:
            asyncio.run(go())
        if live is None:
            assert "تعذر التحقق من السعر" in str(ei.value)
        else:
            assert "MARKET" in str(ei.value)


def test_limit_creation_is_not_price_checked(registry, monkeypatch):
    s = registry()
    svc, _ann = _service(monkeypatch)
    svc.price_service.get_cached_price = _AM(side_effect=AssertionError("LIMIT must not fetch a price"))
    analyst, _ch = _analyst(s, 880102)
    asyncio.run(persist_reviewed_fixture(svc, str(analyst.telegram_user_id), s, **PAYLOAD))


# ---- display / live PnL surfaces use the activation price too
def _rec_obj(entry="100", act="103", status="ACTIVE", exit_price=None):
    import types
    return types.SimpleNamespace(
        id=1, asset=types.SimpleNamespace(value="BTCUSDT"), side=types.SimpleNamespace(value="LONG"),
        entry=D(entry), entry_activation_price=None if act is None else D(act),
        stop_loss=D("90"), targets=[], status=types.SimpleNamespace(value=status), events=[],
        exit_price=exit_price, live_price=101.0, open_size_percent=100, market="Futures")


def test_ui_realized_pnl_uses_activation_price():
    from capitalguard.interfaces.telegram.ui_texts import calculate_real_pnl
    gap = calculate_real_pnl(_rec_obj(status="CLOSED", exit_price=101.0))
    plain = calculate_real_pnl(_rec_obj(act=None, status="CLOSED", exit_price=101.0))
    assert plain["total_pnl"] == pytest.approx(1.0, abs=0.01) and gap["total_pnl"] == pytest.approx(-1.94, abs=0.01)


def test_ui_live_status_uses_activation_price():
    from capitalguard.interfaces.telegram.ui_texts import _build_status_dashboard
    assert "-1.94" in _build_status_dashboard(_rec_obj()) or "1.94" in _build_status_dashboard(_rec_obj())
    assert "+1.00" in _build_status_dashboard(_rec_obj(act=None)) or "1.00" in _build_status_dashboard(_rec_obj(act=None))


def test_webapp_live_position_uses_activation_price():
    import types
    from capitalguard.interfaces.api.routers import webapp
    ent = types.SimpleNamespace(
        id=1, asset=types.SimpleNamespace(value="BTCUSDT"), side=types.SimpleNamespace(value="LONG"),
        entry=types.SimpleNamespace(value=D("100")), entry_activation_price=D("103"),
        stop_loss=types.SimpleNamespace(value=D("90")), targets=types.SimpleNamespace(values=[]),
        market="Futures", open_size_percent=100, created_at=None, unified_status="ACTIVE")
    out = webapp._serialize_live_position(ent, 101.0)
    assert out["pnl_live_pct"] == pytest.approx(-1.9417, abs=1e-3) and out["entry"] == 103.0
    ent.entry_activation_price = None
    out2 = webapp._serialize_live_position(ent, 101.0)
    assert out2["pnl_live_pct"] == pytest.approx(1.0) and out2["entry"] == 100.0


def _req(services):
    import types as _t
    return _t.SimpleNamespace(app=_t.SimpleNamespace(state=_t.SimpleNamespace(services=services)))


def _ent(act):
    import types as _t
    return _t.SimpleNamespace(
        id=1, asset=_t.SimpleNamespace(value="BTCUSDT"), side=_t.SimpleNamespace(value="LONG"),
        entry=_t.SimpleNamespace(value=D("100")), entry_activation_price=act,
        stop_loss=_t.SimpleNamespace(value=D("90")), targets=_t.SimpleNamespace(values=[]),
        market="Futures", open_size_percent=100, created_at=None, unified_status="ACTIVE",
        status=webapp_mod().RecommendationStatusEnum.ACTIVE, events=[])


def webapp_mod():
    from capitalguard.interfaces.api.routers import webapp
    return webapp


def test_webapp_portfolio_uses_activation_price(monkeypatch):
    import contextlib
    from unittest.mock import AsyncMock
    webapp = webapp_mod()
    monkeypatch.setattr(webapp, "validate_telegram_data", lambda data, token: {"id": 1})

    class _OpenPolicySession:
        """Database session as the owner-controls gate reads it: no
        persisted restriction row, so web personal reads are open."""

        def get(self, model, key, populate_existing=False):
            return None

        def rollback(self):
            pass

    monkeypatch.setattr(webapp, "session_scope",
                        lambda: contextlib.nullcontext(_OpenPolicySession()))
    monkeypatch.setattr(webapp, "_require_workspace_actor", lambda *_: object())
    trade = _rec = None
    class TS:
        def get_open_positions_for_user(self, session, uid, *, scalar_web_only=False):
            assert scalar_web_only is True
            return [_ent(D("103"))]
    class PS:
        get_cached_price = AsyncMock(return_value=101.0)
    out = asyncio.run(webapp.get_user_portfolio("x", _req({"trade_service": TS(), "price_service": PS()})))
    item = out["portfolio"]["items"][0]
    assert item["pnl_live"] == pytest.approx(-1.9417, abs=1e-3) and item["entry"] == 103.0
    class TS2(TS):
        def get_open_positions_for_user(self, session, uid, *, scalar_web_only=False):
            assert scalar_web_only is True
            return [_ent(None)]
    out2 = asyncio.run(webapp.get_user_portfolio("x", _req({"trade_service": TS2(), "price_service": PS()})))
    item2 = out2["portfolio"]["items"][0]
    assert item2["pnl_live"] == pytest.approx(1.0) and item2["entry"] == 100.0
    # An unreadable owner policy still refuses declared (503), never a
    # guessed open: the price check above must not weaken the gate.
    class _BrokenPolicySession(_OpenPolicySession):
        def get(self, model, key, populate_existing=False):
            raise RuntimeError("connection lost")

    monkeypatch.setattr(webapp, "session_scope",
                        lambda: contextlib.nullcontext(_BrokenPolicySession()))
    with pytest.raises(webapp.HTTPException) as refused:
        asyncio.run(webapp.get_user_portfolio(
            "x", _req({"trade_service": TS(), "price_service": PS()})))
    assert refused.value.status_code == 503
    assert refused.value.detail["code"] == "OWNER_CONTROL_UNAVAILABLE"


def test_webapp_signal_details_uses_activation_price(monkeypatch):
    import contextlib
    from unittest.mock import AsyncMock
    webapp = webapp_mod()
    monkeypatch.setattr(webapp, "session_scope", lambda: contextlib.nullcontext(object()))
    class Repo:
        def __init__(self, ent): self._ent = ent
        def get(self, session, rid): return object()
        def _to_entity(self, orm): return self._ent
    class PS:
        get_cached_price = AsyncMock(return_value=101.0)
    class LC:
        def __init__(self, ent): self.repo = Repo(ent)
    out = asyncio.run(webapp.get_signal_details(1, _req({"lifecycle_service": LC(_ent(D("103"))), "price_service": PS()})))
    assert out["signal"]["pnl"] == pytest.approx(-1.9417, abs=1e-3) and out["signal"]["entry"] == 103.0
    out2 = asyncio.run(webapp.get_signal_details(1, _req({"lifecycle_service": LC(_ent(None)), "price_service": PS()})))
    assert out2["signal"]["pnl"] == pytest.approx(1.0) and out2["signal"]["entry"] == 100.0


def test_entity_and_repo_carry_the_activation_price(db_session):
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    from capitalguard.infrastructure.db.models import Recommendation as RM
    row = RM(analyst_id=1, asset="ETHUSDT", side="LONG", entry=D("2000"), stop_loss=D("1950"),
             targets=[{"price": "2100", "close_percent": 100.0}], status=R.ACTIVE, order_type=O.STOP_MARKET,
             market="Futures", is_shadow=False, entry_activation_price=D("2003"))
    db_session.add(row); db_session.flush()
    ent = RecommendationRepository()._to_entity(row)
    assert ent.entry_activation_price == D("2003")


def test_keyboard_status_icon_uses_activation_price():
    import types
    from capitalguard.interfaces.telegram import keyboards as kb
    item = types.SimpleNamespace(status=types.SimpleNamespace(value="ACTIVE"), entry=D("100"),
                                 entry_activation_price=D("103"), stop_loss=D("90"), side="LONG")
    assert kb.StatusDeterminer.determine_icon(item, 101.0) == kb.StatusIcons.LOSS
    item.entry_activation_price = None
    assert kb.StatusDeterminer.determine_icon(item, 101.0) == kb.StatusIcons.PROFIT


def test_keyboard_card_uses_activation_price():
    import types
    from unittest.mock import AsyncMock
    from capitalguard.interfaces.telegram import keyboards as kb

    def _item(act):
        return types.SimpleNamespace(id=1, asset="BTC", side="LONG", market="Futures",
                                     status=types.SimpleNamespace(value="ACTIVE"),
                                     entry=D("100"), entry_activation_price=act, stop_loss=D("90"))

    ps = types.SimpleNamespace(get_cached_price=AsyncMock(return_value=101.0))

    def _text(it):
        mk = asyncio.run(kb.build_open_recs_keyboard([it], 1, ps, "activated"))
        return "\n".join(b.text for row in mk.inline_keyboard for b in row)

    text = _text(_item(D("103")))
    # The activation price still drives both PnL and the entry shown.
    assert "العائد: -1.94%" in text and "الدخول: 103" in text
    text2 = _text(_item(None))
    assert "العائد: +1.00%" in text2 and "الدخول: 100" in text2


@pytest.mark.parametrize('market,price,events,hit', [
    ('Spot', 130.0, ['CREATED_ACTIVE'], False),
    ('Futures', 130.0, ['CREATED_ACTIVE'], False),
    ('Spot', 100.0, ['CREATED_ACTIVE', 'TP1_HIT'], True),
    ('Futures', None, ['CREATED_ACTIVE', 'TP1_HIT'], True),
    ('Spot', 0, ['CREATED_ACTIVE'], False),
    ('Spot', float('nan'), ['CREATED_ACTIVE'], False),
])
def test_signal_details_distinguishes_venue_quote_from_recorded_hit(monkeypatch, market, price, events, hit):
    import contextlib
    from datetime import datetime, timezone
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock

    webapp = webapp_mod()
    monkeypatch.setattr(webapp, 'session_scope', lambda: contextlib.nullcontext(object()))
    rec = _ent(None)
    rec.market = market
    rec.targets.values = [NS(price=NS(value=D('110')))]
    rec.events = [NS(event_type=e, event_timestamp=datetime.now(timezone.utc), event_data={}) for e in events]
    repo = NS(get=lambda *_: object(), _to_entity=lambda _: rec)
    ps = NS(get_cached_price=AsyncMock(return_value=price))
    out = asyncio.run(webapp.get_signal_details(1, _req({'lifecycle_service': NS(repo=repo), 'price_service': ps})))
    assert out['ok'] is True
    signal = out['signal']
    assert signal['market'] == market
    assert signal['targets'][0]['hit'] is hit
    ps.get_cached_price.assert_awaited_once_with('BTCUSDT', market, allow_coingecko=False)
    if price is None or not (price > 0):
        assert signal['live_price'] is None and signal['pnl'] is None
    else:
        assert signal['live_price'] == price and signal['pnl'] == price - 100
