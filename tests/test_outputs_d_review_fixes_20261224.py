"""Outputs D reviewer blockers: one acceptance test per blocker.

Main case is the fixed Arabic paste matching the live failure: BTCUSDT LONG
Futures, leverage 5x as written, entry 47000, stop 46500, TP1 47800 closing
50%, TP2 48500 with its share unstated (null from the AI reader).
"""
import asyncio
from contextlib import contextmanager
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from capitalguard.interfaces.telegram import private_face as pf
from capitalguard.interfaces.telegram import text_signal_handler as tsh

FIXED_ARABIC = (
    "BTCUSDT شراء LONG العقود الآجلة Futures رافعة 5x\n"
    "الدخول 47000\n"
    "وقف الخسارة 46500\n"
    "الهدف 1: 47800 إغلاق 50%\n"
    "الهدف 2: 48500"
)


def _provider_decision(**over):
    """The AI provider's shapes: leverage as written ("5x"), formatted price
    strings, and a null share for the target whose share was not stated."""
    data = {
        "asset": "BTCUSDT", "side": "LONG", "market": "Futures",
        "entry": "47,000", "stop_loss": "46,500", "leverage": "5x",
        "targets": [{"price": "47800", "close_percent": "50"},
                    {"price": "48500", "close_percent": None}],
    }
    data.update(over)
    return NS(stage=True, data=data, failure_class=None)


@pytest.mark.asyncio
async def test_fixed_arabic_paste_one_5x_prices_kept_signed_preview_no_publish():
    with patch.object(tsh, "read_signal_text",
                      new=AsyncMock(return_value=_provider_decision())):
        preview = await tsh.build_preview_from_text(FIXED_ARABIC, 7, 42, None)
    assert preview is not None
    card = tsh.render_preview_card(preview)
    assert card.count("5x") == 1 and "5xx" not in card
    for price in ("47000", "46500", "47800", "48500"):
        assert price in card.replace(",", "")
    assert tsh.preview_blockers(preview) == []
    draft = tsh.seed_draft_from_preview(preview)
    assert draft["entry"] == Decimal("47000")
    assert draft["stop_loss"] == Decimal("46500")
    assert draft["leverage_x"] == 5
    assert draft["targets"][0]["price"] == Decimal("47800")
    assert draft["targets"][0]["close_percent"] == Decimal("50")
    assert draft["targets"][1]["price"] == Decimal("48500")
    assert draft["targets"][1]["close_percent"] is None  # unstated, not invented
    # Signed preview succeeds (this raised on the null share) and nothing is
    # published: signing is the whole act under test.
    from capitalguard.domain.preview_binding import (
        bind_analyst_preview, recommendation_content_hash, verify_preview_token)
    terms = {**draft, "target_channel_ids": {-1001}}
    envelope = bind_analyst_preview(
        "test-secret", 123, terms,
        {"order_type": "LIMIT", "entry": "47000"})
    claims = verify_preview_token(
        "test-secret", envelope["preview_token"], 123,
        recommendation_content_hash(terms))
    assert claims["a"] == 123


@pytest.mark.parametrize("entry,stop,lev", [
    (Decimal("47000"), Decimal("46500"), "5x"),
    ("47000", "46500", 5),
    ("47,000", "46,500", "5X"),
    ("٤٧٠٠٠", "٤٦٥٠٠", "5×"),
    (47000.0, 46500.0, "5"),
])
def test_provider_value_forms_never_become_decimal_rejection(entry, stop, lev):
    from capitalguard.application.services.creation_service import (
        CreationService, _to_decimal)
    from capitalguard.domain.preview_binding import recommendation_content_hash
    preview = tsh.new_preview_state(FIXED_ARABIC, {
        "asset": "BTCUSDT", "side": "LONG", "market": "Futures",
        "entry": entry, "stop_loss": stop, "leverage": lev,
        "targets": [{"price": "47800", "close_percent": "50"},
                    {"price": "48500", "close_percent": None}]}, 1, None)
    preview["order_type"] = "LIMIT"
    card = tsh.render_preview_card(preview)
    assert "5xx" not in card and card.count("5x") == 1
    draft = tsh.seed_draft_from_preview(preview)
    CreationService.__new__(CreationService)._validate_recommendation_data(
        draft["side"], _to_decimal(draft["entry"]), _to_decimal(draft["stop_loss"]),
        draft["targets"])  # no "Entry and SL must be positive finite Decimals"
    recommendation_content_hash({**draft, "target_channel_ids": set()})


def test_unstated_share_signs_distinct_from_written_zero():
    from capitalguard.domain.preview_binding import recommendation_content_hash
    base = {"asset": "BTCUSDT", "side": "LONG", "market": "Futures",
            "order_type": "LIMIT", "entry": "47000", "stop_loss": "46500",
            "target_channel_ids": set()}
    unstated = {**base, "targets": [{"price": "47800", "close_percent": None}]}
    written_zero = {**base, "targets": [{"price": "47800", "close_percent": 0}]}
    assert recommendation_content_hash(unstated) != recommendation_content_hash(written_zero)


# ---------- analyst upgrade: durable owner notice + one pending ----------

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


def _upgrade_update(user_id=5, data="upgrade:request"):
    q = MagicMock()
    q.data = data
    q.answer = AsyncMock()
    q.edit_message_text = AsyncMock()
    q.message = NS(text="طلب")
    user = NS(id=user_id, first_name="M", username="m")
    return NS(callback_query=q, effective_user=user), q


def test_upgrade_failed_owner_notice_redelivers_on_resubmit_one_row(upgrade_db):
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    from capitalguard.interfaces.telegram import commands as c
    upd, q = _upgrade_update()
    ctx = MagicMock()
    ctx.bot.send_message = AsyncMock(side_effect=RuntimeError("down"))
    asyncio.run(c.upgrade_request_callback(upd, ctx))
    with upgrade_db() as s:
        rows = s.query(AnalystUpgradeRequest).all()
        assert len(rows) == 1
        assert rows[0].owner_notified_at is None
        assert rows[0].owner_notice_attempts == 1
        assert rows[0].owner_notice_next_at is not None
    assert "سيُعاد" in q.edit_message_text.await_args.args[0]
    # Resubmission retries the notice instead of being rejected; still one row.
    upd2, q2 = _upgrade_update()
    ctx2 = MagicMock()
    ctx2.bot.send_message = AsyncMock()
    asyncio.run(c.upgrade_request_callback(upd2, ctx2))
    assert ctx2.bot.send_message.await_count == 1
    assert ctx2.bot.send_message.await_args.kwargs["chat_id"] == 999
    kb = ctx2.bot.send_message.await_args.kwargs["reply_markup"]
    assert {b.callback_data for row in kb.inline_keyboard for b in row} == {
        "upgrade:ok:1", "upgrade:no:1"}
    with upgrade_db() as s:
        rows = s.query(AnalystUpgradeRequest).all()
        assert len(rows) == 1 and rows[0].owner_notified_at is not None
    # A further resubmission is the honest wait, with no duplicate notice.
    upd3, q3 = _upgrade_update()
    ctx3 = MagicMock()
    ctx3.bot.send_message = AsyncMock()
    asyncio.run(c.upgrade_request_callback(upd3, ctx3))
    assert ctx3.bot.send_message.await_count == 0
    assert "قائماً" in q3.edit_message_text.await_args.args[0]


def test_upgrade_sweep_and_owner_pending_list(upgrade_db):
    from datetime import datetime, timedelta, timezone
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    from capitalguard.interfaces.telegram import commands as c
    with upgrade_db() as s:
        s.add(AnalystUpgradeRequest(
            telegram_user_id=5, status="pending", requester_name="M",
            requester_username="m", owner_notice_attempts=1,
            owner_notice_next_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
        s.commit()
    bot = MagicMock()
    bot.send_message = AsyncMock()
    assert asyncio.run(c.deliver_pending_upgrade_notices(bot)) == 1
    assert bot.send_message.await_count == 1
    # Delivered once: the sweep never resends.
    assert asyncio.run(c.deliver_pending_upgrade_notices(bot)) == 0
    assert bot.send_message.await_count == 1
    # Owner list shows the pending row with its decision buttons.
    msg = MagicMock()
    msg.reply_text = AsyncMock()
    msg.reply_html = AsyncMock()
    upd = NS(message=msg, effective_user=NS(id=999))
    ctx = MagicMock()
    ctx.bot.send_message = AsyncMock()
    asyncio.run(c.upgrade_requests_cmd(upd, ctx))
    assert msg.reply_html.await_count == 1
    kb = msg.reply_html.await_args.kwargs["reply_markup"]
    assert {b.callback_data for row in kb.inline_keyboard for b in row} == {
        "upgrade:ok:1", "upgrade:no:1"}
    # A non-owner sees no list.
    msg2 = MagicMock()
    msg2.reply_text = AsyncMock()
    msg2.reply_html = AsyncMock()
    asyncio.run(c.upgrade_requests_cmd(
        NS(message=msg2, effective_user=NS(id=5)), ctx))
    assert msg2.reply_html.await_count == 1
    assert "upgrade:ok" not in str(msg2.reply_html.await_args)


def test_upgrade_one_pending_is_a_database_constraint(upgrade_db):
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    with upgrade_db() as s:
        s.add(AnalystUpgradeRequest(telegram_user_id=5, status="pending"))
        s.commit()
    with pytest.raises(IntegrityError):
        with upgrade_db() as s:
            s.add(AnalystUpgradeRequest(telegram_user_id=5, status="pending"))
            s.commit()
    # A decided row does not block a later request.
    with upgrade_db() as s:
        row = s.query(AnalystUpgradeRequest).one()
        row.status = "rejected"
        s.commit()
        s.add(AnalystUpgradeRequest(telegram_user_id=5, status="pending"))
        s.commit()
        assert s.query(AnalystUpgradeRequest).count() == 2


# ---------- 2k preview failure + qualified literal ----------

def test_preview_face_failure_raises_never_header_with_literal_claim(monkeypatch):
    from capitalguard.interfaces.telegram import ui_texts
    draft = {"asset": "BTCUSDT", "side": "LONG", "market": "Futures",
             "order_type": "LIMIT", "entry": "47000", "stop_loss": "46500",
             "targets": [{"price": "47800", "close_percent": "50"}]}
    monkeypatch.setattr(ui_texts, "build_channel_face_text",
                        lambda rec: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(ui_texts.CardBuildError):
        ui_texts.build_review_text_with_price(draft)


def test_preview_literal_claim_is_qualified_by_delivery_additions():
    from capitalguard.interfaces.telegram.ui_texts import build_review_text_with_price
    draft = {"asset": "BTCUSDT", "side": "LONG", "market": "Futures",
             "order_type": "LIMIT", "entry": "47000", "stop_loss": "46500",
             "leverage_x": 5,
             "targets": [{"price": "47800", "close_percent": "50"},
                         {"price": "48500", "close_percent": None}]}
    text = build_review_text_with_price(draft)
    assert "حرفياً" in text and "يُضاف عند التسليم" in text
    assert "رقم التوصية" in text and "رابط قناتها" in text
    assert "5x" in text and "5xx" not in text


# ---------- shares question: every unstated/manual form ----------

def _shares_preview(shares, choice=None):
    preview = {"asset": "BTCUSDT", "side": "LONG", "market": "Futures",
               "order_type": "LIMIT", "entry": "47000", "stop_loss": "46500",
               "raw_text": "BTCUSDT LONG 47000 46500 47800 48500",
               "targets": [{"price": p, "close_percent": s}
                           for p, s in zip(("47800", "48500"), shares)]}
    if choice:
        preview["shares_choice"] = choice
    return preview


@pytest.mark.parametrize("shares", [
    [None, None], ["", ""], [0, 0], [0.0, 0.0], ["0", "0"], ["0%", "0%"],
    ["٠", "٠"], [Decimal(0), Decimal(0)], [" 0.00 ", None], [None, "0"],
])
def test_every_unstated_share_form_asks_the_question(shares):
    preview = _shares_preview(shares)
    assert tsh.shares_unstated(preview)
    assert any("حصص" in b for b in tsh.preview_blockers(preview))
    callbacks = {b.callback_data for row in tsh.preview_keyboard(
        {**preview, "pid": "p1"}).inline_keyboard for b in row if b.callback_data}
    assert any(c.startswith("txtrec:sh:") for c in callbacks)


@pytest.mark.parametrize("shares", [
    [None, None], ["50", None], [50, 0], ["50", "0"], [60, 60], [0, 100],
])
def test_manual_choice_blocks_until_shares_actually_entered(shares):
    preview = _shares_preview(shares, choice="manual")
    assert not tsh.manual_shares_complete(preview)
    assert any("يدوياً" in b for b in tsh.preview_blockers(preview))
    with pytest.raises(ValueError):
        tsh.seed_draft_from_preview(preview)
    callbacks = {b.callback_data for row in tsh.preview_keyboard(
        {**preview, "pid": "p1"}).inline_keyboard for b in row if b.callback_data}
    assert any(c.startswith("txtrec:sh:") for c in callbacks)


@pytest.mark.parametrize("shares", [[50, 50], ["50", "50"], [50, 25], ["٥٠", "٥٠٪"]])
def test_manual_entered_shares_clear_the_blocker(shares):
    preview = _shares_preview(shares, choice="manual")
    assert tsh.manual_shares_complete(preview)
    assert not any("حصص" in b for b in tsh.preview_blockers(preview))


# ---------- activation receipt honesty ----------

def test_activation_receipt_names_db_and_monitoring_not_a_pin():
    from capitalguard.application.services.creation_service import build_pin_success_message
    text = build_pin_success_message("BTCUSDT", "ACTIVE", "▶️",
                                     channel_title="قناتي", qualified_ref="CG-1")
    assert "حُفظت" in text and "مراقبتها" in text
    assert "ثُبّتت" not in text and "تثبيت" not in text
    assert pf.pin_receipt is pf.activation_receipt


# ---------- management edit buttons are version-bound ----------

def _stage_edit(ctx, life, text="new notes"):
    from capitalguard.interfaces.telegram import management_handlers as mh
    msg = MagicMock()
    msg.text = text
    msg.reply_text = AsyncMock()
    with patch.object(mh, "get_service", return_value=life):
        asyncio.run(mh.PortfolioController.handle_text_input(
            NS(message=msg), ctx, MagicMock(), NS(telegram_user_id=9100888)))
    kb = msg.reply_text.await_args.kwargs["reply_markup"]
    return {b.text: b.callback_data for row in kb.inline_keyboard for b in row}


def _press_edit(ctx, life, data):
    from capitalguard.interfaces.telegram import management_handlers as mh
    from capitalguard.interfaces.telegram.schemas import TypedCallback
    q = MagicMock()
    q.answer = AsyncMock()
    q.edit_message_text = AsyncMock()
    q.message = NS(chat_id=1, message_id=2)
    with patch.object(mh, "get_service", return_value=life):
        asyncio.run(mh.PortfolioController.handle_edit_confirm(
            NS(callback_query=q), ctx, MagicMock(),
            NS(telegram_user_id=9100888), TypedCallback.parse(data)))
    return q


def test_old_edit_buttons_cannot_confirm_or_cancel_a_newer_staging():
    import time
    from capitalguard.interfaces.telegram.conversation_handlers import AWAITING_INPUT_KEY
    state = {"action": "edit_notes", "rec_id": 4242, "chat_id": 1,
             "message_id": 2, "ts": time.time()}
    ctx = NS(user_data={AWAITING_INPUT_KEY: dict(state),
                        "last_input_state": dict(state)},
             bot=NS(username="b", edit_message_text=AsyncMock()))
    life = MagicMock()
    life.update_entry_and_notes_async = AsyncMock()
    life.repo.get = MagicMock(return_value=None)
    first = _stage_edit(ctx, life, "first value")
    second = _stage_edit(ctx, life, "second value")
    assert first["✅ تأكيد التغيير"] != second["✅ تأكيد التغيير"]
    # The superseded confirm and cancel, and a pre-version button, do nothing.
    for stale in (first["✅ تأكيد التغيير"], first["❌ إلغاء بلا تغيير"],
                  "mgmt:confirm_edit:4242", "mgmt:cancel_edit:4242"):
        q = _press_edit(ctx, life, stale)
        assert "قديم" in q.answer.await_args.args[0]
    life.update_entry_and_notes_async.assert_not_awaited()
    assert ctx.user_data["last_input_state"]["pending"]["value"] == "second value"
    # The current button applies exactly its own staged value.
    _press_edit(ctx, life, second["✅ تأكيد التغيير"])
    life.update_entry_and_notes_async.assert_awaited_once()
    assert life.update_entry_and_notes_async.await_args.kwargs["new_notes"] == "second value"


# ---------- internal codes never reach the user ----------

@pytest.mark.asyncio
async def test_keyboards_channel_code_is_not_a_title_substitute():
    from capitalguard.interfaces.telegram.keyboards import build_open_recs_keyboard

    class Prices:
        async def get_cached_price(self, asset, market):
            return None

    item = NS(id=1, asset="BTCUSDT", side="LONG", market="Futures", entry="47000",
              stop_loss="46500", unified_status="ACTIVE",
              source_type="ANALYST_RECOMMENDATION", channel_title=None,
              channel_name=None, channel_code="CH-000123",
              channel_codes=["CH-000123"], display_ref=None, public_ref="CG-1",
              targets=[{"price": "47800", "close_percent": "50"}],
              is_user_trade=False, plan_monitor_link_only=False)
    kb = await build_open_recs_keyboard([item], 1, Prices(), "activated")
    joined = "\n".join(b.text for row in kb.inline_keyboard for b in row)
    assert "CH-000123" not in joined
    assert "قناة غير مسماة" in joined


def test_historical_unknown_result_code_is_arabic_not_the_code():
    from capitalguard.interfaces.telegram.historical_forwarding_handler import (
        _watch_refusal_text)
    text = _watch_refusal_text("SOME_INTERNAL_CODE_XYZ")
    assert "SOME_INTERNAL_CODE_XYZ" not in text
    assert "تعذر" in text and "الخطوة" not in text  # plain Arabic refusal + next step
    assert "أعد المحاولة" in text
    assert "وقت نشر" in _watch_refusal_text("PUBLISH_TIME_MISSING")


# ---------- old reply-keyboard labels keep working ----------

def test_old_reply_keyboard_labels_stay_registered_aliases():
    from capitalguard.interfaces.telegram import commands as c
    handlers = []
    app = MagicMock()
    app.add_handler = lambda h, *a, **k: handlers.append(h)
    c.register_commands(app)
    patterns = {}
    for h in handlers:
        pattern = getattr(getattr(h, "filters", None), "pattern", None)
        if pattern is not None:
            patterns[pattern.pattern] = h.callback
    for old in (r"^📚 /commands$", r"^📂 My Portfolio$", r"^📱 Web Portfolio$",
                r"^💎 ترقية لمحلل \(Upgrade\)$", r"^🛠️ /admin$"):
        assert old in patterns, old
    assert patterns[r"^📂 My Portfolio$"] is c.portfolio_command_entry
    assert patterns[r"^💎 ترقية لمحلل \(Upgrade\)$"] is c.request_analyst_upgrade
