"""Web consumer boundary contract: tradingview static 400, WebCommandError
safe-wrap, PerformanceRepository typed errors. SECRET negative controls."""
import logging
import types

import pytest
from fastapi import HTTPException

from capitalguard.application.services import web_command_service as wcs
from capitalguard.infrastructure.db.performance_repository import PerformanceRepository

SECRET = "s3cr3t-web-boundary-DO-NOT-LEAK-4f5e6d"


def _assert_logs_clean(caplog):
    for rec in caplog.records:
        assert SECRET not in rec.getMessage()
        assert rec.exc_info is None, "traceback must not be attached"


class _BoomSession:
    def execute(self, *a, **k):
        raise RuntimeError(SECRET)


def test_repo_funnel_error_is_static_and_logs_typed(caplog):
    repo = PerformanceRepository(_BoomSession())
    with caplog.at_level(logging.DEBUG):
        res = repo.get_trader_funnel_metrics(1)
    assert res == {"error": "internal"}
    assert SECRET not in str(res)
    _assert_logs_clean(caplog)


def test_repo_summary_error_is_static_and_logs_typed(caplog):
    repo = PerformanceRepository(_BoomSession())
    with caplog.at_level(logging.DEBUG):
        res = repo.get_activated_portfolio_summary(1)
    assert res == {"error": "internal"}
    _assert_logs_clean(caplog)


def test_repo_closed_list_error_is_empty_and_logs_typed(caplog):
    repo = PerformanceRepository(_BoomSession())
    with caplog.at_level(logging.DEBUG):
        res = repo.get_closed_activated_trades_for_user(1)
    assert res == []
    _assert_logs_clean(caplog)


def test_wrap_command_error_plain_valueerror_static(caplog):
    with caplog.at_level(logging.DEBUG):
        err = wcs._wrap_command_error(ValueError(SECRET))
    assert str(err) == "Command rejected: invalid command parameters"
    assert SECRET not in str(err)
    _assert_logs_clean(caplog)


def test_wrap_command_error_safe_class_passes_text(caplog):
    from capitalguard.application.services.historical_signal_materialization_service import (
        HistoricalSignalMaterializationBlocked,
    )
    with caplog.at_level(logging.DEBUG):
        err = wcs._wrap_command_error(HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:DRAFT_NOT_FOUND"))
    assert isinstance(err, wcs.WebCommandError)
    assert str(err) == "MATERIALIZATION_BLOCKED:DRAFT_NOT_FOUND"
    _assert_logs_clean(caplog)


def test_wrap_command_error_passthrough_same_class(caplog):
    original = wcs.WebCommandError("Owner authorization required")
    with caplog.at_level(logging.DEBUG):
        err = wcs._wrap_command_error(original)
    assert err is original
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_tradingview_valueerror_static_400_detail(monkeypatch, caplog):
    from capitalguard.interfaces.webhook import tradingview as tv

    monkeypatch.setattr(tv.settings, "TV_WEBHOOK_SECRET", "x-secret")

    class BoomTradeService:
        def __init__(self):
            pass

    def boom_scope():
        raise ValueError(SECRET)

    monkeypatch.setattr(tv, "session_scope", boom_scope)
    payload = types.SimpleNamespace(symbol="BTCUSDT", side="long", market="Futures",
                                    entry=1, stop_loss=1, targets=[])
    request = types.SimpleNamespace(headers={"X-TV-Secret": "x-secret"})
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HTTPException) as ei:
            await tv.tradingview_webhook(payload, request, BoomTradeService())
    assert ei.value.status_code == 400
    assert ei.value.detail == "Invalid TradingView signal payload."
    assert SECRET not in str(ei.value.detail)
    _assert_logs_clean(caplog)


def _materialize_service(monkeypatch, raising):
    from capitalguard.application.services import historical_signal_materialization_service as hsms

    svc = wcs.WebCommandService()
    monkeypatch.setattr(svc, "_require_owner", lambda session, tid: types.SimpleNamespace(id=1))
    monkeypatch.setattr(svc, "_replay_or_reject", lambda session, **k: None)

    def boom(self, session, draft_id):
        raise raising

    monkeypatch.setattr(hsms.HistoricalSignalMaterializationService, "materialize", boom)
    return svc


def test_wrap_site_plain_valueerror_static_through_materialize(monkeypatch, caplog):
    svc = _materialize_service(monkeypatch, ValueError(SECRET))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(wcs.WebCommandError) as ei:
            svc.materialize_accepted_historical_draft(
                types.SimpleNamespace(), actor_telegram_id=1, draft_id=1,
                idempotency_key="abcdefgh-1")
    assert str(ei.value) == "Command rejected: invalid command parameters"
    assert SECRET not in str(ei.value)
    _assert_logs_clean(caplog)


def test_wrap_site_safe_class_text_preserved_through_materialize(monkeypatch, caplog):
    from capitalguard.application.services.historical_signal_materialization_service import (
        HistoricalSignalMaterializationBlocked,
    )
    svc = _materialize_service(monkeypatch, HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:DRAFT_NOT_FOUND"))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(wcs.WebCommandError) as ei:
            svc.materialize_accepted_historical_draft(
                types.SimpleNamespace(), actor_telegram_id=1, draft_id=1,
                idempotency_key="abcdefgh-1")
    assert str(ei.value) == "MATERIALIZATION_BLOCKED:DRAFT_NOT_FOUND"
    _assert_logs_clean(caplog)


# --- REVISE-small delta: through-site probes for the remaining 3 wrap sites,
# intake echo hardening, and materialization conflict-field boundedness ---


class _FakeScalars:
    def __init__(self, first=None):
        self._first = first

    def first(self):
        return self._first

    def all(self):
        return []


class _FakeResult:
    def __init__(self, first=None):
        self._first = first

    def scalars(self):
        return _FakeScalars(self._first)


class _ReplaySignalSession:
    """Session double for replay_g6_historical_signal."""

    def __init__(self, signal, materialization):
        self._signal = signal
        self._materialization = materialization

    def get(self, model, key):
        return self._signal

    def execute(self, *a, **k):
        return _FakeResult(first=self._materialization)


class _ReceiptSession:
    """Session double for retry_g6_historical_receipt."""

    def __init__(self, receipt):
        self._receipt = receipt

    def get(self, model, key):
        return self._receipt


def _g6_service(monkeypatch):
    from capitalguard.application.services import historical_market_replay_service as hmrs

    svc = wcs.WebCommandService()
    monkeypatch.setattr(svc, "_require_owner", lambda session, tid: types.SimpleNamespace(id=1))
    monkeypatch.setattr(svc, "_replay_or_reject", lambda session, **k: None)
    return svc, hmrs


def test_wrap_site_retry_g6_plain_valueerror_static(monkeypatch, caplog):
    svc, hmrs = _g6_service(monkeypatch)

    def boom(self, session, receipt_id):
        raise ValueError(SECRET)

    monkeypatch.setattr(hmrs.HistoricalMarketReplayService, "retry_g6", boom)
    session = _ReceiptSession(types.SimpleNamespace(id=1))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(wcs.WebCommandError) as ei:
            svc.retry_g6_historical_receipt(session, actor_telegram_id=1, receipt_id=1,
                                            idempotency_key="abcdefgh-1")
    assert str(ei.value) == "Command rejected: invalid command parameters"
    assert SECRET not in str(ei.value)
    _assert_logs_clean(caplog)


def test_wrap_site_replay_g6_plain_valueerror_static(monkeypatch, caplog):
    from datetime import datetime, timezone

    svc, hmrs = _g6_service(monkeypatch)

    def boom(self, session, **k):
        raise ValueError(SECRET)

    monkeypatch.setattr(hmrs.HistoricalMarketReplayService, "replay_g6", boom)
    signal = types.SimpleNamespace(id=1, decision_timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc))
    session = _ReplaySignalSession(signal, types.SimpleNamespace(id=7))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(wcs.WebCommandError) as ei:
            svc.replay_g6_historical_signal(session, actor_telegram_id=1, signal_id=1,
                                            idempotency_key="abcdefgh-1")
    assert str(ei.value) == "Command rejected: invalid command parameters"
    assert SECRET not in str(ei.value)
    _assert_logs_clean(caplog)


class _FakeQuery:
    def __init__(self, trade):
        self._trade = trade

    def filter(self, *a, **k):
        return self

    def with_for_update(self):
        return self

    def first(self):
        return self._trade


class _ActivationSession:
    def __init__(self, trade):
        self._trade = trade

    def query(self, *a, **k):
        return _FakeQuery(self._trade)


@pytest.mark.asyncio
async def test_wrap_site_continuum_activation_plain_valueerror_static(monkeypatch, caplog):
    from capitalguard.infrastructure.db.models import UserTradeStatusEnum

    svc = wcs.WebCommandService()
    monkeypatch.setattr(wcs.UserRepository, "find_by_telegram_id",
                        lambda self, tid: types.SimpleNamespace(id=1, is_active=True))
    monkeypatch.setattr(svc, "_replay_or_reject", lambda session, **k: None)
    trade = types.SimpleNamespace(
        id=5, user_id=1, public_ref="ref-abc", source_type="CONTINUUM_HANDOFF",
        status=UserTradeStatusEnum.PENDING_ACTIVATION, asset="BTCUSDT",
    )

    class _PriceSvc:
        async def get_cached_price(self, *a, **k):
            return 100.0

    class _BoomLifecycle:
        async def activate_pending_user_trade_async(self, *a, **k):
            raise ValueError(SECRET)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(wcs.WebCommandError) as ei:
            await svc.activate_continuum_user_trade(
                _ActivationSession(trade), actor_telegram_id=1, public_ref="ref-abc",
                idempotency_key="abcdefgh-1",
                lifecycle_service=_BoomLifecycle(), price_service=_PriceSvc())
    assert str(ei.value) == "Command rejected: invalid command parameters"
    assert SECRET not in str(ei.value)
    _assert_logs_clean(caplog)


def test_intake_unsupported_source_kind_does_not_reflect_caller_value():
    from capitalguard.application.services.historical_web_intake_service import (
        HistoricalWebIntakeError, HistoricalWebIntakeService,
    )

    svc = HistoricalWebIntakeService()
    with pytest.raises(HistoricalWebIntakeError) as ei:
        svc.create_batch(types.SimpleNamespace(), requested_by_user_id=1,
                         source_kind=SECRET, input_mode="PASTE", items=[{"x": 1}])
    assert SECRET not in str(ei.value)
    for allowed in sorted(svc.ALLOWED_SOURCE_KINDS):
        assert allowed in str(ei.value)


def test_intake_unsupported_input_mode_does_not_reflect_caller_value():
    from capitalguard.application.services.historical_web_intake_service import (
        HistoricalWebIntakeError, HistoricalWebIntakeService,
    )

    svc = HistoricalWebIntakeService()
    with pytest.raises(HistoricalWebIntakeError) as ei:
        svc.create_batch(types.SimpleNamespace(), requested_by_user_id=1,
                         source_kind="TELEGRAM_EXPORT", input_mode=SECRET, items=[{"x": 1}])
    assert SECRET not in str(ei.value)
    for allowed in sorted(svc.ALLOWED_INPUT_MODES):
        assert allowed in str(ei.value)


def test_materialization_conflict_lists_only_internal_unique_fields(db_session):
    """A caller-influenced field_type outside UNIQUE_FIELDS and raw candidate
    values must never join the MATERIALIZATION_BLOCKED message."""
    from sqlalchemy import select

    from capitalguard.application.services.historical_signal_materialization_service import (
        HistoricalSignalMaterializationBlocked, HistoricalSignalMaterializationService,
    )
    from capitalguard.infrastructure.db.models import (
        HistoricalContentInterpretation, HistoricalFinancialCandidate,
    )
    from tests.test_historical_signal_materialization_service import accepted_g5_draft

    draft, revision = accepted_g5_draft(db_session)
    interpretation = db_session.execute(
        select(HistoricalContentInterpretation).where(
            HistoricalContentInterpretation.revision_id == revision.id)
    ).scalar_one()

    def _candidate(field_type, value, marker):
        c = HistoricalFinancialCandidate(
            interpretation_id=interpretation.id, field_type=field_type,
            value_json={"value": value}, normalized_value=f"n-{marker}",
            span_text=f"s-{marker}", confidence_score=1, status="CANDIDATE",
            extractor_version="t", provenance_json={}, review_status="ACCEPTED",
        )
        db_session.add(c)
        db_session.flush()
        return c

    extra = [
        _candidate("ENTRY", SECRET, "a").id,          # real conflict, secret value
        _candidate("ENTRY", "other", "b").id,
        _candidate("CALLERFIELD", "1", "c").id,       # conflict outside UNIQUE_FIELDS
        _candidate("CALLERFIELD", "2", "d").id,
    ]
    chain = dict(draft.evidence_chain_json or {})
    chain["candidate_ids"] = list(chain.get("candidate_ids") or []) + extra
    draft.evidence_chain_json = chain
    db_session.flush()

    with pytest.raises(HistoricalSignalMaterializationBlocked) as ei:
        HistoricalSignalMaterializationService().materialize(db_session, draft_id=draft.id)
    msg = str(ei.value)
    assert msg.startswith("MATERIALIZATION_BLOCKED:CANDIDATE_CONFLICT:")
    assert "ENTRY" in msg
    assert "CALLERFIELD" not in msg
    assert SECRET not in msg


@pytest.mark.asyncio
async def test_tradingview_h2_stop_rejection_is_400(monkeypatch, caplog):
    """H2: a wrong-side STOP_MARKET signal raises RecommendationValidationError in the
    create path; the webhook must answer HTTP 400 (not 500) with the static detail."""
    import contextlib
    from decimal import Decimal as _D
    from capitalguard.application.services.creation_service import RecommendationValidationError
    from capitalguard.interfaces.webhook import tradingview as tv

    monkeypatch.setattr(tv.settings, "TV_WEBHOOK_SECRET", "x-secret")
    monkeypatch.setattr(tv, "session_scope", lambda: contextlib.nullcontext(object()))

    analyst = types.SimpleNamespace(id=7, telegram_user_id=123, user_type=tv.UserType.ANALYST)
    monkeypatch.setattr(tv.UserRepository, "find_by_telegram_id", lambda self, tid: analyst)

    from capitalguard.infrastructure.db import repository as repo_mod
    monkeypatch.setattr(repo_mod.ChannelRepository, "list_by_analyst", lambda self, uid, only_active=True: [])

    class RejectingTradeService:
        async def create_and_publish_recommendation_async(self, **k):
            assert k["order_type"] == "STOP_MARKET"
            raise RecommendationValidationError(
                "سعر الدخول لأمر STOP_MARKET في الجهة الخاطئة من السعر الحالي، وسيُفعَّل فوراً. استخدم MARKET.")

    payload = types.SimpleNamespace(symbol="BTCUSDT", side="long", market="Futures",
                                    entry=_D("100"), stop_loss=_D("95"), targets=[_D("110")],
                                    notes=None, order_type="STOP_MARKET")
    request = types.SimpleNamespace(headers={"X-TV-Secret": "x-secret"})
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HTTPException) as ei:
            await tv.tradingview_webhook(payload, request, RejectingTradeService())
    assert ei.value.status_code == 400
    assert ei.value.detail == "Invalid TradingView signal payload."
    _assert_logs_clean(caplog)
