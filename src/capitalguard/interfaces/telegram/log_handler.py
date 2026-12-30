"""R1 direct-input trade logging flow.

The /log command records a trader-owned signal in WATCHLIST status. It reuses
 the existing parser and CreationService forwarding contract, while marking the
 source explicitly as DIRECT_INPUT for later funnel and analytics work.
"""

from __future__ import annotations

import html
import logging
import uuid
from typing import Any, Dict, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from capitalguard.application.display_presentation import (
    arabic_mode_label, arabic_status_label, display_ref_or_unavailable,
    qualified_display_ref,
)
from capitalguard.application.services.trade_service import TradeService
from capitalguard.infrastructure.db.uow import uow_transaction
from .auth import require_active_user
from .handler_flow import dispatch_main_menu_nav, end_other_nav_dialogues
from .helpers import get_service
from .keyboards import CallbackBuilder, MAIN_MENU_NAV_TEXTS
from .parsers import parse_editor_command, parse_rec_command
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

log = logging.getLogger(__name__)

LOG_AWAIT_INPUT, LOG_AWAIT_CONFIRM, LOG_AWAIT_SHARES = range(3)
LOG_SHARES_CHOICES = ("as_written", "equal_separate", "manual")
LOG_DRAFT_KEY = "r1_log_draft"
LOG_TOKEN_LENGTH = 12


def _clear_log_state(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop(LOG_DRAFT_KEY, None)


def _contains_multiple_log_commands(raw_text: str) -> bool:
    """Detect pasted batches so one Telegram message cannot be parsed as one trade."""
    lines = [line.strip() for line in (raw_text or "").splitlines() if line.strip()]
    return sum(line.startswith("/log") for line in lines) > 1 or (raw_text or "").count("/log") > 1


def _parse_log_text(raw_text: str) -> Optional[Dict[str, Any]]:
    """Parse direct input using the same quick/editor contracts as /rec."""
    text = (raw_text or "").strip()
    if not text or _contains_multiple_log_commands(text):
        return None
    parser = parse_editor_command if ":" in text or "\n" in text else parse_rec_command
    # Item 10: /log shares the /newrec contract — bare target shares stay
    # unstated (None) and the review asks the explicit choice; the old
    # silent 0%/.../100% substitution is gone from this door only.
    parsed = parser(text, targets_bare_unstated=True)
    if not parsed:
        return None
    parsed["source_type"] = "DIRECT_INPUT"
    return parsed


def _shares_unstated(trade_data: Dict[str, Any]) -> bool:
    # A written 0 is a stated share (91000@0), never absence: only a
    # target with no share written at all (None) is unstated.
    targets = trade_data.get("targets") or []
    return bool(targets) and all(
        isinstance(t, dict) and t.get("close_percent") is None
        for t in targets)


def _review_markup(token: str, trade_data: Optional[Dict[str, Any]] = None) -> InlineKeyboardMarkup:
    short_token = token[:LOG_TOKEN_LENGTH]
    rows = []
    # No confirm button before the shares choice is complete: a press
    # queued before the choice must never confirm after it.
    needs_choice = trade_data is not None and _shares_unstated(trade_data) \
        and trade_data.get("shares_choice") not in ("as_written", "equal_separate")
    if needs_choice and trade_data.get("shares_choice") not in LOG_SHARES_CHOICES:
        rows.append([
            InlineKeyboardButton("كما كُتبت — بقية معلنة",
                                 callback_data=CallbackBuilder.create("log", "shares_as_written", short_token)),
            InlineKeyboardButton("سيناريو متساوٍ منفصل",
                                 callback_data=CallbackBuilder.create("log", "shares_equal_separate", short_token)),
        ])
        rows.append([
            InlineKeyboardButton("إكمال الحصص يدوياً",
                                 callback_data=CallbackBuilder.create("log", "shares_manual", short_token)),
        ])
    cancel = InlineKeyboardButton(
        "❌ إلغاء", callback_data=CallbackBuilder.create("log", "cancel", short_token))
    if needs_choice:
        rows.append([cancel])
    else:
        rows.append([
            InlineKeyboardButton(
                "✅ تسجيل في المتابعة",
                callback_data=CallbackBuilder.create("log", "confirm", short_token),
            ),
            cancel,
        ])
    return InlineKeyboardMarkup(rows)


def _review_text(trade_data: Dict[str, Any]) -> str:
    targets = trade_data.get("targets") or []

    def _target_label(target: Dict[str, Any]) -> str:
        share = target.get("close_percent")
        price = html.escape(str(target.get("price")))
        if share is None:
            return f"{price} (حصة غير مذكورة)"
        return f"{price} ({share:g}%)"

    target_text = "، ".join(_target_label(target) for target in targets)
    shares_line = ""
    if _shares_unstated(trade_data):
        choice = trade_data.get("shares_choice")
        if choice == "as_written":
            shares_line = "حصص الأهداف: كما كُتبت — غير مذكورة، والبقية معلنة بلا استبدال.\n"
        elif choice == "equal_separate":
            shares_line = "حصص الأهداف: سيناريو متساوٍ منفصل خارج المقام؛ الحصص نفسها غير مذكورة.\n"
        elif choice == "manual":
            shares_line = "حصص الأهداف: إكمال يدوي — أدخل حصة موجبة لكل هدف.\n"
        else:
            shares_line = ("حصص الأهداف غير مذكورة: اختر صراحة من أزرار الحصص أسفل المراجعة. "
                           "لن تُستبدل بـ0% و100% قبل اختيارك.\n")
    if not shares_line and any(isinstance(t, dict) and t.get("close_percent") == 0
                               for t in targets):
        shares_line = "حصص الأهداف كما كُتبت، والصفر المكتوب حصة مذكورة لا غياب؛ البقية معلنة.\n"
    notes = str(trade_data.get("notes") or "").strip()
    notes_line = f"الملاحظات: {html.escape(notes)}\n" if notes else ""
    side_raw = str(trade_data.get('side', '')).upper()
    side_label = "شراء LONG" if side_raw in ("LONG", "BUY") else "بيع SHORT" if side_raw in ("SHORT", "SELL") else "غير متاح"
    leverage_x = trade_data.get("leverage_x")
    leverage_line = (
        f"الرافعة: <b>{leverage_x}x</b>\n"
        if isinstance(leverage_x, int) and not isinstance(leverage_x, bool) and leverage_x > 0
        else ""
    )
    return (
        "<b>مراجعة الصفقة المباشرة</b>\n\n"
        f"الأصل: <code>{html.escape(str(trade_data.get('asset', '')))}</code>\n"
        f"الاتجاه: <b>{side_label}</b>\n"
        f"الدخول: <code>{html.escape(str(trade_data.get('entry', '')))}</code>\n"
        f"الوقف: <code>{html.escape(str(trade_data.get('stop_loss', '')))}</code>\n"
        f"{leverage_line}"
        f"الأهداف: <code>{target_text}</code>\n"
        f"{shares_line}{notes_line}\n"
        f"الحالة بعد التأكيد: <b>{arabic_status_label('WATCHLIST')}</b>\n"
        f"المصدر: <b>{arabic_mode_label('DIRECT_INPUT')}</b>"
    )


async def _show_log_review(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = context.user_data.get(LOG_DRAFT_KEY)
    if not draft:
        return ConversationHandler.END
    message = update.effective_message
    if update.callback_query:
        message = update.callback_query.message
    await message.reply_html(
        _review_text(draft["trade_data"]),
        reply_markup=_review_markup(draft["token"], draft["trade_data"]),
    )
    return LOG_AWAIT_CONFIRM


async def _accept_log_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw_text = (update.message.text or "").strip()
    if _contains_multiple_log_commands(raw_text):
        await update.message.reply_html(
            "⚠️ أرسل أمر <b>/log</b> واحدًا فقط في كل رسالة. "
            "لا تلصق عدة عينات دفعة واحدة؛ أرسل العينة التالية بعد تأكيد السابقة."
        )
        return LOG_AWAIT_INPUT
    parsed = _parse_log_text(raw_text)
    if not parsed:
        await update.message.reply_html(
            "❌ لم أستطع تحليل الصفقة. استخدم أحد الشكلين:\n\n"
            "<code>BTCUSDT LONG 90000 89000 91000 92000</code>\n\n"
            "<pre>Asset: BTCUSDT\nSide: LONG\nEntry: 90000\n"
            "SL: 89000\nTPs: 91000 92000</pre>"
        )
        return LOG_AWAIT_INPUT

    context.user_data[LOG_DRAFT_KEY] = {
        "raw_text": raw_text,
        "trade_data": parsed,
        "token": str(uuid.uuid4()),
    }
    try:
        await update.message.delete()
    except Exception as _exc:
        _log_swallowed(log, "log_handler:139", _exc, level=logging.DEBUG)
    return await _show_log_review(update, context)


@uow_transaction
@require_active_user
async def log_entrypoint(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    db_session,
    db_user,
    **kwargs,
) -> int:
    """Start /log, accepting an optional one-line payload after the command."""
    _clear_log_state(context)
    raw_text = " ".join(context.args or []).strip()
    if raw_text:
        if _contains_multiple_log_commands(raw_text):
            await update.effective_message.reply_html(
                "⚠️ أرسل أمر <b>/log</b> واحدًا فقط في كل رسالة."
            )
            return LOG_AWAIT_INPUT
        parsed = _parse_log_text(raw_text)
        if parsed:
            context.user_data[LOG_DRAFT_KEY] = {
                "raw_text": raw_text,
                "trade_data": parsed,
                "token": str(uuid.uuid4()),
            }
            return await _show_log_review(update, context)

    await update.effective_message.reply_html(
        "📝 <b>تسجيل صفقة مباشرة</b>\n\n"
        "أرسلها كسطر واحد:\n"
        "<code>BTCUSDT LONG 90000 89000 91000 92000</code>\n\n"
        "أو كنموذج متعدد الأسطر:\n"
        "<pre>Asset: BTCUSDT\nSide: LONG\nEntry: 90000\nSL: 89000\nTPs: 91000 92000</pre>"
    )
    return LOG_AWAIT_INPUT


@uow_transaction
@require_active_user
async def log_confirmation_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    db_session,
    db_user,
    **kwargs,
) -> int:
    query = update.callback_query
    draft = context.user_data.get(LOG_DRAFT_KEY)
    callback = CallbackBuilder.parse(query.data)
    params = callback.get("params", [])
    token = params[0] if params else ""
    if not draft:
        await query.answer()
        await query.edit_message_text("❌ انتهت صلاحية جلسة /log. أعد المحاولة.")
        return ConversationHandler.END
    if token != draft["token"][:LOG_TOKEN_LENGTH]:
        # Stale button from before a transition: reject it in Arabic,
        # create nothing, and keep the live draft for its current card.
        await query.answer("⚠️ هذا الزر قديم ولم يعد صالحاً. استخدم البطاقة الحالية.",
                           show_alert=True)
        return LOG_AWAIT_CONFIRM
    await query.answer()

    action = callback.get("action")
    if action in ("shares_as_written", "shares_equal_separate"):
        draft["trade_data"]["shares_choice"] = action.removeprefix("shares_")
        draft["token"] = str(uuid.uuid4())  # every transition retires old buttons
        await query.edit_message_text(
            _review_text(draft["trade_data"]), parse_mode=ParseMode.HTML,
            reply_markup=_review_markup(draft["token"], draft["trade_data"]))
        return LOG_AWAIT_CONFIRM
    if action == "shares_manual":
        draft["trade_data"]["shares_choice"] = "manual"
        draft["token"] = str(uuid.uuid4())
        count = len(draft["trade_data"].get("targets") or [])
        await query.edit_message_text(
            f"✍️ أرسل حصة كل هدف ({count}) مفصولة بمسافة، مثل: <code>"
            + " ".join(["50"] * count) + "</code>\n"
            "حصة موجبة لكل هدف ومجموعها لا يتجاوز 100%.",
            parse_mode=ParseMode.HTML)
        return LOG_AWAIT_SHARES
    if action == "cancel":
        await query.edit_message_text("❌ تم إلغاء تسجيل الصفقة.")
        _clear_log_state(context)
        return ConversationHandler.END

    if action != "confirm":
        return LOG_AWAIT_CONFIRM
    if _shares_unstated(draft["trade_data"]) \
            and draft["trade_data"].get("shares_choice") not in ("as_written", "equal_separate"):
        await query.edit_message_text(
            _review_text(draft["trade_data"]), parse_mode=ParseMode.HTML,
            reply_markup=_review_markup(draft["token"], draft["trade_data"]))
        return LOG_AWAIT_CONFIRM

    trade_service = get_service(context, "trade_service", TradeService)
    result = await trade_service.create_trade_from_forwarding_async(
        user_id=str(db_user.telegram_user_id),
        trade_data=draft["trade_data"],
        original_text=draft["raw_text"],
        db_session=db_session,
        status_to_set="WATCHLIST",
        original_published_at=None,
        channel_info=None,
        source_type=draft["trade_data"].get("source_type", "DIRECT_INPUT"),
    )
    if result.get("success"):
        display_ref = qualified_display_ref(result.get("display_ref"))
        public_ref = qualified_display_ref(result.get("public_ref"))
        identity = (
            f"{display_ref} · {public_ref}" if display_ref and public_ref and public_ref != display_ref
            else display_ref_or_unavailable(display_ref or public_ref)
        )
        await query.edit_message_text(
            "✅ <b>تم تسجيل الصفقة في قائمة المتابعة.</b>\n"
            f"📝 <b>مرجع الصفقة:</b> <code>{html.escape(identity)}</code>\n"
            f"📌 <b>المصدر:</b> {arabic_mode_label('DIRECT_INPUT')} · <b>الحالة:</b> {arabic_status_label(result.get('status') or 'WATCHLIST')}",
            parse_mode=ParseMode.HTML,
        )
    elif result.get("duplicate"):
        await query.edit_message_text(
            "ℹ️ هذه الصفقة مسجلة مسبقًا خلال نافذة منع التكرار."
        )
    else:
        error = str(result.get("error") or "")
        if not any("\u0600" <= ch <= "\u06ff" for ch in error):
            error = "تعذر إتمام التسجيل الآن. حاول مرة أخرى بعد لحظات."
        await query.edit_message_text(
            f"⚠️ تعذر تسجيل الصفقة: {html.escape(error)}",
            parse_mode=ParseMode.HTML,
        )
    _clear_log_state(context)
    return ConversationHandler.END


async def log_shares_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Manual share completion for /log (item 10): one positive share per
    target, total at most 100 — the same rule /newrec manual choice uses."""
    draft = context.user_data.get(LOG_DRAFT_KEY)
    if not draft:
        return ConversationHandler.END
    targets = draft["trade_data"].get("targets") or []
    raw = (update.message.text or "").strip().replace("%", " ").replace("٪", " ")
    parts = raw.split()
    shares = []
    for part in parts:
        try:
            value = float(part)
        except ValueError:
            value = -1.0
        shares.append(value)
    if len(shares) != len(targets) or any(v <= 0 or v > 100 for v in shares) \
            or sum(shares) > 100:
        await update.message.reply_html(
            f"⚠️ يلزم {len(targets)} حصة موجبة، واحدة لكل هدف، ومجموعها لا يتجاوز 100%. "
            "أعد الإرسال، أو /cancel للإلغاء.")
        return LOG_AWAIT_SHARES
    for target, share in zip(targets, shares):
        target["close_percent"] = share
    draft["trade_data"]["shares_choice"] = "manual"
    draft["token"] = str(uuid.uuid4())  # manual completion retires old buttons
    return await _show_log_review(update, context)


async def log_cancel_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    _clear_log_state(context)
    if update.effective_message:
        await update.effective_message.reply_text("❌ تم إلغاء تسجيل الصفقة.")
    return ConversationHandler.END


async def nav_exit_log(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Main-menu navigation ends the /log dialogue, then navigates.

    Same state cleanup as explicit cancel, without the cancellation reply:
    the navigation answer is the reply, and no later typed text can be
    swallowed as log input or manual shares. A channel-link wait, staging
    session, creation dialogue, or partial/user-trade close armed at the
    same time ends too: group 0 runs this handler alone, so none of them
    sees the press.
    """
    _clear_log_state(context)
    end_other_nav_dialogues(update, context, exclude="direct_trade_log")
    await dispatch_main_menu_nav(update, context)
    return ConversationHandler.END


def register_log_handler(application: Application) -> None:
    log_conversation = ConversationHandler(
        entry_points=[CommandHandler("log", log_entrypoint)],
        states={
            # ~FORWARDED: a forwarded post whose text is exactly a menu
            # label is intake, not a navigation press.
            LOG_AWAIT_INPUT: [
                MessageHandler(
                    filters.Text(list(MAIN_MENU_NAV_TEXTS)) & ~filters.FORWARDED, nav_exit_log),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE
                    & ~filters.Text(list(MAIN_MENU_NAV_TEXTS)),
                    _accept_log_text,
                )
            ],
            LOG_AWAIT_CONFIRM: [
                CallbackQueryHandler(
                    log_confirmation_handler,
                    pattern=r"^log:(confirm|cancel|shares_as_written|shares_equal_separate|shares_manual):")
            ],
            LOG_AWAIT_SHARES: [
                MessageHandler(
                    filters.Text(list(MAIN_MENU_NAV_TEXTS)) & ~filters.FORWARDED, nav_exit_log),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE
                    & ~filters.Text(list(MAIN_MENU_NAV_TEXTS)),
                    log_shares_handler,
                )
            ],
        },
        fallbacks=[CommandHandler("cancel", log_cancel_handler)],
        name="direct_trade_log",
        per_user=True,
        per_chat=True,
        conversation_timeout=900,
        persistent=False,
        per_message=False,
        # /log during its own review dialogue restarts the log flow
        # instead of falling through to "unknown command" (item 14 repeat:
        # it only worked again after /cancel).
        allow_reentry=True,
    )
    application.add_handler(log_conversation, group=0)
