"""Creation service error contract: logs type-only, user-facing error text
only from the by-design validation (ValueError) path.

The ValueError return of str(e) is a documented user-facing validation
contract: create_trade_from_forwarding_async's validation messages are
static domain text intended for the user (rendered escaped by the telegram
handlers). Generic exceptions must never leak: static return, typed log,
session rollback preserved.
"""
import logging
import types

import pytest

from capitalguard.application.services import creation_service
from capitalguard.application.services.creation_service import CreationService

SECRET = "s3cr3t-create-detail-DO-NOT-LEAK-8b7a6c"


def _svc():
    return CreationService(repo=types.SimpleNamespace(), notifier=types.SimpleNamespace(),
                           market_data_service=types.SimpleNamespace(),
                           price_service=types.SimpleNamespace(),
                           dedup_service=types.SimpleNamespace())


def _session():
    calls = {"rollback": 0}

    def rollback():
        calls["rollback"] += 1

    return types.SimpleNamespace(rollback=rollback), calls


def _patch_user(monkeypatch):
    monkeypatch.setattr(
        creation_service.UserRepository, "find_by_telegram_id",
        lambda self, tid: types.SimpleNamespace(id=1),
    )


def _trade_data():
    return {"asset": "BTCUSDT", "side": "LONG", "entry": 50000.0,
            "stop_loss": 49000.0, "targets": [{"price": 52000.0, "close_percent": 100.0}]}


def _assert_logs_clean(caplog):
    for rec in caplog.records:
        assert SECRET not in rec.getMessage()
        assert rec.exc_info is None, "traceback must not be attached"


@pytest.mark.asyncio
async def test_generic_error_returns_static_and_logs_typed(monkeypatch, caplog):
    _patch_user(monkeypatch)
    svc = _svc()

    def boom(*a, **k):
        raise RuntimeError(SECRET)

    svc._validate_recommendation_data = boom
    session, calls = _session()
    with caplog.at_level(logging.DEBUG):
        res = await svc.create_trade_from_forwarding_async(
            user_id="1", trade_data=_trade_data(), original_text=None,
            db_session=session, status_to_set="ACTIVE", original_published_at=None,
            channel_info=None)
    assert res == {"success": False, "error": "Internal error saving trade."}
    assert calls["rollback"] == 1, "rollback semantics preserved"
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_validation_error_text_is_user_facing_by_design(monkeypatch, caplog):
    """The ValueError path passes its message to the user (static domain
    text); the log must still be type-only."""
    _patch_user(monkeypatch)
    svc = _svc()

    def invalid(*a, **k):
        raise ValueError("Stop loss must be below entry for LONG.")

    svc._validate_recommendation_data = invalid
    session, calls = _session()
    with caplog.at_level(logging.DEBUG):
        res = await svc.create_trade_from_forwarding_async(
            user_id="1", trade_data=_trade_data(), original_text=None,
            db_session=session, status_to_set="ACTIVE", original_published_at=None,
            channel_info=None)
    assert res == {"success": False, "error": "Stop loss must be below entry for LONG."}
    assert calls["rollback"] == 1
    warn = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warn, "validation failure must be logged"
    assert all("ValueError" in r.getMessage() for r in warn)
    assert "Stop loss must be below entry" not in " ".join(r.getMessage() for r in warn)
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_deep_valueerror_from_dedup_is_static(monkeypatch, caplog):
    """Deep ValueError (dedup) must NOT leak: static text, typed log, rollback."""
    _patch_user(monkeypatch)
    svc = _svc()
    svc._validate_recommendation_data = lambda *a, **k: None
    svc.dedup_service = types.SimpleNamespace(
        check_and_record=types.MethodType(lambda self, *a, **k: (_ for _ in ()).throw(ValueError(SECRET)),
                                          svc.dedup_service))
    session, calls = _session()
    with caplog.at_level(logging.DEBUG):
        res = await svc.create_trade_from_forwarding_async(
            user_id="1", trade_data=_trade_data(), original_text=None,
            db_session=session, status_to_set="ACTIVE", original_published_at=None,
            channel_info=None)
    assert res == {"success": False, "error": "Invalid data creating trade."}
    assert calls["rollback"] == 1
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_deep_valueerror_from_int_conversion_is_static(monkeypatch, caplog):
    """int(channel id) ValueError is internal: static user text."""
    _patch_user(monkeypatch)
    svc = _svc()
    svc._validate_recommendation_data = lambda *a, **k: None
    svc.dedup_service = types.SimpleNamespace(
        check_and_record=types.MethodType(
            lambda self, *a, **k: types.SimpleNamespace(duplicate=False, fingerprint="fp"),
            svc.dedup_service))
    session, calls = _session()
    with caplog.at_level(logging.DEBUG):
        res = await svc.create_trade_from_forwarding_async(
            user_id="1", trade_data=_trade_data(), original_text=None,
            db_session=session, status_to_set="ACTIVE", original_published_at=None,
            channel_info={"id": "not-an-int", "title": "X"})
    assert res == {"success": False, "error": "Invalid data creating trade."}
    assert calls["rollback"] == 1
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_deep_valueerror_from_identity_is_static(monkeypatch, caplog):
    """IdentityService.ensure_channel_catalog ValueError is internal."""
    _patch_user(monkeypatch)
    svc = _svc()
    svc._validate_recommendation_data = lambda *a, **k: None
    svc.dedup_service = types.SimpleNamespace(
        check_and_record=types.MethodType(
            lambda self, *a, **k: types.SimpleNamespace(duplicate=False, fingerprint="fp"),
            svc.dedup_service))

    # This fixture models a new active channel; the real watched-channel DB
    # phase has its own integration tests. Keep this probe reaching identity.
    monkeypatch.setattr(creation_service, "get_channel_following", lambda *_args, **_kwargs: None)
    reached_catalog = []

    def boom_catalog(*a, **k):
        reached_catalog.append(True)
        raise ValueError(SECRET)

    monkeypatch.setattr(creation_service.IdentityService, "ensure_channel_catalog",
                        staticmethod(boom_catalog))
    session, calls = _session()
    with caplog.at_level(logging.DEBUG):
        res = await svc.create_trade_from_forwarding_async(
            user_id="1", trade_data=_trade_data(), original_text=None,
            db_session=session, status_to_set="ACTIVE", original_published_at=None,
            channel_info={"id": 123, "title": "X"})
    assert res == {"success": False, "error": "Invalid data creating trade."}
    assert reached_catalog == [True]
    assert calls["rollback"] == 1
    _assert_logs_clean(caplog)


class _FakeSessionCtx:
    def __init__(self, session):
        self.session = session

    def __enter__(self):
        return self.session

    def __exit__(self, *a):
        return False


def _rec_orm():
    return types.SimpleNamespace(
        id=7, asset="BTCUSDT", is_shadow=False,
        status=types.SimpleNamespace(value="ACTIVE"),
    )


def _bg_svc(monkeypatch):
    svc = _svc()
    svc.repo = types.SimpleNamespace(get=lambda session, rid: _rec_orm(),
                                     get_for_update=lambda session, rid: _rec_orm(),
                                     _to_entity=lambda orm: types.SimpleNamespace())
    svc._notify_user_trade_update = lambda *a, **k: _noop_async()
    svc.ACTIVATION_RETRY_DELAYS = (0, 0, 0)
    monkeypatch.setattr(creation_service, "_publish_symbol_event", lambda *a, **k: _noop_async())
    monkeypatch.setattr(creation_service, "independent_read_session", lambda: _FakeSessionCtx(None))
    return svc


async def _noop_async(*a, **k):
    return None


@pytest.mark.asyncio
async def test_bg_fatal_commit_error_typed(monkeypatch, caplog):
    svc = _bg_svc(monkeypatch)
    svc.alert_service = types.SimpleNamespace()  # Reach the deliberate DB failure.

    def boom_execute(*a, **k):
        raise RuntimeError(SECRET)

    session = types.SimpleNamespace(refresh=boom_execute, commit=lambda: None)
    monkeypatch.setattr(creation_service, "session_scope", lambda: _FakeSessionCtx(session))
    with caplog.at_level(logging.DEBUG):
        await svc.background_publish_and_index(rec_id=7, user_db_id=1)
    crit = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert any("FATAL DB ERROR during commit" in r.getMessage() for r in crit)
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_bg_indexing_failure_typed_nonfatal(monkeypatch, caplog):
    svc = _bg_svc(monkeypatch)

    def boom_trigger(*a, **k):
        raise RuntimeError(SECRET)

    svc.alert_service = types.SimpleNamespace(build_trigger_data_from_orm=boom_trigger)
    session = types.SimpleNamespace(refresh=lambda *a, **k: None, commit=lambda: None)
    monkeypatch.setattr(creation_service, "session_scope", lambda: _FakeSessionCtx(session))
    with caplog.at_level(logging.DEBUG):
        await svc.background_publish_and_index(rec_id=7, user_db_id=1)
    err = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert any("Indexing failed (Non-fatal)" in r.getMessage() for r in err)
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_bg_unhandled_crash_typed(monkeypatch, caplog):
    svc = _bg_svc(monkeypatch)

    def boom_scope():
        raise RuntimeError(SECRET)

    monkeypatch.setattr(creation_service, "session_scope", boom_scope)
    with caplog.at_level(logging.DEBUG):
        await svc.background_publish_and_index(rec_id=7, user_db_id=1)
    err = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert any("UNHANDLED CRASH" in r.getMessage() for r in err)
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_create_trade_from_rec_generic_error_static(monkeypatch, caplog):
    _patch_user(monkeypatch)

    class RecWithBoomStatus:
        id = 7
        asset = "BTCUSDT"

        @property
        def status(self):
            raise RuntimeError(SECRET)

    svc = _svc()
    svc.repo = types.SimpleNamespace(
        get_for_update=lambda session, rid: RecWithBoomStatus(),
        find_user_trade_by_source_id=lambda session, uid, rid: None,
    )
    session, calls = _session()
    with caplog.at_level(logging.DEBUG):
        res = await svc.create_trade_from_recommendation(user_id="1", rec_id=7, db_session=session)
    assert res == {"success": False, "error": "Internal error tracking signal."}
    assert calls["rollback"] == 1
    _assert_logs_clean(caplog)
