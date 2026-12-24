"""Outputs D, second reviewer round: two blockers, acceptance per blocker.

1. An unstated (null) target share from the fixed Arabic paste must survive
   the signed review, Core acceptance, hydration and monitoring; a failed
   confirmation must leave no shadow row / event / outbox orphan. Ambiguous
   punctuation ("0,47") is refused closed; "x5" renders "5x", never "x5x".
2. Upgrade owner-notice retry runs unattended on the job queue, due rows are
   filtered before the limit, and the decision receipt separates the proven
   decision from verified delivery.
"""
import asyncio
import types
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.interfaces.telegram import text_signal_handler as tsh
from tests.test_reconcile_independent_session import registry  # noqa: F401
from tests.venue_symbol_fixture import fixture_venue_catalog

FIXED_ARABIC = (
    "BTCUSDT شراء LONG العقود الآجلة Futures رافعة x5\n"
    "الدخول 47,000\n"
    "وقف الخسارة 46,500\n"
    "الهدف 1: 47800 إغلاق 50%\n"
    "الهدف 2: 48500"
)


def _fixed_preview():
    preview = tsh.new_preview_state(FIXED_ARABIC, {
        "asset": "BTCUSDT", "side": "LONG", "market": "Futures",
        "entry": "47,000", "stop_loss": "46,500", "leverage": "x5",
        "targets": [{"price": "47800", "close_percent": "50"},
                    {"price": "48500", "close_percent": None}]}, 1, None)
    preview["order_type"] = "LIMIT"
    return preview


# ---------- notes: grouping rules, fail-closed ambiguity, x5 presenter ----------

@pytest.mark.parametrize("raw,expected", [
    ("47,000", Decimal("47000")), ("1,234,567.89", Decimal("1234567.89")),
    ("0.47", Decimal("0.47")), ("٤٧٬٠٠٠", Decimal("47000")),
    ("٠٫٤٧", Decimal("0.47")), ("47000", Decimal("47000")),
])
def test_grouped_numbers_parse_only_as_strict_grouping(raw, expected):
    from capitalguard.domain.value_objects import parse_grouped_decimal
    from capitalguard.interfaces.telegram.parsers import parse_number
    assert parse_grouped_decimal(raw) == expected
    assert parse_number(raw) == expected


@pytest.mark.parametrize("raw", ["0,47", "5,5", "12,34,567", "1,2345", "0_47"])
def test_ambiguous_punctuation_is_refused_never_rewritten(raw):
    from decimal import InvalidOperation

    from capitalguard.domain.preview_binding import (
        PreviewBindingError, recommendation_content_hash)
    from capitalguard.domain.value_objects import parse_grouped_decimal
    from capitalguard.interfaces.telegram.parsers import parse_number
    with pytest.raises(InvalidOperation):
        parse_grouped_decimal(raw)
    assert parse_number(raw) is None  # typed input refused, not 47
    assert tsh._canonical_number(raw) == raw  # kept as written for the blocker
    with pytest.raises(PreviewBindingError):
        recommendation_content_hash({
            "asset": "BTCUSDT", "side": "LONG", "market": "Futures",
            "order_type": "LIMIT", "entry": raw, "stop_loss": "46500",
            "targets": [{"price": "47800", "close_percent": 50}],
            "target_channel_ids": set()})


def test_ambiguous_entry_blocks_the_preview_in_arabic():
    preview = _fixed_preview()
    preview["entry"] = "0,47"
    blockers = tsh.preview_blockers(preview)
    assert any("ملتبس الترقيم" in b and "0.47" in b for b in blockers)


@pytest.mark.parametrize("raw", ["x5", "5x", "×5", "5×", 5, "5", "x 5"])
def test_leverage_presenter_one_x_whichever_side(raw):
    assert tsh.leverage_label(raw) == "5x"
    from capitalguard.interfaces.telegram.presentation_adapter import (
        structured_review_card_lines)
    lines = structured_review_card_lines({"source_leverage": raw})
    assert lines and lines[0].endswith("5x") and "x5x" not in lines[0]


def test_fixed_arabic_x5_card_and_unstated_share_template():
    preview = _fixed_preview()
    card = tsh.render_preview_card(preview)
    assert card.count("5x") == 1 and "x5x" not in card and "5xx" not in card
    assert tsh.preview_blockers(preview) == []
    # The values-editor template names the unstated share "@-", never "@0",
    # and submitting it back preserves None instead of inventing a zero.
    assert "48500@-" in tsh._value_terms(preview)["targets"]
    edited = tsh.apply_preview_value_fields(
        preview, {"targets": "47900@50 48500@-"})
    assert edited["targets"][1]["close_percent"] is None


def test_targets_hydration_preserves_unstated_distinct_from_zero():
    from capitalguard.domain.value_objects import Targets
    mixed = Targets([{"price": "47800", "close_percent": 50},
                     {"price": "48500", "close_percent": None}])
    assert [t.close_percent for t in mixed.values] == [50.0, None]
    all_unstated = Targets([{"price": "47800", "close_percent": None},
                            {"price": "48500", "close_percent": None}])
    assert [t.close_percent for t in all_unstated.values] == [None, None]
    written_zero = Targets([{"price": "47800", "close_percent": 50},
                            {"price": "48500", "close_percent": 0}])
    assert written_zero.values[1].close_percent == 0.0


def test_monitoring_token_and_hit_record_keep_unstated():
    from capitalguard.application.services.scalar_target_terms import (
        require_preserved_hit_targets, scalar_target_terms)
    targets = [{"price": "47800", "close_percent": 50},
               {"price": "48500", "close_percent": None}]
    candidate = scalar_target_terms(targets, []).candidate(2)
    assert candidate.level == (Decimal("48500"), None) and candidate.final
    hit = NS(id=1, event_type="TP2_HIT", event_data={
        "mode": "AUTO", "price": 48500.0,
        "scalar_target_commit": {"price": "48500",
                                 "declared_close_percent": None,
                                 "partial_close_percent": "0"}})
    require_preserved_hit_targets([hit], targets)  # unstated slot preserved
    with pytest.raises(ValueError):
        require_preserved_hit_targets(
            [hit], [{"price": "47800", "close_percent": 50},
                    {"price": "48500", "close_percent": 50}])


# ---------- blocker 1: real review handler to Core acceptance, no live publish ----------

def _creation_service(monkeypatch):
    import capitalguard.application.services.creation_service as cs
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.services.creation_service import CreationService
    from capitalguard.application.services.publication_outbox_service import (
        PublicationOutboxService)
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    notifier = MagicMock()
    svc = CreationService(
        RecommendationRepository(), notifier, fixture_venue_catalog(),
        MagicMock(get_cached_price=AsyncMock(return_value=47500.0)),
        outbox_service=PublicationOutboxService(RecommendationRepository(), notifier))
    svc.alert_service = MagicMock()
    svc.alert_service.build_trigger_data_from_orm = MagicMock(
        side_effect=lambda rec: AlertService.__new__(AlertService)
        .build_trigger_data_from_orm(rec))
    svc.alert_service.add_trigger_data = AsyncMock()
    svc._notify_user_trade_update = AsyncMock()
    svc.ACTIVATION_RETRY_DELAYS = (0, 0, 0)
    monkeypatch.setattr(cs, "_publish_symbol_event", AsyncMock())
    return svc, notifier


def _analyst_channel(s, tg):
    from capitalguard.domain.entities import UserType as UserTypeEntity
    from capitalguard.infrastructure.db.models import Channel
    from capitalguard.infrastructure.db.repository import UserRepository
    analyst = UserRepository(s).find_or_create(
        telegram_id=tg, first_name="D", user_type=UserTypeEntity.ANALYST,
        is_active=True)
    channel = Channel(analyst_id=analyst.id,
                      telegram_channel_id=-1000000000000 - tg,
                      title="D", is_active=True)
    s.add(channel)
    s.commit()
    return analyst, channel


async def _press_publish(monkeypatch, svc, s, analyst, channel):
    import capitalguard.interfaces.telegram.conversation_handlers as ch
    from capitalguard.config import settings
    monkeypatch.setattr(settings, "API_KEY", "test-d-blockers2-key")
    sent = []

    async def fake_edit(query, text=None, **k):
        sent.append(text)

    monkeypatch.setattr(ch, "safe_edit_message", fake_edit)
    monkeypatch.setattr(ch, "handle_timeout", AsyncMock(return_value=False))
    monkeypatch.setattr(ch, "get_service", lambda ctx, name, cls: svc)
    draft = tsh.seed_draft_from_preview(_fixed_preview())
    assert draft["leverage_x"] == 5
    assert draft["targets"][1]["close_percent"] is None
    draft["target_channel_ids"] = {channel.telegram_channel_id}
    ch._stage_fixed_preview(draft, analyst.telegram_user_id,
                            {"order_type": "LIMIT", "entry": "47000"})
    token = draft["token"]
    query = types.SimpleNamespace(
        data=ch.CallbackBuilder.create(
            ch.CallbackNamespace.RECOMMENDATION, "publish", token[:12]),
        answer=AsyncMock(),
        from_user=types.SimpleNamespace(id=analyst.telegram_user_id))
    ctx = types.SimpleNamespace(user_data={ch.DRAFT_KEY: draft})
    fn = ch.review_handler
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    result = await fn(types.SimpleNamespace(callback_query=query), ctx,
                      db_session=s, db_user=analyst)
    return result, sent


@pytest.mark.asyncio
async def test_review_handler_accepts_unstated_share_to_monitoring(registry, monkeypatch):
    from capitalguard.infrastructure.db.models import (
        PublicationDelivery, Recommendation)
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    s = registry()
    svc, notifier = _creation_service(monkeypatch)
    analyst, channel = _analyst_channel(s, 880101)
    result, sent = await _press_publish(monkeypatch, svc, s, analyst, channel)
    assert result is not None and any("اعتُمدت" in (t or "") for t in sent)
    row = s.query(Recommendation).one()
    assert row.targets == [{"price": "47800", "close_percent": 50},
                           {"price": "48500", "close_percent": None}]
    assert row.is_shadow is True  # accepted shadow; activation after commit
    s.commit()  # what @uow_transaction does on return
    tasks = list(svc.__dict__.get("_activation_tasks", ()))
    assert len(tasks) == 1
    await asyncio.gather(*tasks)
    s.expire_all()
    row = s.query(Recommendation).one()
    assert row.is_shadow is False  # monitoring handoff completed
    entity = RecommendationRepository._to_entity(row)
    assert [t.close_percent for t in entity.targets.values] == [50.0, None]
    trigger = svc.alert_service.add_trigger_data.await_args.args[0]
    assert trigger["targets"][1]["close_percent"] is None
    assert trigger["scalar_target_terms"].candidate(2).level == (
        Decimal("48500"), None)
    # Queued in the outbox only: no live channel publish in this test.
    assert s.query(PublicationDelivery).filter_by(
        recommendation_id=row.id).count() == 1
    notifier.post_to_channel.assert_not_called()


@pytest.mark.asyncio
async def test_failed_confirmation_leaves_no_orphan_rows(registry, monkeypatch):
    from capitalguard.infrastructure.db.models import (
        PublicationDelivery, Recommendation, RecommendationEvent,
        WebCommandAudit)
    s = registry()
    svc, _notifier = _creation_service(monkeypatch)
    analyst, channel = _analyst_channel(s, 880102)
    original_enqueue = svc.outbox_service.enqueue_create_deliveries

    def enqueue_then_fail(session, rec_id, channel_ids):
        original_enqueue(session, rec_id, channel_ids)
        session.flush()  # shadow row + event + outbox rows all flushed
        raise RuntimeError("forced failure after flush")

    monkeypatch.setattr(svc.outbox_service, "enqueue_create_deliveries",
                        enqueue_then_fail)
    await _press_publish(monkeypatch, svc, s, analyst, channel)
    s.commit()  # the handler converted the error and returned; uow commits
    assert s.query(Recommendation).count() == 0
    assert s.query(RecommendationEvent).count() == 0
    assert s.query(PublicationDelivery).count() == 0
    assert s.query(WebCommandAudit).count() == 0
    assert not svc.__dict__.get("_activation_tasks")


# ---------- blocker 2: upgrade retry, limit, decision-vs-delivery receipt ----------

@pytest.fixture()
def upgrade_db(monkeypatch):
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest, User
    from capitalguard.interfaces.telegram import commands as c
    engine = create_engine("sqlite://")
    User.__table__.create(engine)
    AnalystUpgradeRequest.__table__.create(engine)
    factory = sessionmaker(engine, expire_on_commit=False)

    @contextmanager
    def scope():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr("capitalguard.infrastructure.db.uow.session_scope", scope)
    monkeypatch.setattr(c.settings, "TELEGRAM_ADMIN_CHAT_ID", "999", raising=False)
    return factory


def test_upgrade_due_filter_runs_before_the_limit(upgrade_db):
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    from capitalguard.interfaces.telegram import commands as c
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    with upgrade_db() as s:
        for i in range(25):  # a full page of not-yet-due rows first
            s.add(AnalystUpgradeRequest(
                telegram_user_id=1000 + i, status="pending",
                owner_notice_attempts=1, owner_notice_next_at=future))
        s.add(AnalystUpgradeRequest(
            telegram_user_id=5, status="pending", requester_name="M",
            owner_notice_attempts=1,
            owner_notice_next_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
        s.commit()
    bot = MagicMock()
    bot.send_message = AsyncMock()
    assert asyncio.run(c.deliver_pending_upgrade_notices(bot, limit=20)) == 1
    assert bot.send_message.await_count == 1


def test_upgrade_sweeper_is_scheduled_and_runs_unattended(upgrade_db):
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    from capitalguard.interfaces.telegram import commands as c
    app = MagicMock()
    app.job_queue.get_jobs_by_name = MagicMock(return_value=[])
    c.register_commands(app)
    app.job_queue.run_repeating.assert_called_once()
    call = app.job_queue.run_repeating.call_args
    assert call.kwargs["name"] == "upgrade-notice-sweeper"
    assert call.kwargs["interval"] == c.UPGRADE_NOTICE_SWEEP_INTERVAL_SECONDS
    # The scheduled callback itself delivers a due notice: no owner panel,
    # no resubmission, nobody watching.
    with upgrade_db() as s:
        s.add(AnalystUpgradeRequest(
            telegram_user_id=5, status="pending", requester_name="M",
            owner_notice_attempts=1,
            owner_notice_next_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
        s.commit()
    bot = MagicMock()
    bot.send_message = AsyncMock()
    asyncio.run(call.args[0](NS(bot=bot)))
    assert bot.send_message.await_count == 1
    with upgrade_db() as s:
        assert s.query(AnalystUpgradeRequest).one().owner_notified_at is not None


def _decision_update(data):
    q = MagicMock()
    q.data = data
    q.answer = AsyncMock()
    q.edit_message_text = AsyncMock()
    q.message = NS(text="طلب ترقية")
    return NS(callback_query=q, effective_user=NS(id=999)), q


def _seed_request(factory):
    from capitalguard.infrastructure.db.models import (
        AnalystUpgradeRequest, User, UserType)
    with factory() as s:
        s.add(User(telegram_user_id=5, user_type=UserType.TRADER, is_active=True))
        s.add(AnalystUpgradeRequest(telegram_user_id=5, status="pending",
                                    requester_name="M"))
        s.commit()


@pytest.mark.parametrize("data,send_ok,decision_word", [
    ("upgrade:ok:1", True, "تمت الموافقة والترقية"),
    ("upgrade:ok:1", False, "تمت الموافقة والترقية"),
    ("upgrade:no:1:channel", True, "رُفض الطلب"),
    ("upgrade:no:1:channel", False, "رُفض الطلب"),
])
def test_upgrade_receipt_separates_decision_from_delivery(
        upgrade_db, monkeypatch, data, send_ok, decision_word):
    from capitalguard.infrastructure.db.models import (
        AnalystUpgradeRequest, User, UserType)
    from capitalguard.interfaces.telegram import commands as c
    _seed_request(upgrade_db)

    async def fake_refresh(bot, uid, dispatch=None):
        await dispatch(None, None)

    monkeypatch.setattr(c.role_menu, "refresh_display", fake_refresh)
    upd, q = _decision_update(data)
    ctx = MagicMock()
    ctx.bot.send_message = AsyncMock(
        side_effect=None if send_ok else RuntimeError("down"))
    asyncio.run(c.upgrade_decision_callback(upd, ctx))
    receipt = q.edit_message_text.await_args.args[0]
    assert decision_word in receipt and "حُفظ القرار" in receipt
    if send_ok:
        assert "وأُشعر صاحب الطلب" in receipt
    else:
        assert "وأُشعر صاحب الطلب" not in receipt
        assert "تعذّر إشعار صاحب الطلب" in receipt
        assert "لم يُثبت وصول الإشعار" in receipt
    with upgrade_db() as s:
        row = s.query(AnalystUpgradeRequest).one()
        user = s.query(User).one()
        if data.startswith("upgrade:ok"):
            assert row.status == "approved"
            assert user.user_type == UserType.ANALYST  # decision stands either way
        else:
            assert row.status == "rejected" and row.decision_reason
            assert user.user_type == UserType.TRADER
