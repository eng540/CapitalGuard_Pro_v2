# --- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/interfaces/telegram/channel_linking_handler.py ---
# src/capitalguard/interfaces/telegram/channel_linking_handler.py
# (v1.7 - Warning Suppress)
"""
نظام ربط وفك ربط القنوات المحسَن - إصدار إنتاجي مستقر
✅ معالجة محسنة للأخطاء والاستثناءات
✅ تحقق متقدم من صلاحيات البوت
✅ نظام مهلات للمحادثات
✅ FIX: Added `per_message=False` to ConversationHandler registrations to suppress PTBUserWarning noise in logs.
"""

import logging
import time
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    ContextTypes,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ConversationHandler,
)

from capitalguard.infrastructure.db.uow import uow_transaction
from .auth import require_active_user, require_analyst_user
from .handler_flow import (
    consumes_update,
    dispatch_main_menu_nav,
    end_other_nav_dialogues,
)
from .keyboards import MAIN_MENU_NAV_TEXTS
from capitalguard.infrastructure.db.repository import ChannelRepository

log = logging.getLogger(__name__)

# --- Conversation States ---
AWAITING_CHANNEL_FORWARD = 1
AWAITING_UNLINK_SELECTION = 2
AWAIT_UNLINK_CONFIRM = 3

# --- Timeout Configuration ---
LINKING_TIMEOUT = 600  # 10 دقائق
LAST_ACTIVITY_KEY = "last_linking_activity"

def clean_linking_state(context: ContextTypes.DEFAULT_TYPE):
    """تنظيف حالة ربط القنوات"""
    context.user_data.pop(LAST_ACTIVITY_KEY, None)

def update_linking_activity(context: ContextTypes.DEFAULT_TYPE):
    """تحديث وقت النشاط الأخير"""
    context.user_data[LAST_ACTIVITY_KEY] = time.time()

def check_linking_timeout(context: ContextTypes.DEFAULT_TYPE) -> bool:
    """التحقق من انتهاء مدة محادثة الربط"""
    last_activity = context.user_data.get(LAST_ACTIVITY_KEY, 0)
    current_time = time.time()
    return current_time - last_activity > LINKING_TIMEOUT

async def handle_linking_timeout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """معالجة انتهاء مدة محادثة الربط"""
    if check_linking_timeout(context):
        clean_linking_state(context)
        if update.callback_query:
            await update.callback_query.answer("انتهت مدة الجلسة", show_alert=True)
            await update.callback_query.edit_message_text("⏰ انتهت مدة الجلسة. يرجى البدء من جديد.")
        elif update.message:
            await update.message.reply_text("⏰ انتهت مدة الجلسة. يرجى البدء من جديد.")
        return True
    return False

# --- Conversation Entry Point (Link) ---
@uow_transaction
@require_active_user
@require_analyst_user
async def link_channel_entry(update: Update, context: ContextTypes.DEFAULT_TYPE, **kwargs) -> int:
    """بدء محادثة ربط قناة جديدة"""
    clean_linking_state(context)
    update_linking_activity(context)
    
    help_text = """
🔗 <b>ربط قناة جديدة</b>

لربط قناة حيث يمكن للبوت نشر الإشارات:

1️⃣ <b>أضف البوت كمسؤول في قناتك</b> مع الصلاحيات التالية:
   • ✏️ نشر الرسائل
   • 🗑️ حذف الرسائل
   • 👁️ مشاهدة المعلومات الأساسية

2️⃣ <b>حوِّل (Forward) أي رسالة</b> من تلك القناة إلى هذه الدردشة دون إخفاء المصدر.
3️⃣ <b>انتظر التحقق التلقائي</b> من صلاحيات البوت: ستظهر في قناتك رسالة اختبار قصيرة «جاري التحقق من صلاحيات البوت» ثم تُحذف تلقائياً؛ هذا معلن هنا قبل ظهورها.

<code>يمكنك الإلغاء في أي وقت باستخدام /cancel</code>
    """
    
    await update.message.reply_html(help_text)
    return AWAITING_CHANNEL_FORWARD

# --- Permission Verification ---
async def _bot_has_required_rights(context: ContextTypes.DEFAULT_TYPE, channel_id: int) -> tuple[bool, str]:
    """التحقق من أن البوت لديه الصلاحيات المطلوبة في القناة"""
    try:
        # محاولة إرسال رسالة اختبار
        test_message = await context.bot.send_message(
            chat_id=channel_id,
            text="🔍 جاري التحقق من صلاحيات البوت... (هذه الرسالة ستُحذف تلقائياً)"
        )
        
        # محاولة حذف الرسالة
        await context.bot.delete_message(chat_id=channel_id, message_id=test_message.message_id)
        
        return True, "✅ الصلاحيات كافية"
        
    except Exception as e:
        error_msg = str(e).lower()
        
        if "chat not found" in error_msg:
            return False, "❌ البوت غير موجود في القناة"
        elif "not enough rights" in error_msg or "rights" in error_msg:
            return False, "❌ صلاحيات البوت غير كافية. تأكد من أنه مسؤول مع صلاحية 'نشر الرسائل'"
        elif "bot was blocked" in error_msg:
            return False, "❌ البوت محظور في القناة"
        else:
            return False, "❌ تعذّر التحقق من الصلاحيات الآن. حاول مرة أخرى لاحقًا."

# --- Linking Flow ---
@uow_transaction
@require_active_user
@require_analyst_user
async def received_channel_forward(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs) -> int:
    """معالجة الرسالة المعاد توجيهها وربط القناة إذا كانت صالحة"""
    
    if await handle_linking_timeout(update, context):
        return ConversationHandler.END
        
    update_linking_activity(context)
    msg = update.message

    # الكشف عن القناة المصدر (متوافق مع API v7+)
    forwarded_from_chat = (
        getattr(msg, "forward_from_chat", None)
        or getattr(getattr(msg, "forward_origin", None), "chat", None)
        or getattr(msg, "sender_chat", None)
    )

    # التحقق من أن المصدر قناة
    is_from_channel = forwarded_from_chat and str(getattr(forwarded_from_chat, "id", 0)).startswith("-100")
    if not is_from_channel:
        await msg.reply_html(
            "❌ <b>هذه ليست رسالة من قناة</b>\n\n"
            "يرجى تحويل (Forward) رسالة من <b>قناة تليجرام</b> دون إخفاء المصدر، وليس من مجموعة أو دردشة خاصة.\n"
            "يمكنك المحاولة مرة أخرى أو /cancel للإلغاء."
        )
        return AWAITING_CHANNEL_FORWARD

    chat_id = int(forwarded_from_chat.id)
    title = forwarded_from_chat.title or "بدون عنوان"
    username = getattr(forwarded_from_chat, 'username', None)

    # التحقق من أن القناة غير مربوطة مسبقاً
    repo = ChannelRepository(db_session)
    existing_channel = repo.find_by_telegram_id_and_analyst(channel_id=chat_id, analyst_id=db_user.id)
    if existing_channel:
        status = "✅ نشطة" if existing_channel.is_active else "❌ غير نشطة"
        await msg.reply_html(
            f"☑️ <b>القناة مربوطة بالفعل</b>\n\n"
            f"• <b>اسم القناة:</b> {title}\n"
            f"• <b>الحالة:</b> {status}\n\n"
            f"استخدم /unlink_channel لفك الربط عند الحاجة."
        )
        return ConversationHandler.END

    # التحقق من صلاحيات البوت
    await msg.reply_html(f"⏳ <b>جاري التحقق من الصلاحيات في '{title}'...</b>\nستظهر الآن في القناة رسالة اختبار قصيرة ثم تُحذف تلقائياً.")
    
    has_rights, rights_message = await _bot_has_required_rights(context, chat_id)
    
    if not has_rights:
        await msg.reply_html(
            f"❌ <b>فشل التحقق من الصلاحيات</b>\n\n"
            f"<b>القناة:</b> {title}\n"
            f"<b>الخطأ:</b> {rights_message}\n\n"
            f"يرجى التأكد من:\n"
            f"1. إضافة البوت كمسؤول في القناة\n"
            f"2. منحه صلاحية <b>نشر الرسائل</b>\n"
            f"3. إعادة تحويل رسالة من القناة دون إخفاء المصدر\n\n"
            f"أو /cancel للإلغاء."
        )
        return AWAITING_CHANNEL_FORWARD

    # ربط القناة
    try:
        repo.add(
            analyst_id=db_user.id, 
            telegram_channel_id=chat_id, 
            username=username, 
            title=title
        )
        
        username_display = f"(@{username})" if username else "(قناة خاصة)"
        success_message = (
            f"✅ <b>تم ربط القناة بنجاح!</b>\n\n"
            f"• <b>اسم القناة:</b> {title}\n"
            f"• <b>المستخدم:</b> {username_display}\n\n"
            f"يمكنك الآن نشر التوصيات في هذه القناة عبر نظام التوصيات."
        )
        
        await msg.reply_html(success_message)
        return ConversationHandler.END
        
    except Exception as e:
        log.error("Failed to link channel %s: error_type=%s", chat_id, type(e).__name__)
        await msg.reply_html(
            f"❌ <b>فشل ربط القناة</b>\n\n"
            "حدث خطأ غير متوقع. حاول مرة أخرى لاحقًا.\n"
            f"يرجى المحاولة مرة أخرى أو التواصل مع الدعم."
        )
        return AWAITING_CHANNEL_FORWARD

# --- Unlink Flow Entry ---
@uow_transaction
@require_active_user
@require_analyst_user
async def start_unlink_channel(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs) -> int:
    """عرض قائمة القنوات المربوطة لفك الربط"""
    
    if await handle_linking_timeout(update, context):
        return ConversationHandler.END
        
    update_linking_activity(context)
    
    query = update.callback_query
    if query:
        await query.answer()
        message = query.message
    else:
        message = update.message

    repo = ChannelRepository(db_session)
    channels = repo.list_by_analyst(db_user.id, only_active=False)

    if not channels:
        no_channels_text = "❌ <b>لا توجد قنوات مرتبطة بحسابك</b>\n\nاستخدم /link_channel لربط قناة جديدة."
        if query:
            await query.edit_message_text(no_channels_text, parse_mode="HTML")
        else:
            await message.reply_html(no_channels_text)
        return ConversationHandler.END

    keyboard = []
    for channel in channels:
        channel_name = f"{channel.title or 'بدون عنوان'}"
        if channel.username:
            channel_name += f" (@{channel.username})"
        else:
            channel_name += " (خاص)"
            
        status = "✅" if channel.is_active else "❌"
        channel_name = f"{status} {channel_name}"
        
        callback_data = f"confirm_unlink:{channel.telegram_channel_id}"
        keyboard.append([InlineKeyboardButton(channel_name, callback_data=callback_data)])
    
    keyboard.append([InlineKeyboardButton("❌ إلغاء العملية", callback_data="cancel_unlink")])
    
    markup = InlineKeyboardMarkup(keyboard)
    
    text = """
<b>🔗 إدارة القنوات المربوطة</b>

اختر القناة التي تريد فك ربطها:
• ✅ = نشطة ومتاحة للنشر
• ❌ = غير نشطة

<code>سيتم إزالة القناة من قائمة النشر التلقائي</code>
    """
    
    if query:
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
    else:
        await message.reply_text(text, reply_markup=markup, parse_mode="HTML")
    
    return AWAIT_UNLINK_CONFIRM

# --- Handle Unlink Confirmation ---
@uow_transaction
@require_active_user
@require_analyst_user
async def confirm_unlink_channel(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs) -> int:
    """معالجة تأكيد فك الربط وإزالة القناة"""
    query = update.callback_query
    await query.answer()
    
    if await handle_linking_timeout(update, context):
        return ConversationHandler.END
        
    update_linking_activity(context)

    if not query.data.startswith("confirm_unlink:"):
        await query.edit_message_text("❌ اختيار غير صالح.")
        return ConversationHandler.END

    channel_id = int(query.data.split(":", 1)[1])
    repo = ChannelRepository(db_session)
    channel = repo.find_by_telegram_id_and_analyst(channel_id, db_user.id)

    if not channel:
        await query.edit_message_text("⚠️ القناة غير موجودة أو غير مرتبطة بحسابك.")
        return ConversationHandler.END

    channel_title = channel.title or "بدون عنوان"
    channel_username = channel.username or "خاص"
    
    try:
        repo.delete(channel)
        
        success_text = (
            f"✅ <b>تم فك الربط بنجاح</b>\n\n"
            f"• <b>القناة:</b> {channel_title}\n"
            f"• <b>المستخدم:</b> @{channel_username}\n"
            f"• <b>المعرف:</b> <code>{channel_id}</code>\n\n"
            f"لم تعد هذه القناة متاحة للنشر التلقائي."
        )
        
        await query.edit_message_text(success_text, parse_mode="HTML")
        return ConversationHandler.END
        
    except Exception as e:
        log.error("Failed to unlink channel %s: error_type=%s", channel_id, type(e).__name__)
        await query.edit_message_text(
            f"❌ <b>فشل فك الربط</b>\n\n"
            "حدث خطأ غير متوقع. حاول مرة أخرى لاحقًا."
        )
        return ConversationHandler.END

# --- Cancel Unlink ---
async def cancel_unlink_channel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """إلغاء عملية فك الربط"""
    if update.callback_query:
        query = update.callback_query
        await query.answer()
        await query.edit_message_text("❌ تم إلغاء عملية فك الربط.")
    else:
        await update.message.reply_text("❌ تم إلغاء عملية فك الربط.")
    
    clean_linking_state(context)
    return ConversationHandler.END

# --- Fallback / Cancel for Linking ---
async def cancel_link_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """إلغاء عملية الربط"""
    await update.message.reply_text("❌ تم إلغاء عملية ربط القناة.")
    clean_linking_state(context)
    return ConversationHandler.END

def _end_named_conversation(update, context, name: str) -> bool:
    """Remove one named group-0 conversation state for this chat/user.

    PTB runs one handler per group, so a navigation press taken by one
    armed dialogue never reaches another armed dialogue in the same group;
    the first dialogue ends the other explicitly instead of leaving it
    armed behind the navigation. Same registry lookup pattern as
    conversation_handlers._creation_conversation_state. Returns True if a
    live state was removed; any lookup problem is logged by type only and
    reported as False, never raised into the navigation.
    """
    try:
        app = getattr(context, "application", None)
        chat, user = update.effective_chat, update.effective_user
        if app is None or chat is None or user is None:
            return False
        for handler in app.handlers.get(0, []):
            if isinstance(handler, ConversationHandler) and handler.name == name:
                key = (chat.id, user.id)
                was_active = handler._conversations.pop(key, None) is not None
                job = handler.timeout_jobs.pop(key, None)
                if job is not None:
                    job.schedule_removal()
                return was_active
    except Exception as exc:
        log.warning("ending %s conversation failed (%s)", name, type(exc).__name__)
    return False


def end_linking_conversation(update, context) -> bool:
    """End the link wait from another dialogue's navigation exit.

    Linking is registered before historical staging in group 0, so when
    both waits are armed the press is taken by linking alone and staging
    would stay armed (reviewer 2026-12-29 14:46 Aden); symmetrically, a
    staging-first press ends the link wait through here. Same key cleanup
    as explicit cancel.
    """
    clean_linking_state(context)
    return _end_named_conversation(update, context, "channel_linking_conversation")


async def nav_exit_linking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Main-menu navigation ends the link wait, then navigates.

    The forward-only state never matched a navigation label, so the press
    navigated (commands.py, same group) while the link wait stayed armed
    behind it: a channel forward sent later, meant as historical/direct
    intake, would link that channel with no confirmation. Same cleanup as
    explicit cancel, without the cancellation reply; the callback-only
    unlink state is untouched (its later button press is the confirmation).
    Linking is registered first in group 0, so this handler takes the
    press alone: every other named dialogue armed at the same time
    (staging, creation, log, partial/user-trade close) ends too instead
    of staying armed behind the navigation.
    """
    clean_linking_state(context)
    end_other_nav_dialogues(
        update, context, exclude="channel_linking_conversation")
    await dispatch_main_menu_nav(update, context)
    return ConversationHandler.END

# --- Registration ---
def register_channel_linking_handler(app: Application):
    """تسجيل معالجات ربط وفك ربط القنوات"""
    
    # محادثة الربط
    link_conv = ConversationHandler(
        entry_points=[CommandHandler("link_channel", link_channel_entry)],
        states={
            AWAITING_CHANNEL_FORWARD: [
                MessageHandler(filters.Text(list(MAIN_MENU_NAV_TEXTS)) & ~filters.FORWARDED, nav_exit_linking),
                MessageHandler(filters.FORWARDED & filters.ChatType.PRIVATE, consumes_update(received_channel_forward))
            ]
        },
        fallbacks=[CommandHandler("cancel", cancel_link_handler)],
        name="channel_linking_conversation",
        persistent=False,
        per_user=True,
        per_chat=True,
        per_message=False, # ✅ FIX: Suppress warning
        conversation_timeout=LINKING_TIMEOUT,
    )

    # محادثة فك الربط
    unlink_conv = ConversationHandler(
        entry_points=[
            CommandHandler("unlink_channel", start_unlink_channel),
            CallbackQueryHandler(start_unlink_channel, pattern=r"^admin:unlink_channel$")
        ],
        states={
            AWAIT_UNLINK_CONFIRM: [
                CallbackQueryHandler(confirm_unlink_channel, pattern=r"^confirm_unlink:"),
                CallbackQueryHandler(cancel_unlink_channel, pattern=r"^cancel_unlink$")
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_unlink_channel)],
        name="unlink_channel_conversation",
        persistent=False,
        per_user=True,
        per_chat=True,
        per_message=False, # ✅ FIX: Suppress warning
        conversation_timeout=LINKING_TIMEOUT,
    )

    app.add_handler(link_conv)
    app.add_handler(unlink_conv)
    
    log.info("✅ Channel linking handler registered successfully - PRODUCTION READY")

# التصديرات
__all__ = [
    'register_channel_linking_handler',
    'link_channel_entry',
    'received_channel_forward', 
    'start_unlink_channel',
    'confirm_unlink_channel',
    'cancel_link_handler',
    'cancel_unlink_channel'
]
#--- END OF FULL, FINAL, AND CONFIRMED READ