"""Engine TRAILING stop moves: every move is a recorded SL_UPDATED event with its exact value; none is a channel message.
The channel hears once when the strategy is set (Arabic, no internal ids), then on stop hit / close (paths untouched)."""
import asyncio
import re
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import lifecycle_service as ls
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.domain.entities import RecommendationStatus
from capitalguard.domain.protection_policy import describe_trailing_ar

D = Decimal
T = [{"price": "50000", "close_percent": 100}]


class _FakeSession:
    def __init__(self):
        self.events = []

    def add(self, obj):
        self.events.append(obj)

    def query(self, model):
        outer = self

        class Q:
            def filter_by(self, **kw):
                return self

            def filter(self, *a):
                # _event_key excludes PRIVATE_NOTICE_INTENT rows with a
                # filter() since outputs-C; the fake's recorded events
                # are never intents, so the predicate changes nothing.
                return self

            def order_by(self, *a):
                return self

            def first(self):
                sl = [e for e in outer.events if getattr(e, "event_type", None) == "SL_UPDATED"]
                return sl[-1] if sl else None
        return Q()


def _life(monkeypatch):
    repo = MagicMock()
    rec = MagicMock()
    rec.id = 5
    rec.status = RecommendationStatus.ACTIVE
    rec.side = "LONG"
    rec.entry = D("40000")
    rec.stop_loss = D("44000")
    rec.targets = T
    rec.native_order_kind = None
    repo.get_for_update.return_value = rec
    life = LifecycleService(repo=repo, notifier=MagicMock())
    life.notify_reply = AsyncMock()
    life._commit_and_dispatch = AsyncMock()
    life._sync_tracked_trades_from_recommendation = AsyncMock()
    monkeypatch.setattr(ls, "stage_terms_amendment", lambda *a, **k: None)
    monkeypatch.setattr(ls, "_require_rec_owner", lambda *a, **k: None)
    return life, rec


def _move(life, session, sl, mode="TRAILING"):
    asyncio.run(life.update_sl_for_user_async(5, None, D(sl), session, engine_mode=mode))


CHAIN = ["44497.7775", "44497.7874", "44498.6487", "44498.9", "44499.2", "44499.31"]


def test_micro_move_chain_sends_zero_notices_but_records_every_event_exactly(monkeypatch):
    life, rec = _life(monkeypatch)
    s = _FakeSession()
    for v in CHAIN:
        rec.stop_loss = D(v) - D("1")  # previous stop; only the value moved to matters here
        _move(life, s, v)
    assert life.notify_reply.await_count == 0
    ev = [e for e in s.events if e.event_type == "SL_UPDATED"]
    assert [e.event_data["new"] for e in ev] == CHAIN  # exact, none dropped
    assert all(e.event_data == {"new": e.event_data["new"], "mode": "TRAILING"} for e in ev)
    # state is rebuilt from the recorded events only: a fresh service instance (restart) behaves the same
    life2, rec2 = _life(monkeypatch)
    _move(life2, s, "44500.1")
    assert life2.notify_reply.await_count == 0


def test_manual_and_breakeven_paths_keep_their_existing_notice(monkeypatch):
    life, rec = _life(monkeypatch)
    s = _FakeSession()
    rec.stop_loss = D("44000")
    _move(life, s, "39000", mode=None)
    assert life.notify_reply.await_args.args[1].__contains__("عُدّل وقف الخسارة")
    # Committed stop edit carries the replaced stop: stop history
    # derives its origin point from the first edit's "old".
    manual = [e for e in s.events if e.event_type == "SL_UPDATED"][-1]
    assert manual.event_data == {"new": "39000", "old": "44000",
                                 "mode": "MANUAL"}
    life.notify_reply.reset_mock()
    rec.stop_loss = D("39000")
    _move(life, s, "44500", mode="BREAK_EVEN")
    assert life.notify_reply.await_args.args[1].__contains__("عُدّل وقف الخسارة")
    # Engine moves are excluded from stop history; no "old".
    engine = [e for e in s.events if e.event_type == "SL_UPDATED"][-1]
    assert engine.event_data == {"new": "44500", "mode": "BREAK_EVEN"}


def test_arabic_rule_text_follows_the_engine_unit_rule():
    assert "5%" in describe_trailing_ar(D("5"), "LONG", unit="percentage") and "أسفل أعلى" in describe_trailing_ar(D("5"), "LONG")
    assert "أعلى أدنى" in describe_trailing_ar(D("5"), "SHORT")
    assert "فرق سعر" in describe_trailing_ar(D("500"), "LONG", unit="price_distance")
    assert not re.search(r"[A-Za-z]", describe_trailing_ar(D("5"), "LONG"))


def test_notify_reply_show_ref_false_omits_the_internal_ids():
    life = LifecycleService(repo=MagicMock(), notifier=MagicMock())
    rec = MagicMock(public_ref="REC-ABC", id=5)
    rec.analyst.analyst_code = "AN-7"
    life.repo.get.return_value = rec
    life.repo.get_published_messages.return_value = []
    life.outbox_service = MagicMock()
    sess = MagicMock()
    asyncio.run(life.notify_reply(5, "نص", sess, show_ref=False))
    asyncio.run(life.notify_reply(5, "text", sess))
    texts = [c.kwargs["payload"]["text"] for c in life.outbox_service.enqueue_operation.call_args_list]
    assert texts[0] == "نص"
    assert texts[1] == "text"  # channel copy never gets record or analyst identifiers


def test_chain_then_strategy_change_then_chain_is_one_message_total(monkeypatch):
    life, rec = _life(monkeypatch)
    s = _FakeSession()
    for v in CHAIN:
        _move(life, s, v)
    assert life.notify_reply.await_count == 0
    # one strategy-change message, produced by the existing set_exit_strategy_async path
    from tests.test_trailing_text_20261201 import _life_for_notice, _rec as _trec
    l2 = _life_for_notice(_trec())
    asyncio.run(l2.set_exit_strategy_async(1, "", "TRAILING", trailing_value=D("0.5"), active=True, session=MagicMock()))
    assert l2.notify_reply.await_count == 1
    text = l2.notify_reply.await_args.args[1]
    assert "الوقف المتحرك" in text and not re.search(r"REC|AN-|🆔|Strategy", text)
    for v in CHAIN:
        _move(life, s, v)
    assert life.notify_reply.await_count == 0


def test_full_sequence_switch_then_micro_moves_then_real_stop_hit_then_reevaluation(monkeypatch):
    """One record, real notify_reply into a capturing outbox: conversion notice, the one break-even
    crossing notice (owner calibration 2026-12-23 18:42), then silent micro moves, the real
    trailing stop hit, then a repeated evaluation of the same hit. Arabic, no ids."""
    from types import SimpleNamespace
    from capitalguard.infrastructure.db.models import RecommendationStatusEnum

    rec = SimpleNamespace(id=1, public_ref="REC-ABCDEF", analyst=SimpleNamespace(analyst_code="AN-7"),
                          status=RecommendationStatusEnum.ACTIVE, analyst_id=1, open_size_percent=D("100"),
                          asset="BTCUSDT", market="Futures", side="LONG", entry=D("40000"), stop_loss=D("39000"),
                          targets=[{"price": "50000", "close_percent": 100}], order_type="LIMIT",
                          exit_strategy="CLOSE_AT_FINAL_TP", leverage_x=None, profit_stop_mode="NONE",
                          profit_stop_active=False, profit_stop_price=None, profit_stop_trailing_value=None,
                          profit_stop_trailing_unit=None, break_even_after_profit_pct=None, break_even_buffer=D("0"),
                          is_shadow=False, native_order_kind=None, exit_price=None, closed_at=None, events=[])

    class Repo:
        def get_for_update(self, s, i): return rec
        def get(self, s, i): return rec
        def get_published_messages(self, s, i): return []
        def _to_entity(self, r): return r

    class Sess(_FakeSession):
        def flush(self): pass
        def commit(self): pass
        def query(self, model):
            q = super().query(model)
            q.all = lambda: []
            return q

    class Q2:  # PublicationDelivery lookups: nothing sent before
        pass

    sess = Sess()
    outbox = MagicMock()
    life = LifecycleService(repo=Repo(), notifier=MagicMock(), outbox_service=outbox)
    life._commit_and_dispatch = AsyncMock()
    life._sync_tracked_trades_from_recommendation = AsyncMock()
    monkeypatch.setattr(ls, "stage_terms_amendment", lambda *a, **k: None)
    monkeypatch.setattr(ls, "_require_rec_owner", lambda *a, **k: None)

    asyncio.run(life.set_exit_strategy_async(1, "", "TRAILING", trailing_value=D("2"), active=True, session=sess, trailing_unit="percentage"))
    for v in CHAIN:
        asyncio.run(life.update_sl_for_user_async(1, None, D(v), sess, engine_mode="TRAILING"))
    asyncio.run(life.close_recommendation_async(1, None, D("44499.31"), sess, "SL_HIT"))
    asyncio.run(life.close_recommendation_async(1, None, D("44499.31"), sess, "SL_HIT"))  # re-evaluation: no repeat

    texts = [c.kwargs["payload"]["text"] for c in outbox.enqueue_operation.call_args_list]
    ops = [c.args[3] for c in outbox.enqueue_operation.call_args_list]
    assert len(texts) == 3 and ops == ["REPLY", "REPLY", "CLOSE"]
    assert "الوقف المتحرك" in texts[0] and "التعادل" in texts[1] and "أُغلقت بالوقف المتحرك" in texts[2]
    for t in texts:
        assert not re.search(r"REC|AN-|🆔|Recommendation|Closed|Strategy|Updated", t)
    # internal record is complete and exact: protection update, six trailing moves, one final close
    kinds = [getattr(e, "event_type", None) for e in sess.events]
    assert [e.event_data["new"] for e in sess.events if getattr(e, "event_type", None) == "SL_UPDATED"] == CHAIN
    assert kinds.count("FINAL_CLOSE") == 1


def test_plain_stop_hit_without_trailing_keeps_the_existing_close_notice():
    from types import SimpleNamespace
    from capitalguard.infrastructure.db.models import RecommendationStatusEnum
    rec = SimpleNamespace(id=1, public_ref="REC-1", status=RecommendationStatusEnum.ACTIVE, analyst_id=1,
                          open_size_percent=D("100"), entry=D("100"), side="LONG", asset="BTCUSDT",
                          stop_loss=D("90"), targets=[], events=[], native_order_kind=None, market="Futures", profit_stop_active=False, profit_stop_mode="NONE")
    from tests.test_financial_trading_reality_regression_matrix import _FakeRepo, _FakeSession as _FS
    svc = LifecycleService(_FakeRepo(rec), SimpleNamespace())
    svc._sync_tracked_trades_from_recommendation = AsyncMock()
    svc._commit_and_dispatch = AsyncMock()
    svc.notify_reply = AsyncMock()
    class Sess(_FS):
        def flush(self): pass
        def query(self, _model):
            return SimpleNamespace(filter_by=lambda **_: SimpleNamespace(all=lambda: self.added))

    asyncio.run(svc.close_recommendation_async(1, None, D("90"), Sess(), "SL_HIT"))
    assert "أُغلقت عند الوقف" in svc.notify_reply.await_args.args[1]
    assert "show_ref" not in svc.notify_reply.await_args.kwargs
