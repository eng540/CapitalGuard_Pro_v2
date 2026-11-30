"""In-bot analyst access request: the user taps a button, the admin approves or rejects with one tap.

Callback data carries only an action and a request id. The role and the decision rules come from the database row and
the service, and the admin identity is checked again inside the service."""
from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, ContextTypes, MessageHandler, filters

from capitalguard.application.services import role_request_service as svc
from capitalguard.config import settings
from capitalguard.infrastructure.db.uow import uow_transaction

log = logging.getLogger(__name__)

CB_GO, CB_CANCEL, CB_OK, CB_NO = "rr:go", "rr:cancel", "rr:ok:", "rr:no:"
BUTTON_TEXT = "💎 ترقية لمحلل (Upgrade)"

INTRO = (
    "🎓 <b>طلب صلاحية محلل</b>\n"
    "المحلل يستطيع إنشاء التوصيات وإدارة القنوات.\n"
    "اضغط الزر لإرسال طلبك؛ سيراجعه المشرف وتصلك النتيجة هنا."
)
TEXTS = {
    svc.CREATED: "✅ تم إرسال طلبك. الحالة: قيد المراجعة.",
    svc.PENDING: "طلبك قيد المراجعة بالفعل. ستصلك النتيجة هنا.",
    svc.COOLDOWN: "لم تتم الموافقة على طلبك السابق. يمكنك إرسال طلب جديد بعد 7 أيام من القرار.",
    svc.LIMIT: "وصلت إلى الحد الأقصى لعدد الطلبات. تواصل مع المشرف مباشرة.",
    svc.ALREADY_ANALYST: "حسابك محلل بالفعل. استخدم /newrec و/channels.",
    svc.CANCELED: "تم إلغاء طلبك.",
    svc.NOTHING_PENDING: "لا يوجد طلب قيد المراجعة.",
}
APPROVED_TEXT = (
    "✅ تمت الموافقة. أنت الآن محلل.\n"
    "ابدأ بـ:\n/newrec لإنشاء توصية\n/channels لربط قناتك\n/commands لكل الأوامر"
)
REJECTED_TEXT = "لم تتم الموافقة على طلبك حالياً. يمكنك المحاولة مرة أخرى بعد 7 أيام."


def _admin_id():
    return getattr(settings, "TELEGRAM_ADMIN_CHAT_ID", None)


def _user_keyboard(pending: bool) -> InlineKeyboardMarkup:
    if pending:
        return InlineKeyboardMarkup([[InlineKeyboardButton("إلغاء الطلب", callback_data=CB_CANCEL)]])
    return InlineKeyboardMarkup([[InlineKeyboardButton("📨 إرسال طلب صلاحية محلل", callback_data=CB_GO)]])


def _admin_keyboard(request_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ موافقة", callback_data=f"{CB_OK}{int(request_id)}"),
        InlineKeyboardButton("❌ رفض", callback_data=f"{CB_NO}{int(request_id)}"),
    ]])


async def open_request_screen(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    if svc._is_analyst(db_user):
        await update.message.reply_html(TEXTS[svc.ALREADY_ANALYST])
        return
    pending = svc.pending_for(db_session, db_user) is not None
    await update.message.reply_html(TEXTS[svc.PENDING] if pending else INTRO, reply_markup=_user_keyboard(pending))


async def _notify_admin(bot, db_session, row, user) -> bool:
    admin = _admin_id()
    if not admin:
        log.warning("Role request %s saved but TELEGRAM_ADMIN_CHAT_ID is not set", row.id)
        return False
    try:
        sent = await bot.send_message(
            chat_id=int(admin), text=svc.admin_notice_text(row, user), parse_mode="HTML",
            reply_markup=_admin_keyboard(row.id),
        )
        row.admin_chat_id = int(admin)
        row.admin_message_id = getattr(sent, "message_id", None)
        db_session.flush()
        return True
    except Exception as exc:  # the request row is already saved; the admin can still find it later
        log.error("Role request %s admin notice failed (%s)", row.id, type(exc).__name__)
        return False


async def handle_role_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user=None, **kwargs):
    query = update.callback_query
    data = str(query.data or "")
    actor_id = update.effective_user.id
    bot = context.bot

    if data in (CB_GO, CB_CANCEL):
        if db_user is None:
            await query.answer("تعذر التحقق من حسابك.", show_alert=True)
            return
        if data == CB_GO:
            outcome, row = svc.create_request(db_session, db_user)
            if outcome == svc.CREATED:
                await _notify_admin(bot, db_session, row, db_user)
        else:
            outcome, row = svc.cancel_request(db_session, db_user)
        await query.answer()
        await query.edit_message_text(
            TEXTS.get(outcome, TEXTS[svc.NOTHING_PENDING]), parse_mode="HTML",
            reply_markup=_user_keyboard(True) if outcome in (svc.CREATED, svc.PENDING) else None,
        )
        return

    if data.startswith((CB_OK, CB_NO)):
        approve = data.startswith(CB_OK)
        try:
            request_id = int(data.split(":")[2])
        except (IndexError, ValueError):
            await query.answer()
            return
        outcome, row, requester = svc.decide(
            db_session, request_id=request_id, decider_telegram_id=actor_id,
            admin_telegram_id=_admin_id(), approve=approve,
        )
        if outcome == svc.UNAUTHORIZED:
            await query.answer("غير مصرح", show_alert=True)
            return
        if outcome in (svc.NOT_FOUND, svc.ALREADY_DECIDED, svc.SELF_DECISION):
            await query.answer({svc.NOT_FOUND: "الطلب غير موجود", svc.ALREADY_DECIDED: "سبق اتخاذ قرار في هذا الطلب",
                                svc.SELF_DECISION: "لا يمكن البت في طلبك الشخصي"}[outcome], show_alert=True)
            return
        await query.answer("تم")
        label = "✅ تمت الموافقة" if outcome == svc.APPROVED else "❌ تم الرفض"
        try:
            await query.edit_message_text(
                f"{svc.admin_notice_text(row, requester)}\n\n{label}", parse_mode="HTML", reply_markup=None)
        except Exception as exc:
            log.warning("Role request %s admin message edit failed (%s)", row.id, type(exc).__name__)
        try:
            await bot.send_message(
                chat_id=int(requester.telegram_user_id),
                text=APPROVED_TEXT if outcome == svc.APPROVED else REJECTED_TEXT,
            )
        except Exception as exc:
            log.error("Role request %s requester notice failed (%s)", row.id, type(exc).__name__)


# Decorated entry points (the unit of work injects the session and the user).
@uow_transaction
async def open_request_screen_cmd(update, context, db_session, db_user=None, **kwargs):
    if db_user is None:
        await update.message.reply_html("تعذر التحقق من حسابك. أرسل /start أولاً.")
        return
    await open_request_screen(update, context, db_session, db_user)


@uow_transaction
async def role_callback(update, context, db_session, db_user=None, **kwargs):
    await handle_role_callback(update, context, db_session, db_user)


def register_role_request_handlers(app) -> None:
    app.add_handler(MessageHandler(filters.Regex(r"^💎 ترقية لمحلل \(Upgrade\)$"), open_request_screen_cmd))
    app.add_handler(CallbackQueryHandler(role_callback, pattern=r"^rr:(go|cancel|ok:\d+|no:\d+)$"))
