"""Owner item 1a+1b (v4.1 line 205): a WATCH item whose market the post did not state is created but NOT tracked (no price-index entry, no
subscription, no marker, no events) until the owner confirms the market from the follow message. Real services over real rows: the
follow press (_watch_press), the real index builders (AlertService.build_trigger_data_from_orm, RecommendationRepository.
list_all_active_triggers_data), the real confirm (PortfolioController.confirm_market -> confirm_user_trade_market ->
confirm_deferred_follow). Only the Telegram transport and the alert-service refresh notifier are stand-ins. The gap-fill itself (candles
between the run end and the confirm) is the unchanged _adopt_run_boundary; these tests use a fresh run end, so no candle fetch happens."""
import asyncio
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import capitalguard.interfaces.telegram.management_handlers as mh
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.infrastructure.db.models import HistoricalImportBatch, UserTrade, UserTradeEvent
from capitalguard.infrastructure.db.repository import RecommendationRepository
from capitalguard.interfaces.telegram import historical_forwarding_handler as h
from tests.test_follow_adopts_run_20261208 import _press, _run_offer
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401
from tests.test_watch_button_historical_card_20261208 import READING, _batch
import tests.test_follow_adopts_run_20261208 as fa


def _assumed_offer():
    o = _run_offer()
    o["reading"] = {k: v for k, v in READING.items() if k != "market"}     # the post did not state the market
    return o


def _ids(s):
    return {t["id"] for t in RecommendationRepository().list_all_active_triggers_data(s) if t["item_type"] == "user_trade"}


def _alert_svc():
    return AlertService(MagicMock(), None, None, StrategyEngine(lifecycle_service=None))


def _confirm(monkeypatch, s, user, data, svc=None):
    from tests.test_watch_first_caller_20261208 import _svc
    svc = svc or _svc()
    monkeypatch.setattr(mh, "get_service", lambda *a, **k: svc)
    alerts = MagicMock()
    q = SimpleNamespace(data=data, answer=AsyncMock(), message=SimpleNamespace(chat_id=1, message_id=2, reply_text=AsyncMock()))
    ctx = SimpleNamespace(bot_data={"services": {"alert_service": alerts}})
    show = AsyncMock()
    monkeypatch.setattr(mh.PortfolioController, "show_position", show)
    asyncio.run(mh.PortfolioController.confirm_market(SimpleNamespace(callback_query=q), ctx, s, user, mh.TypedCallback.parse(data)))
    return q, alerts, show


def _deferred(registry, monkeypatch, tg):
    s = registry()
    u, _ = _analyst(s, tg)
    b = _batch(s, u, offer=_assumed_offer())
    q = _press(monkeypatch, s, u, b.id)
    row = s.query(UserTrade).one()
    return s, u, b, row, q


def test_an_assumed_market_follow_creates_the_item_but_tracks_nothing(registry, monkeypatch):
    s, u, b, row, q = _deferred(registry, monkeypatch, 884001)
    assert row.tracking_kind == "WATCH" and row.market_assumed is True and row.replay_marker_at is None
    assert [e.event_type for e in s.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == row.id)] == ["FORWARDED"]   # creation's own event only: no WATCH_* event
    s.refresh(b)
    md = b.metadata_json
    assert md["watch_deferred"]["trade_id"] == row.id and "watch_result" not in md and md["watch_offer"]["run"]["replay_run_id"] == 9
    kb = q.message.reply_text.await_args.kwargs["reply_markup"]
    data = [btn.callback_data for r in kb.inline_keyboard for btn in r]
    assert data == [f"pos:mkt:F:{row.id}:{b.id}"] and all(len(d.encode()) <= 64 for d in data)     # Futures only (Spot hidden until 1c)
    assert "بانتظار تأكيد السوق" in q.message.reply_text.await_args.args[0]


def test_the_repository_index_build_excludes_an_unconfirmed_watch_item(registry, monkeypatch):
    s, u, b, row, q = _deferred(registry, monkeypatch, 884011)
    assert row.id not in _ids(s)


def test_the_trigger_builder_returns_nothing_for_an_unconfirmed_watch_item(registry, monkeypatch):
    s, u, b, row, q = _deferred(registry, monkeypatch, 884012)
    assert _alert_svc().build_trigger_data_from_orm(row) is None                    # the creation path (add_trigger_data callers)


def test_stated_market_watch_and_personal_assumed_rows_are_still_indexed(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 884002)
    b = _batch(s, u, offer=fa._run_offer())                                          # stated Futures
    _press(monkeypatch, s, u, b.id)
    watch = s.query(UserTrade).one()
    assert watch.market_assumed is False and watch.id in _ids(s) and _alert_svc().build_trigger_data_from_orm(watch) is not None
    watch.tracking_kind, watch.market_assumed = None, True                           # a PERSONAL row with an assumed market: unchanged
    s.commit()
    assert watch.id in _ids(s) and _alert_svc().build_trigger_data_from_orm(watch) is not None


def test_a_second_press_makes_no_second_row_and_still_offers_the_confirm_button(registry, monkeypatch):
    s, u, b, row, q = _deferred(registry, monkeypatch, 884003)
    q2 = _press(monkeypatch, s, u, b.id)
    assert s.query(UserTrade).count() == 1
    assert "بانتظار تأكيد السوق" in q2.answer.await_args.args[0]
    kb = q2.message.reply_text.await_args.kwargs["reply_markup"]
    assert [btn.callback_data for r in kb.inline_keyboard for btn in r] == [f"pos:mkt:F:{row.id}:{b.id}"]     # Futures only: no Spot button
    assert "Spot" in q2.message.reply_text.await_args.args[0] and "قريبًا" in q2.message.reply_text.await_args.args[0]


def test_the_follow_message_offers_no_spot_button_and_says_spot_is_coming_soon(registry, monkeypatch):
    s, u, b, row, q = _deferred(registry, monkeypatch, 884010)
    kb = q.message.reply_text.await_args.kwargs["reply_markup"]
    data = [btn.callback_data for r in kb.inline_keyboard for btn in r]
    assert data == [f"pos:mkt:F:{row.id}:{b.id}"] and not any(":S:" in d for d in data)
    assert "Spot" in q.message.reply_text.await_args.args[0] and "قريبًا" in q.message.reply_text.await_args.args[0]
    from capitalguard.interfaces.telegram.keyboards import build_user_trade_control_keyboard
    personal = build_user_trade_control_keyboard(row.id, "WATCHLIST", market_assumed=True)     # a personal assumed row keeps both buttons
    assert any(":S:" in btn.callback_data for r in personal.inline_keyboard for btn in r)


def test_a_deferred_item_whose_run_ended_two_days_ago_confirms_as_partial_with_its_event(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 884011)
    offer = _assumed_offer()
    offer["run"]["coverage_end"] = (datetime.now(timezone.utc) - timedelta(days=2)).replace(second=0, microsecond=0).isoformat()
    b = _batch(s, u, offer=offer)
    _press(monkeypatch, s, u, b.id)
    row = s.query(UserTrade).one()
    q, alerts, _ = _confirm(monkeypatch, s, u, f"pos:mkt:F:{row.id}:{b.id}")           # same market (Futures): the only confirm offered
    s.refresh(row); s.refresh(b)
    assert row.market_assumed is False and row.market == "Futures" and row.replay_marker_at is None      # PARTIAL: no marker, live tracking from now
    assert b.metadata_json["watch_result"]["gap"] == "PARTIAL" and b.metadata_json["watch_result"]["boundary"] is None
    assert b.metadata_json["watch_result"]["trade_id"] == row.id
    assert [e.event_type for e in s.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == row.id)].count("WATCH_REPLAY_PARTIAL") == 1
    assert row.id in _ids(s)                                                            # it is in the index


def test_confirm_starts_tracking_once_from_the_stored_run(registry, monkeypatch):
    s, u, b, row, _q = _deferred(registry, monkeypatch, 884004)
    calls = []
    orig = LifecycleService.adopt_historical_run_boundary
    monkeypatch.setattr(LifecycleService, "adopt_historical_run_boundary", staticmethod(lambda *a, **k: calls.append(a[1]) or orig(*a, **k)))
    q, alerts, show = _confirm(monkeypatch, s, u, f"pos:mkt:F:{row.id}:{b.id}")
    s.refresh(row); s.refresh(b)
    assert row.market_assumed is False and row.market == "Futures" and row.replay_marker_at.replace(tzinfo=timezone.utc) == fa.END
    assert b.metadata_json["watch_result"]["trade_id"] == row.id and "watch_deferred" in b.metadata_json and calls == [row.id]
    assert alerts.note_committed_mutation.call_count == 2 and alerts.schedule_rebuild_index.call_count == 1
    show.assert_not_called()                                                         # a followed item is not a portfolio position
    assert "التتبع الحي يكمل من" in q.message.reply_text.await_args.args[0]
    assert row.id in _ids(s) and _alert_svc().build_trigger_data_from_orm(row) is not None   # now it enters the index (once)
    # double confirm: nothing is written again (market_assumed IS TRUE is the only gate), no second adoption, no refresh
    events = s.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == row.id).count()
    q2, alerts2, _ = _confirm(monkeypatch, s, u, f"pos:mkt:F:{row.id}:{b.id}")
    assert calls == [row.id] and alerts2.schedule_rebuild_index.call_count == 0
    assert s.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == row.id).count() == events


def test_the_batch_id_in_the_button_is_never_trusted(registry, monkeypatch):
    s, u, b, row, _q = _deferred(registry, monkeypatch, 884005)
    other, _ = _analyst(s, 884006)
    foreign = _batch(s, other, offer=_assumed_offer())
    foreign.metadata_json = {**foreign.metadata_json, "watch_deferred": {"trade_id": row.id, "run": {"coverage_end": fa.END.isoformat()}}}
    wrong_trade = _batch(s, u, offer=_assumed_offer())
    wrong_trade.metadata_json = {**wrong_trade.metadata_json, "watch_deferred": {"trade_id": row.id + 999}}
    no_deferred = _batch(s, u, offer=_assumed_offer())
    s.commit()
    for data in (f"pos:mkt:F:{row.id}:999999",           # forged batch id
                 f"pos:mkt:F:{row.id}:{foreign.id}",     # another user's batch naming this trade
                 f"pos:mkt:F:{row.id}:{wrong_trade.id}", # this user's batch naming another trade
                 f"pos:mkt:F:{row.id}:{no_deferred.id}", # this user's batch with no deferred item
                 f"pos:mkt:F:{row.id}"):                 # a WATCH row with no batch at all
        q, alerts, _ = _confirm(monkeypatch, s, u, data)
        s.refresh(row)
        assert row.market_assumed is True and row.replay_marker_at is None and alerts.schedule_rebuild_index.call_count == 0, data
        q.answer.assert_awaited_once()
    # the same batch for the OTHER user's account is also refused
    q, alerts, _ = _confirm(monkeypatch, s, other, f"pos:mkt:F:{row.id}:{b.id}")
    s.refresh(row)
    assert row.market_assumed is True and row.replay_marker_at is None


def test_an_expired_item_and_a_spot_flip_are_refused_and_write_nothing(registry, monkeypatch):
    s, u, b, row, _q = _deferred(registry, monkeypatch, 884007)
    q, alerts, _ = _confirm(monkeypatch, s, u, f"pos:mkt:S:{row.id}:{b.id}")      # flip to Spot: needs its own run (1c), not here
    s.refresh(row)
    assert row.market_assumed is True and row.market == "Futures" and row.replay_marker_at is None and alerts.schedule_rebuild_index.call_count == 0
    assert "غير متاح" in q.answer.await_args.args[0]
    row.original_published_at = datetime.now(timezone.utc) - timedelta(days=31)
    s.commit()
    q, alerts, _ = _confirm(monkeypatch, s, u, f"pos:mkt:F:{row.id}:{b.id}")
    s.refresh(row)
    assert row.market_assumed is True and row.replay_marker_at is None and row.id not in _ids(s) and "انتهت" in q.answer.await_args.args[0]


def test_the_condition_has_one_owner():
    root = Path(__file__).resolve().parents[1] / "src" / "capitalguard"
    offenders = []
    for p in root.rglob("*.py"):
        if p.name == "unconfirmed_watch.py":
            continue
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]
            if "market_assumed" in code and re.search(r"""['"]WATCH['"]""", code):
                offenders.append(f"{p.relative_to(root)}:{n}")
    assert offenders == []
