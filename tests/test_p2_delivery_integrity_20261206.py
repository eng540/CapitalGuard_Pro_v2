from types import SimpleNamespace
"""P2 delivery integrity: no SENT unless Telegram succeeded (E-H1), stuck PROCESSING recovery and no
duplicate send from a failed SENT write (E-H4), no delivery of a shadow recommendation (E-M1)."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.models import (
    Base, OrderTypeEnum, PublicationDelivery, PublicationDeliveryStatus as St, PublishedMessage,
    Recommendation, RecommendationStatusEnum,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository

MOD = "capitalguard.application.services.publication_outbox_service.session_scope"


@pytest.fixture()
def db_session(db_session):
    # Start empty, not only end empty (the conftest rollback): the
    # session-scoped DB is shared by the whole pytest process and
    # pytest-randomly shuffles order, so rows committed by an earlier test
    # that never cleaned up leak into these tests (CI #8304: a leaked due
    # delivery made process_due_once() return 1 where 0 was asserted, and a
    # leaked users row id=1 made the four f44 tests fail with UNIQUE
    # constraint failed: users.id; reproduced exactly by committing such
    # rows before the tests). Every db_session test here is exposed the
    # same way (fixed analyst_id=1, fixed channel/message/idempotency keys,
    # global due scan, per-recommendation notice dedupe), so all of them
    # start from an empty DB. The deletes live inside the test transaction:
    # the conftest rollback remains the teardown cleaning.
    for table in reversed(Base.metadata.sorted_tables):
        db_session.execute(table.delete())
    db_session.flush()
    db_session.expire_all()
    yield db_session


def _rec(session, shadow=False):
    r = Recommendation(
        analyst_id=1, asset="ETHUSDT", side="SHORT", entry=Decimal("2000"), stop_loss=Decimal("2050"),
        targets=[{"price": "1950", "close_percent": 100.0}], status=RecommendationStatusEnum.PENDING,
        order_type=OrderTypeEnum.LIMIT, market="Futures", is_shadow=shadow,
    )
    session.add(r)
    session.flush()
    return r


def _bind(monkeypatch, session):
    @contextmanager
    def scope():
        yield session
    monkeypatch.setattr(MOD, scope)


def _setup(db_session, monkeypatch, op, notifier, max_attempts=3, shadow=False, payload=None):
    rec = _rec(db_session, shadow)
    repo = RecommendationRepository()
    svc = PublicationOutboxService(repo, notifier, max_attempts=max_attempts)
    if op != "CREATE":
        db_session.add(PublishedMessage(recommendation_id=rec.id, telegram_channel_id=-1001, telegram_message_id=501))
        if op in ('REPLY', 'CLOSE'):
            create, = svc.enqueue_create_deliveries(db_session, rec.id, [-1001])
            create.status, create.telegram_message_id = 'SENT', 501
        d = svc.enqueue_operation(db_session, rec.id, [-1001], op, "e:1", payload=payload)[0]
    else:
        d = svc.enqueue_create_deliveries(db_session, rec.id, [-1001])[0]
    db_session.flush()
    _bind(monkeypatch, db_session)
    return rec, repo, svc, d


def _status(db_session, d):
    db_session.expire_all()
    return db_session.query(PublicationDelivery).filter_by(id=d.id).one()


# ---- E-H1
@pytest.mark.asyncio
@pytest.mark.parametrize("op,attr,payload", [
    ("UPDATE", "edit_recommendation_card_by_ids", None),
    ("REPLY", "post_notification_reply", {"text": "t"}),
    ("CLOSE", "post_notification_reply", {"text": "t"}),
])
async def test_failed_telegram_edit_or_reply_is_never_marked_sent(db_session, monkeypatch, op, attr, payload):
    n = MagicMock(); n.bot_username = "B"
    setattr(n, attr, AsyncMock(return_value=False))
    rec, repo, svc, d = _setup(db_session, monkeypatch, op, n, max_attempts=2, payload=payload)
    r1 = await svc._deliver_one(d.id, repo._to_entity(rec))
    row = _status(db_session, d)
    assert row.sent_at is None and row.last_error
    if op == "UPDATE":  # edits remain retriable; a notification send does not
        assert (r1["bucket"], row.status) == ("retry", St.RETRY.value)
        # Literal backoff: immediate retry is not due; after the schedule
        # the second confirmed failure exhausts max_attempts=2.
        assert (await svc._deliver_one(d.id, repo._to_entity(rec)))["bucket"] == "skipped"
        db_session.query(PublicationDelivery).filter_by(id=d.id).update(
            {"next_attempt_at": datetime.now(timezone.utc) - timedelta(minutes=1)})
        db_session.flush()
        assert (await svc._deliver_one(d.id, repo._to_entity(rec)))["bucket"] == "failed"
    else:
        assert (r1["bucket"], row.status) == ("failed", St.FAILED.value)
        assert row.last_error == "LIVE_LIFECYCLE_REPLY_UNCONFIRMED"
        assert (await svc._deliver_one(d.id, repo._to_entity(rec), allow_failed_retry=True))["bucket"] == "failed"
        getattr(n, attr).assert_awaited_once()
    assert _status(db_session, d).status == St.FAILED.value


@pytest.mark.asyncio
async def test_edit_without_a_true_result_is_not_success(db_session, monkeypatch):
    n = MagicMock(); n.bot_username = "B"; n.edit_recommendation_card_by_ids = AsyncMock(return_value=None)
    rec, repo, svc, d = _setup(db_session, monkeypatch, "UPDATE", n)
    assert (await svc._deliver_one(d.id, repo._to_entity(rec)))["bucket"] == "retry"


@pytest.mark.asyncio
async def test_notifier_without_a_true_result_is_not_success(db_session, monkeypatch):
    n = MagicMock(); n.bot_username = "B"; n.post_notification_reply = AsyncMock(return_value=None)
    rec, repo, svc, d = _setup(db_session, monkeypatch, "REPLY", n, payload={"text": "t"})
    assert (await svc._deliver_one(d.id, repo._to_entity(rec)))["bucket"] == "failed"
    assert _status(db_session, d).last_error == "LIVE_LIFECYCLE_REPLY_UNCONFIRMED"


@pytest.mark.asyncio
async def test_real_notifier_reply_reports_success_and_failure():
    from capitalguard.infrastructure.notify.telegram import TelegramNotifier
    notifier = TelegramNotifier.__new__(TelegramNotifier)
    ok = MagicMock(); ok.send_message = AsyncMock(return_value=SimpleNamespace(message_id=601, chat=SimpleNamespace(id=-1)))
    notifier.bot = ok
    assert await notifier.post_notification_reply(-1, 5, "x") == 601
    bad = MagicMock(); bad.send_message = AsyncMock(side_effect=RuntimeError("blocked"))
    notifier.bot = bad
    assert await notifier.post_notification_reply(-1, 5, "x") is False


# ---- E-H4
@pytest.mark.asyncio
async def test_failed_sent_write_after_telegram_success_does_not_resend(db_session, monkeypatch):
    n = MagicMock(); n.bot_username = "B"
    state = {"armed": False, "failed": 0}
    async def post(*a, **k):
        state["armed"] = True
        return (-1001, 777)
    n.post_to_channel = post
    rec, repo, svc, d = _setup(db_session, monkeypatch, "CREATE", n)

    @contextmanager
    def flaky():
        if state["armed"] and not state["failed"]:
            state["failed"] = 1
            raise RuntimeError("db blip")
        yield db_session
    monkeypatch.setattr(MOD, flaky)
    sent = []
    orig = post
    async def counting(*a, **k):
        sent.append(1)
        return await orig(*a, **k)
    n.post_to_channel = counting
    r = await svc._deliver_one(d.id, repo._to_entity(rec))
    assert len(sent) == 1, "Telegram message must be sent once"
    assert r["bucket"] == "success" and _status(db_session, d).status == St.SENT.value
    assert _status(db_session, d).telegram_message_id == 777


@pytest.mark.asyncio
async def test_stale_processing_row_is_recovered_and_fresh_one_is_left(db_session, monkeypatch):
    n = MagicMock(); n.bot_username = "B"; n.post_to_channel = AsyncMock(return_value=(-1001, 900))
    rec, repo, svc, d = _setup(db_session, monkeypatch, "CREATE", n)
    now = datetime.now(timezone.utc)
    db_session.query(PublicationDelivery).filter_by(id=d.id).update(
        {"status": St.PROCESSING.value, "attempts": 1, "updated_at": now - timedelta(hours=1)})
    db_session.flush()
    monkeypatch.setattr(svc.repo, "get", lambda s, i: db_session.query(Recommendation).get(i))
    # Outputs-C recovery: an attempted CREATE with no acceptance marker
    # may already stand in the channel; it is sealed unconfirmed and
    # never re-sent (no second card).
    assert await svc.process_due_once() == 0
    stale = _status(db_session, d)
    assert stale.status == St.FAILED.value and stale.last_error == "CREATE_SEND_UNCONFIRMED"
    n.post_to_channel.assert_not_called()
    # a fresh PROCESSING row (worker still busy) must not be touched or re-sent
    rec2 = _rec(db_session)
    d2 = svc.enqueue_create_deliveries(db_session, rec2.id, [-1002])[0]
    db_session.flush()
    db_session.query(PublicationDelivery).filter_by(id=d2.id).update(
        {"status": St.PROCESSING.value, "attempts": 1, "updated_at": now})
    db_session.flush()
    n.post_to_channel.reset_mock()
    await svc.process_due_once()
    assert _status(db_session, d2).status == St.PROCESSING.value
    n.post_to_channel.assert_not_called()


@pytest.mark.asyncio
async def test_stale_processing_row_out_of_attempts_goes_to_failed_visibly(db_session, monkeypatch):
    n = MagicMock(); n.bot_username = "B"; n.post_to_channel = AsyncMock(return_value=(-1001, 900))
    rec, repo, svc, d = _setup(db_session, monkeypatch, "CREATE", n, max_attempts=2)
    db_session.query(PublicationDelivery).filter_by(id=d.id).update(
        {"status": St.PROCESSING.value, "attempts": 2, "updated_at": datetime.now(timezone.utc) - timedelta(hours=1)})
    db_session.flush()
    await svc.process_due_once()
    row = _status(db_session, d)
    assert row.status == St.FAILED.value and row.last_error == "CREATE_SEND_UNCONFIRMED"
    n.post_to_channel.assert_not_called()


# ---- E-M1
@pytest.mark.asyncio
@pytest.mark.parametrize("op,payload", [("CREATE", None), ("UPDATE", None), ("REPLY", {"text": "t"})])
async def test_shadow_recommendation_is_not_delivered_and_attempt_not_consumed(db_session, monkeypatch, op, payload):
    n = MagicMock(); n.bot_username = "B"
    n.post_to_channel = AsyncMock(return_value=(-1001, 1)); n.edit_recommendation_card_by_ids = AsyncMock(return_value=True)
    n.post_notification_reply = AsyncMock(return_value=601)
    rec, repo, svc, d = _setup(db_session, monkeypatch, op, n, shadow=True, payload=payload)
    r = await svc._deliver_one(d.id, repo._to_entity(rec))
    assert r["bucket"] == "skipped"
    for f in (n.post_to_channel, n.edit_recommendation_card_by_ids, n.post_notification_reply):
        f.assert_not_called()
    row = _status(db_session, d)
    assert row.status == St.PENDING.value and (row.attempts or 0) == 0
    rec.is_shadow = False
    db_session.flush()
    # The shadow deferral scheduled the next attempt; literal schedule
    # holds until it elapses.
    assert (await svc._deliver_one(d.id, repo._to_entity(rec)))["bucket"] == "skipped"
    db_session.query(PublicationDelivery).filter_by(id=d.id).update(
        {"next_attempt_at": datetime.now(timezone.utc) - timedelta(minutes=1)})
    db_session.flush()
    r = await svc._deliver_one(d.id, repo._to_entity(rec))
    assert r["bucket"] == "success"


@pytest.mark.asyncio
async def test_shadow_that_never_activates_fails_visibly_after_grace(db_session, monkeypatch):
    n = MagicMock(); n.bot_username = "B"; n.post_to_channel = AsyncMock(return_value=(-1001, 1))
    rec, repo, svc, d = _setup(db_session, monkeypatch, "CREATE", n, shadow=True)
    db_session.query(PublicationDelivery).filter_by(id=d.id).update(
        {"created_at": datetime.now(timezone.utc) - timedelta(hours=3)})
    db_session.flush()
    await svc._deliver_one(d.id, repo._to_entity(rec))
    row = _status(db_session, d)
    assert row.status == St.FAILED.value and row.last_error == "SHADOW_NOT_ACTIVATED"
    n.post_to_channel.assert_not_called()


@pytest.mark.asyncio
async def test_persistent_sent_write_failure_keeps_processing_not_retry(db_session, monkeypatch):
    n = MagicMock(); n.bot_username = "B"
    state = {"armed": False}
    async def post(*a, **k):
        state["armed"] = True
        return (-1001, 5)
    n.post_to_channel = post
    rec, repo, svc, d = _setup(db_session, monkeypatch, "CREATE", n)

    @contextmanager
    def always_fail():
        if state["armed"]:
            raise RuntimeError("db down")
        yield db_session
    monkeypatch.setattr(MOD, always_fail)
    r = await svc._deliver_one(d.id, repo._to_entity(rec))
    monkeypatch.setattr(MOD, lambda: __import__("contextlib").nullcontext(db_session))
    assert r["bucket"] == "failed" and r["item"]["error"] == "SENT_RECORD_FAILED"
    assert _status(db_session, d).status == St.PROCESSING.value


# ---- activation failure: retry plus a user notice (no silent shadow)
def _act_svc(monkeypatch, trigger_results, flip_results=None):
    import types
    import capitalguard.application.services.creation_service as cs
    from tests.test_creation_error_typing import _bg_svc, _FakeSessionCtx
    svc = _bg_svc(monkeypatch)
    calls = {"flip": 0, "index": 0, "notes": []}
    flips = list(flip_results or [])

    def commit():
        calls["flip"] += 1
        if flips and not flips.pop(0):
            raise RuntimeError("db blip")
    session = types.SimpleNamespace(refresh=lambda rec: None, commit=commit)
    monkeypatch.setattr(cs, "session_scope", lambda: _FakeSessionCtx(session))
    results = list(trigger_results)
    svc.alert_service = types.SimpleNamespace(
        build_trigger_data_from_orm=lambda orm: results.pop(0) if results else {"asset": "X", "market": "Futures", "id": 7})

    async def add(data, *, required=False, session=None):
        assert required
        calls["index"] += 1
    svc.alert_service.add_trigger_data = add

    async def notify(user_id, text, **k):
        calls["notes"].append(text)
    svc._notify_user_trade_update = notify
    return svc, calls


@pytest.mark.asyncio
async def test_activation_retries_a_failed_flip_and_succeeds(monkeypatch):
    svc, calls = _act_svc(monkeypatch, [], flip_results=[False, True])
    assert await svc.background_publish_and_index(rec_id=7, user_db_id=1) is True
    assert calls["flip"] == 2 and calls["index"] == 1
    assert len(calls["notes"]) == 1 and "تعذّر" not in calls["notes"][0]


@pytest.mark.asyncio
async def test_activation_retries_when_trigger_data_is_missing(monkeypatch):
    svc, calls = _act_svc(monkeypatch, [None])
    assert await svc.background_publish_and_index(rec_id=7, user_db_id=1) is True
    assert calls["index"] == 1 and len(calls["notes"]) == 1


@pytest.mark.asyncio
async def test_activation_that_always_fails_tells_the_user_once(monkeypatch):
    svc, calls = _act_svc(monkeypatch, [None, None, None, None])
    assert await svc.background_publish_and_index(rec_id=7, user_db_id=1) is False
    assert calls["flip"] == 4 and calls["index"] == 0
    # D private face names the asset, never a raw internal reference.
    assert len(calls["notes"]) == 1 and "BTCUSDT" in calls["notes"][0] and "#7" not in calls["notes"][0] and "تعذّر" in calls["notes"][0]


def _grace_expired(db_session, rec_id):
    db_session.query(PublicationDelivery).filter_by(recommendation_id=rec_id).update(
        {"created_at": datetime.now(timezone.utc) - timedelta(hours=3)})
    db_session.flush()


@pytest.mark.asyncio
async def test_f44_shadow_failure_tells_the_analyst_once_per_recommendation(db_session, monkeypatch):
    from capitalguard.infrastructure.db.models import User
    n = MagicMock(); n.bot_username = "B"; n.post_to_channel = AsyncMock(return_value=(-1001, 1))
    n.send_private_text = AsyncMock(return_value=True)
    rec, repo, svc, d = _setup(db_session, monkeypatch, "CREATE", n, shadow=True)
    u = User(id=rec.analyst_id, telegram_user_id=424242); db_session.add(u); db_session.flush()
    d2 = svc.enqueue_create_deliveries(db_session, rec.id, [-1002])[0]
    _grace_expired(db_session, rec.id)
    await svc._deliver_one(d.id, repo._to_entity(rec))
    await svc._deliver_one(d2.id, repo._to_entity(rec))
    assert _status(db_session, d).last_error == "SHADOW_NOT_ACTIVATED" and _status(db_session, d2).last_error == "SHADOW_NOT_ACTIVATED"
    assert n.send_private_text.await_count == 1  # two channels, one notice
    chat_id, text = n.send_private_text.await_args.args[:2]
    # D publish-failure receipt: asset named, no raw reference.
    assert chat_id == 424242 and f"#{rec.id}" not in text and "لم تُنشر توصية" in text and "ETHUSDT" in text
    n.post_to_channel.assert_not_called()


@pytest.mark.asyncio
async def test_f44_no_notice_while_inside_the_grace_window(db_session, monkeypatch):
    from capitalguard.infrastructure.db.models import User
    n = MagicMock(); n.bot_username = "B"; n.send_private_text = AsyncMock(return_value=True)
    rec, repo, svc, d = _setup(db_session, monkeypatch, "CREATE", n, shadow=True)
    db_session.add(User(id=rec.analyst_id, telegram_user_id=424242)); db_session.flush()
    await svc._deliver_one(d.id, repo._to_entity(rec))
    assert _status(db_session, d).status == St.PENDING.value
    n.send_private_text.assert_not_called()


@pytest.mark.asyncio
async def test_f44_notice_failure_never_changes_the_failed_record(db_session, monkeypatch):
    from capitalguard.infrastructure.db.models import User
    n = MagicMock(); n.bot_username = "B"; n.send_private_text = AsyncMock(side_effect=RuntimeError("tg down"))
    rec, repo, svc, d = _setup(db_session, monkeypatch, "CREATE", n, shadow=True)
    db_session.add(User(id=rec.analyst_id, telegram_user_id=424242)); db_session.flush()
    _grace_expired(db_session, rec.id)
    await svc._deliver_one(d.id, repo._to_entity(rec))
    row = _status(db_session, d)
    assert row.status == St.FAILED.value and row.last_error == "SHADOW_NOT_ACTIVATED"


@pytest.mark.asyncio
async def test_f44_dedupe_is_per_recommendation_an_earlier_failure_of_another_rec_does_not_silence_this_one(db_session, monkeypatch):
    from capitalguard.infrastructure.db.models import User
    n = MagicMock(); n.bot_username = "B"; n.send_private_text = AsyncMock(return_value=True)
    recA, repo, svc, dA = _setup(db_session, monkeypatch, "CREATE", n, shadow=True)
    db_session.add(User(id=recA.analyst_id, telegram_user_id=424242)); db_session.flush()
    _grace_expired(db_session, recA.id)
    await svc._deliver_one(dA.id, repo._to_entity(recA))
    assert n.send_private_text.await_count == 1 and _status(db_session, dA).last_error == "SHADOW_NOT_ACTIVATED"
    # rec B (same analyst) fails later: A's earlier SHADOW_NOT_ACTIVATED row must not suppress B's single notice
    recB = _rec(db_session, shadow=True)
    dB = svc.enqueue_create_deliveries(db_session, recB.id, [-1001])[0]
    db_session.flush()
    _grace_expired(db_session, recB.id)
    await svc._deliver_one(dB.id, repo._to_entity(recB))
    assert _status(db_session, dB).last_error == "SHADOW_NOT_ACTIVATED"
    assert n.send_private_text.await_count == 2
    assert f"#{recB.id}" not in n.send_private_text.await_args.args[1] and "لم تُنشر توصية" in n.send_private_text.await_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize('recover', [True, False])
async def test_scalar_activation_cannot_report_an_index_insert_failure_as_success(monkeypatch, caplog, recover):
    from threading import Lock
    from unittest.mock import Mock
    from capitalguard.application.services import creation_service
    from capitalguard.application.services.alert_service import AlertService

    svc, calls = _act_svc(monkeypatch, [])
    symbol_event = AsyncMock()
    monkeypatch.setattr(creation_service, '_publish_symbol_event', symbol_event)
    alert = svc.alert_service
    alert._triggers_lock = None
    alert._sync_lock = Lock()
    alert._add_trigger_unsafe = Mock(side_effect=[RuntimeError('synthetic index error'), None]
                                    if recover else RuntimeError('synthetic index error'))

    # Use the real AlertService exception contract with only insertion faulted.
    alert.add_trigger_data = AlertService.add_trigger_data.__get__(alert)
    with caplog.at_level('INFO'):
        assert await svc.background_publish_and_index(rec_id=7, user_db_id=1) is recover

    assert alert._add_trigger_unsafe.call_count == (2 if recover else 4)
    assert calls['flip'] == (2 if recover else 4)
    assert len(calls['notes']) == 1
    assert ('تعذّر' in calls['notes'][0]) is not recover
    assert symbol_event.await_count == int(recover)
    assert sum('Added to Monitoring Index.' in r.message for r in caplog.records) == int(recover)


@pytest.mark.asyncio
@pytest.mark.parametrize('recover', [True, False])
async def test_scalar_index_publication_requires_real_engine_initialization(monkeypatch, caplog, recover):
    from capitalguard.application.services import creation_service
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy import engine as engine_module

    svc, calls = _act_svc(monkeypatch, [])
    engine = engine_module.StrategyEngine(lifecycle_service=None)
    alert = AlertService(None, None, None, engine)
    trigger = {'id': 7, 'item_type': 'recommendation', 'asset': 'X',
               'market': 'Futures', 'entry': Decimal('100')}
    alert.build_trigger_data_from_orm = lambda _: trigger
    svc.alert_service = alert
    symbol_event = AsyncMock()
    monkeypatch.setattr(creation_service, '_publish_symbol_event', symbol_event)
    make_state = engine_module._EngineStateItem
    attempts = []

    def state(*args, **kwargs):
        # Observe the actual indexes during real initialization, before it has
        # returned. Neither the trigger nor its load stamp may appear yet.
        attempts.append((list(alert.active_triggers.get('X:Futures', [])),
                         ('recommendation', 7) in alert._trigger_loaded))
        if len(attempts) == 1 or not recover:
            raise RuntimeError('synthetic state construction failure')
        return make_state(*args, **kwargs)

    monkeypatch.setattr(engine_module, '_EngineStateItem', state)
    with caplog.at_level('INFO'):
        assert await svc.background_publish_and_index(7, 1) is recover

    assert attempts == [([], False)] * (2 if recover else 4)
    assert len(calls['notes']) == 1
    assert ('تعذّر' in calls['notes'][0]) is not recover
    assert symbol_event.await_count == int(recover)
    assert ('Added to Monitoring Index.' in caplog.text) is recover
    assert set(alert._trigger_loaded) == ({('recommendation', 7)} if recover else set())
    assert alert.active_triggers == ({'X:Futures': [trigger]} if recover else {})
    if recover:
        assert engine._state[7].highest == engine._state[7].lowest == Decimal('100')
        # An already initialized duplicate keeps the existing strategy state.
        seeded = engine._state[7]
        await alert.add_trigger_data(dict(trigger), required=True)
        assert alert.active_triggers == {'X:Futures': [trigger]}
        assert engine._state[7] is seeded
        assert len(attempts) == 2
    else:
        assert 7 not in engine._state


@pytest.mark.asyncio
async def test_missing_alert_service_cannot_complete_scalar_handoff(monkeypatch, caplog):
    from capitalguard.application.services import creation_service

    svc, calls = _act_svc(monkeypatch, [])
    svc.alert_service = None
    symbol_event = AsyncMock()
    monkeypatch.setattr(creation_service, '_publish_symbol_event', symbol_event)
    with caplog.at_level('INFO'):
        assert await svc.background_publish_and_index(7, 1) is False

    assert sum('AlertService missing.' in r.message for r in caplog.records) == 4
    assert calls['flip'] == 0  # No new latch release or eligibility write.
    assert len(calls['notes']) == 1 and 'تعذّر' in calls['notes'][0]
    assert 'Added to Monitoring Index.' not in caplog.text
    symbol_event.assert_not_awaited()
