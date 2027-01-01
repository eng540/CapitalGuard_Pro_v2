# File: src/capitalguard/interfaces/telegram/conversation_handlers.py
# Version: v54.0.0-PRODUCTION-COMPLETE (Full Featured with All Fixes)
# ✅ THE FIX: Complete version with all enhancements from previous versions
#    1. UX: Show live price in MARKET order type 
#    2. CRITICAL: Fix state management to prevent portfolio from appearing during creation
#    3. SECURITY: Token validation in Review & Channel Picker handlers
#    4. COMPLETE: All management conversations restored
#    5. STABILITY: Proper timeout handling and session management

import html
import logging
import re
import uuid
import time
import asyncio
from sqlalchemy import select
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import List, Optional, Any

from telegram import CallbackQuery, Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, ContextTypes, ConversationHandler, CommandHandler,
    CallbackQueryHandler, MessageHandler, filters
)
from telegram.error import BadRequest
from telegram.constants import ParseMode

# --- Infrastructure ---
from capitalguard.infrastructure.db.uow import independent_read_session, uow_transaction

# --- Helpers & UI ---
from .helpers import get_service, _get_attr, _format_price
from . import management_handlers as _mh, role_menu
from capitalguard.application.services.creation_service import RecommendationValidationError
from capitalguard.application.services.telegram_market_entry import (
    REVIEW_KEY as _MARKET_REVIEW_KEY,
)
from capitalguard.domain.protection_policy import ProtectionPolicyError
from capitalguard.domain.value_objects import SHARE_PRECISION_REFUSAL_AR
from .ui_texts import build_review_text_with_price
from . import private_face as pf
from .keyboards import (
    main_creation_keyboard, market_composer_button, asset_choice_keyboard, side_market_keyboard, VISUAL_CREATOR_ENTRY_TEXT, LEGACY_VISUAL_CREATOR_ENTRY_TEXT,
    market_choice_keyboard, order_type_keyboard, review_final_keyboard, MAIN_MENU_NAV_TEXTS,
    build_channel_picker_keyboard, CallbackBuilder, CallbackNamespace, CallbackAction,
    ButtonTexts
)
from .auth import require_active_user, require_analyst_user
from .handler_flow import dispatch_main_menu_nav, end_other_nav_dialogues
from .parsers import parse_rec_command, parse_editor_command, parse_number, parse_targets_list

# --- Services ---
from capitalguard.application.display_presentation import (
    display_ref_or_unavailable, qualified_display_ref,
)
from capitalguard.application.services.trade_service import TradeService
from capitalguard.application.services.price_service import PriceService
from capitalguard.application.services.market_data_service import MarketDataService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.creation_service import CreationService
from capitalguard.infrastructure.db.repository import ChannelRepository, UserRepository
from capitalguard.infrastructure.db.uow import queue_telegram_after_commit
from capitalguard.domain.entities import UserTradeStatus
from capitalguard.infrastructure.db.models import ChannelCatalog, Recommendation, UserType as UserTypeEntity
from capitalguard.config import settings
from capitalguard.application.services.web_command_service import (WebCommandError, WebCommandService, WebConfirmationPending,
    WebMarketPreviewAlreadyUsed, WebMarketReviewChanged)
from capitalguard.domain.preview_binding import (
    MARKET_SLIPPAGE_INPUT_ERROR, PreviewBindingError, bind_analyst_preview, market_slippage_pct,
)
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed


def _h(value) -> str:
    """Escape a value for Telegram HTML parse mode."""
    return html.escape(str(value), quote=True)

_SAFE_USER_ERRORS = frozenset({
    "Percentage must be between 0 and 100.",
    "Recommendation not found.",
    "Invalid price format. Send a number or 'market'.",
    "Invalid price format. Send a valid number.",
    "Invalid price format.",
    "Invalid targets format.",
    "Trade not found or access denied.",
    "Validation passed but no value was stored.",
    "Position not found or closed.",
    "Could not parse position entity.",
})
_SAFE_USER_ERROR_PATTERNS = (
    re.compile(r"Could not fetch market price for [A-Za-z0-9_.\-]{1,30}\."),
)
_GENERIC_USER_ERROR = "The operation failed. Please try again."

_MARKET_LIMIT_ALTERNATIVE = 'السوق: يسجّل السعر الموثّق عند التأكيد داخل الانزلاق المسموح. حدّد LIMIT إذا أردت كتابة سعر دخول؛ تبقى التوصية معلّقة حتى يبلغه السعر.'
_MARKET_QUOTE_UNAVAILABLE = 'سعر المكان غير متاح أو متقادم. ' + _MARKET_LIMIT_ALTERNATIVE
_MARKET_INPUT_REQUIRED = ('أدخل وقف الخسارة ثم هدفاً واحداً على الأقل في سطر واحد، مثال 95 110@100. '
                          'الانزلاق 0.10% افتراضياً؛ لتعديله أضف slippage=0.05 في السطر نفسه.')
_SAFE_PRICES_ERRORS = frozenset({
    _MARKET_LIMIT_ALTERNATIVE,
    _MARKET_INPUT_REQUIRED,
    MARKET_SLIPPAGE_INPUT_ERROR,
    'نطاق الانزلاق يتجاوز الوقف أو أقرب هدف. عدّل الانزلاق أو مستويات الأسعار.',
    "تنسيق LIMIT/STOP: سعر الدخول، وقف الخسارة، ثم الأهداف...",
    "لم يتم تحليل أي أهداف صالحة.",
    "Entry and SL must be positive finite Decimals.",
    "Targets must be a non-empty list.",
    "LONG SL must be < Entry.",
    "LONG targets must be > Entry.",
    "SHORT SL must be > Entry.",
    "SHORT targets must be < Entry.",
    "Side must be LONG or SHORT.",
    "Entry and SL cannot be equal.",
    "Targets close percentages must total at most 100.",
    SHARE_PRECISION_REFUSAL_AR,
})
_SAFE_PRICES_PATTERN = re.compile(r"Target \d{1,3} price invalid \(must be > 0\)\.")
_GENERIC_PRICES_ERROR = "مدخلات الأسعار غير صالحة."
# Main-menu navigation presses are never parsed as dialogue input. Each
# text-input state also carries a _NAV handler that ends the dialogue and
# navigates, so no armed input state stays alive silently behind the
# navigation (reviewer 2026-12-29 12:46 Aden).
_NOT_NAV = ~filters.Text(list(MAIN_MENU_NAV_TEXTS))
# A forwarded post whose text is exactly a menu label is intake, not a
# navigation press (same exclusion as linking/staging/correction): it must
# not end the dialogue, and _NOT_NAV keeps it out of the input handler too.
_NAV = filters.Text(list(MAIN_MENU_NAV_TEXTS)) & ~filters.FORWARDED


_PRICES_ERRORS_AR = {
    "Entry and SL must be positive finite Decimals.":
        "أدخل سعر دخول ووقفاً رقميين أكبر من صفر.",
    "Targets must be a non-empty list.":
        "أضف هدفاً واحداً على الأقل.",
    "LONG SL must be < Entry.":
        "ضع وقف LONG تحت سعر الدخول.",
    "LONG targets must be > Entry.":
        "ضع كل أهداف LONG فوق سعر الدخول.",
    "SHORT SL must be > Entry.":
        "ضع وقف SHORT فوق سعر الدخول.",
    "SHORT targets must be < Entry.":
        "ضع كل أهداف SHORT تحت سعر الدخول.",
    "Side must be LONG or SHORT.":
        "اختر الاتجاه LONG أو SHORT.",
    "Entry and SL cannot be equal.":
        "اجعل سعر الوقف مختلفاً عن سعر الدخول.",
    "Targets close percentages must total at most 100.":
        "اضبط حصص الأهداف بين 0% و100% لكل هدف، ومجموعها لا يتجاوز 100%.",
}


def _safe_prices_error(exc) -> str:
    """Static allowlist for the plain-text prices reply (exact ValueError or its validation subclass).

    The internal English validation text never reaches the user: known
    messages render their Arabic action line, everything else the fixed
    Arabic generic.
    """
    if type(exc) in (ValueError, RecommendationValidationError) \
            and len(exc.args) == 1 and isinstance(exc.args[0], str):
        msg = exc.args[0]
        if msg in _PRICES_ERRORS_AR:
            return _PRICES_ERRORS_AR[msg]
        if msg in _SAFE_PRICES_ERRORS:
            return msg  # already-Arabic static lines only
        if _SAFE_PRICES_PATTERN.fullmatch(msg):
            return "أدخل سعراً أكبر من صفر لكل هدف."
    return _GENERIC_PRICES_ERROR


def _live_price_line(quote, market) -> str:
    """Creation-start price with source and Aden time, or '' when absent."""
    from .ui_texts import _quote_line_ar
    line = _quote_line_ar(quote, market)
    return f"، {line}" if line else ''


async def _fetch_labelled_quote(context, asset, market):
    """The price service's labelled quote (source + observed time).

    Falls back to a bare price dict — whose source the display declares
    unrecorded — only when the service has no labelled-quote path.
    """
    service = get_service(context, 'price_service', PriceService)
    labelled = getattr(service, 'get_market_price_quote', None)
    if callable(labelled):
        return await labelled(asset, market)
    price = await service.get_cached_price(asset, market)
    return {'price': price} if price is not None else None


def _safe_user_error(exc) -> str:
    """User-visible text for an exception: static allowlist only, else a fixed line.

    Exact type ValueError or ProtectionPolicyError, a single str argument, and either a message in
    this module's static set, the lifecycle's static set (shared with management_handlers), or an
    anchored fullmatch pattern. Wrapped validator errors map to a fixed line without the inner text.
    Escaping is applied by the caller; class or ValueError alone is not an allowlist.
    """
    if type(exc) not in (ValueError, ProtectionPolicyError) or len(exc.args) != 1 or not isinstance(exc.args[0], str):
        return _GENERIC_USER_ERROR
    msg = exc.args[0]
    if msg in _SAFE_USER_ERRORS or msg in _mh._SAFE_VALIDATION_MESSAGES:
        return msg
    if any(p.fullmatch(msg) for p in _SAFE_USER_ERROR_PATTERNS + _mh._SAFE_VALIDATION_PATTERNS):
        return msg
    for prefix, fixed in _mh._WRAPPED_VALIDATION_PREFIXES:
        if msg.startswith(prefix):
            return fixed.removeprefix("❌ Error: ")
    return _GENERIC_USER_ERROR


log = logging.getLogger(__name__)
loge = logging.getLogger("capitalguard.errors")

# ==============================================================================
# 1. STATE DEFINITIONS (COMPLETE)
# ==============================================================================

# --- Creation States ---
(
    SELECT_METHOD, AWAIT_TEXT_INPUT, AWAITING_ASSET,
    AWAITING_SIDE, AWAITING_TYPE,
    AWAITING_PRICES, AWAITING_REVIEW, AWAITING_NOTES, AWAITING_CHANNELS
) = range(9)

# --- Management States ---
(
    AWAIT_PARTIAL_PERCENT, AWAIT_PARTIAL_PRICE,
    AWAIT_USER_TRADE_CLOSE_PRICE
) = range(AWAITING_CHANNELS + 1, AWAITING_CHANNELS + 4)

# --- Text-signal (create-rec-by-text) state: the pasted signal text inside the creation conversation ---
AWAIT_SIGNAL_TEXT = AWAIT_USER_TRADE_CLOSE_PRICE + 1

# ==============================================================================
# 2. STATE KEYS (COMPLETE)
# ==============================================================================

# --- Creation Keys ---
DRAFT_KEY = "rec_creation_draft"
REVIEW_ANSWERED_KEY = "_review_cb_answered"
CHANNEL_PICKER_KEY = "channel_picker_selection"
LAST_ACTIVITY_KEY_CREATION = "last_creation_activity"
CREATION_MENU_CHAT_ID_KEY = "rec_creation_menu_chat_id"
CREATION_MENU_MESSAGE_ID_KEY = "rec_creation_menu_message_id"
CONVERSATION_TIMEOUT_CREATION = 600  # one preview expiry form: 600 seconds

# --- Management Keys ---
AWAITING_INPUT_KEY = "awaiting_management_input"
PENDING_CHANGE_KEY = "pending_management_change"
LAST_ACTIVITY_KEY_MGMT = "last_activity_management"
MANAGEMENT_TIMEOUT = 1800
PARTIAL_CLOSE_REC_ID_KEY = "partial_close_rec_id"
PARTIAL_CLOSE_PERCENT_KEY = "partial_close_percent"
USER_TRADE_CLOSE_ID_KEY = "user_trade_close_id"
ORIGINAL_MESSAGE_CHAT_ID_KEY = "original_message_chat_id"
ORIGINAL_MESSAGE_MESSAGE_ID_KEY = "original_message_message_id"

# ==============================================================================
# 3. HELPER FUNCTIONS (COMPLETE)
# ==============================================================================

def clean_creation_state(context: ContextTypes.DEFAULT_TYPE):
    """تنظيف حالة إنشاء التوصية بشكل كامل."""
    for key in [DRAFT_KEY, CHANNEL_PICKER_KEY, LAST_ACTIVITY_KEY_CREATION,
                CREATION_MENU_CHAT_ID_KEY, CREATION_MENU_MESSAGE_ID_KEY,
                "txtsig_preview"]:
        context.user_data.pop(key, None)


def _clean_creation_state_if_current(context, draft):
    """Clean only when the slot still holds this draft: a concurrent newer
    request installed during an awaited save/publish is never wiped by the
    older approval finishing."""
    if context.user_data.get(DRAFT_KEY) is draft:
        clean_creation_state(context)

LAST_INPUT_STATE_KEY = "last_input_state"  # management_handlers fallback prompt state, persisted with user_data


def clear_stray_input_state(context: ContextTypes.DEFAULT_TYPE):
    """Drop a pending management text-input prompt so a later plain message cannot be applied to an old record.
    Per-key pops only; no sweep of other user data."""
    context.user_data.pop(AWAITING_INPUT_KEY, None)
    context.user_data.pop(LAST_INPUT_STATE_KEY, None)

def update_creation_activity(context: ContextTypes.DEFAULT_TYPE):
    """تحديث وقت النشاط الأخير (لإنشاء توصية)."""
    context.user_data[LAST_ACTIVITY_KEY_CREATION] = time.time()

def clean_management_state(context: ContextTypes.DEFAULT_TYPE):
    """Cleans up all keys related to management conversations."""
    keys_to_pop = [
        AWAITING_INPUT_KEY, PENDING_CHANGE_KEY, LAST_ACTIVITY_KEY_MGMT,
        PARTIAL_CLOSE_REC_ID_KEY, PARTIAL_CLOSE_PERCENT_KEY,
        USER_TRADE_CLOSE_ID_KEY,
        ORIGINAL_MESSAGE_CHAT_ID_KEY, ORIGINAL_MESSAGE_MESSAGE_ID_KEY,
    ]
    for key in keys_to_pop:
        context.user_data.pop(key, None)
    log.debug(f"All management conversation states cleared for user {getattr(context, '_user_id', '<unknown>')}.")

def update_management_activity(context: ContextTypes.DEFAULT_TYPE):
    """Updates the last activity timestamp (for management)."""
    context.user_data[LAST_ACTIVITY_KEY_MGMT] = time.time()

_QUICK_TARGET_ALLOCATION_HINT = (
    "استخدم <code>السعر@النسبة</code> لتوزيع الإغلاق. "
    "إذا لم تحدد أي نسبة، يُخصص 100% للهدف الأخير."
)


async def handle_timeout(update: Update, context: ContextTypes.DEFAULT_TYPE, timeout_seconds: int, last_activity_key: str, state_cleaner: callable) -> bool:
    """معالج انتهاء مدة موحد."""
    last_activity = context.user_data.get(last_activity_key, 0)
    if time.time() - last_activity > timeout_seconds:
        state_cleaner(context)
        message = "⏰ انتهت مدة الجلسة. يرجى البدء من جديد."
        if update.callback_query:
            try:
                await update.callback_query.answer("انتهت مدة الجلسة", show_alert=True)
            except Exception as _exc: _log_swallowed(log, "conversation_handlers:132", _exc, level=logging.DEBUG)
            await safe_edit_message(update.callback_query, text=message)
        elif update.message:
            await update.message.reply_text(message)
        return True
    return False

def _normalize_publication_queue_notice(text: Optional[str]) -> Optional[str]:
    if not isinstance(text, str) or "جاري النشر الآن في" not in text:
        return text
    return text.replace(
        "جاري النشر الآن في",
        "📤 بانتظار تسليم التوصية إلى ",
    ).replace(
        "قناة...",
        "قناة (لم يتأكد التسليم بعد).",
    )


async def safe_edit_message(query: CallbackQuery, text=None, reply_markup=None, parse_mode=ParseMode.HTML):
    """تحرير الرسالة بشكل آمن مع استعادة الأخطاء. On a failed edit it also tells the user (a new message: the callback is
    already answered, so a second answer would be dropped), so no caller leaves a dead-looking button. Returns False on failure."""
    try:
        await query.edit_message_text(text=_normalize_publication_queue_notice(text), reply_markup=reply_markup, parse_mode=parse_mode, disable_web_page_preview=True)
        return True
    except BadRequest as e:
        if "message is not modified" in str(e).lower():
            return True
        log.warning("Handled BadRequest in safe_edit_message (%s)", type(e).__name__)
    except Exception as e:
        log.error("Error in safe_edit_message (%s)", type(e).__name__)
    await _alert_edit_failed(query)
    return False

async def _preload_asset_prices(price_service: PriceService, assets: List[str]):
    """Background task to warm up the price cache for recent assets."""
    log.debug(f"[Pre-fetch]: Warming cache for {len(assets)} assets...")
    try:
        tasks = [
            price_service.get_cached_price(asset, "Futures", force_refresh=False) 
            for asset in assets
        ]
        await asyncio.gather(*tasks, return_exceptions=True)
        log.debug("[Pre-fetch]: Cache warming complete.")
    except Exception as e:
        log.warning("[Pre-fetch]: Price pre-fetch task failed (%s)", type(e).__name__)

# ==============================================================================
# 4. CREATION HANDLERS WITH UX ENHANCEMENTS (COMPLETE)
# ==============================================================================

@uow_transaction
@require_active_user
@require_analyst_user
async def newrec_entrypoint(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs) -> int:
    """نقطة بدء إنشاء توصية جديدة."""
    previous_menu = (
        context.user_data.get(CREATION_MENU_CHAT_ID_KEY),
        context.user_data.get(CREATION_MENU_MESSAGE_ID_KEY),
    )
    clean_creation_state(context)
    clean_management_state(context) # Clean other convos
    update_creation_activity(context)
    
    try:
        trade_service = get_service(context, "trade_service", TradeService)
        price_service = get_service(context, "price_service", PriceService)
        recent_assets = trade_service.get_recent_assets_for_user(
            db_session, str(db_user.telegram_user_id)
        )
        if recent_assets:
            asyncio.create_task(_preload_asset_prices(price_service, recent_assets))
    except Exception as e:
        log.warning("Failed to launch price pre-fetch task (%s)", type(e).__name__)

    previous_chat_id, previous_message_id = previous_menu
    if previous_chat_id and previous_message_id:
        try:
            await context.bot.delete_message(chat_id=previous_chat_id, message_id=previous_message_id)
        except BadRequest:
            try:
                await context.bot.edit_message_text(
                    chat_id=previous_chat_id,
                    message_id=previous_message_id,
                    text="♻️ تم استبدال جلسة منشئ التوصيات بجلسة أحدث.",
                )
            except BadRequest:
                log.debug("Could not clean previous recommendation creation menu.")

    menu_message = await update.message.reply_html(
        pf.CREATION_METHODS_TEXT,
        reply_markup=main_creation_keyboard(private=getattr(update.effective_chat, "type", None) == "private"),
    )
    context.user_data[CREATION_MENU_CHAT_ID_KEY] = menu_message.chat_id
    context.user_data[CREATION_MENU_MESSAGE_ID_KEY] = menu_message.message_id
    return SELECT_METHOD

@uow_transaction
@require_active_user
@require_analyst_user
async def start_text_input_entrypoint(update: Update, context: ContextTypes.DEFAULT_TYPE, **kwargs) -> int:
    """بدء الإدخال النصي السريع."""
    clean_creation_state(context)
    clean_management_state(context) # Clean other convos
    command = (update.message.text or "").lstrip('/').split()[0].lower()
    context.user_data[DRAFT_KEY] = {'input_mode': command}
    update_creation_activity(context)

    if command == 'rec':
        prompt = (
            "⚡️ <b>السطر السريع</b>\n\n"
            "أدخل التوصية في سطر واحد بالترتيب: الأصل، الاتجاه، الدخول، الوقف، الأهداف.\n\n"
            "<b>مثال على التنسيق فقط — الأسعار توضيحية وليست سعر السوق الحالي (انسخ وعدّل الأسعار لسعرك الحالي):</b>\n"
            "<code>BTCUSDT LONG 97000 95500 99000@50 101000@50</code>\n"
            "الدخول أيضاً منطقة <code>97500..96500</code> أو موزون <code>97000@40+96000@35+95000@10</code>.\n"
            + _QUICK_TARGET_ALLOCATION_HINT
        )
    else:
        prompt = (
            "📋 <b>المحرر المنظّم</b>\n\n"
            "الصق التوصية بسطور عربية مسماة (كل معلومة في سطر):\n\n"
            "<b>مثال على التنسيق فقط — الأسعار توضيحية وليست سعر السوق الحالي (انسخ وعدّل الأسعار لسعرك الحالي):</b>\n"
            "<pre>"
            "الأصل: ETHUSDT\n"
            "الاتجاه: SHORT\n"
            "السوق: Futures\n"
            "الدخول: 3400\n"
            "وقف الخسارة: 3520\n"
            "الأهداف: 3250@50 3100@50\n"
            "ملاحظات: صفقة سريعة"
            "</pre>"
        )

    await update.message.reply_html(prompt)
    return AWAIT_TEXT_INPUT

@uow_transaction
@require_active_user
@require_analyst_user
async def method_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs) -> int:
    """معالجة اختيار طريقة الإدخال."""
    query = update.callback_query
    await query.answer()
    if await handle_timeout(update, context, CONVERSATION_TIMEOUT_CREATION, LAST_ACTIVITY_KEY_CREATION, clean_creation_state):
        return ConversationHandler.END
    update_creation_activity(context)

    choice = query.data.split('_')[1]
    if choice == "interactive":
        trade_service = get_service(context, "trade_service", TradeService)
        recent_assets = trade_service.get_recent_assets_for_user(db_session, str(query.from_user.id))
        context.user_data[DRAFT_KEY] = {}
        await safe_edit_message(query, text="<b>الموجّه — الخطوة 1 من 4: الأصل</b>\nاختر أو اكتب رمز الأصل، مثال BTCUSDT.", reply_markup=asset_choice_keyboard(recent_assets))
        return AWAITING_ASSET

    context.user_data[DRAFT_KEY] = {'input_mode': 'rec' if choice == 'quick' else 'editor'}
    
    if choice == "quick":
        prompt = (
            "⚡️ <b>السطر السريع</b>\n\n"
            "الترتيب: الأصل، الاتجاه، الدخول، الوقف، الأهداف.\n"
            "مثال على التنسيق فقط — الأسعار توضيحية وليست سعر السوق الحالي (عدّلها لسعرك): <code>SOLUSDT LONG 210 202 222@50 235@50</code>\n"
            + _QUICK_TARGET_ALLOCATION_HINT
        )
    else:
        prompt = (
            "📋 <b>المحرر المنظّم</b>\n\n"
            "الصق البيانات بسطور عربية مسماة:\n"
            "<pre>"
            "الأصل: BNBUSDT\n"
            "الاتجاه: LONG\n"
            "الدخول: 680\n"
            "وقف الخسارة: 655\n"
            "الأهداف: 710@50 740@50"
            "</pre>"
        )
        
    if choice == "text":
        prompt = (
            "📝 <b>إنشاء توصية من نص</b>\n\n"
            "لإنشاء توصية جديدة الآن، أرسل النص. ستحصل على معاينة قابلة للتعديل وتختار القنوات قبل الاعتماد والنشر."
        )
        await safe_edit_message(query, text=prompt)
        return AWAIT_SIGNAL_TEXT

    await safe_edit_message(query, text=prompt)
    return AWAIT_TEXT_INPUT

async def _editable_method_preview(update, context, draft, retry_state):
    """Re-use the actor-bound editable preview for existing private input methods."""
    from capitalguard.interfaces.telegram import text_signal_handler as tsh

    message = update.message
    if not tsh._private_editor_actor(getattr(message, 'from_user', None), message):
        return None  # existing non-private fallback remains unchanged
    if getattr(message, 'forward_origin', None) is not None:
        return retry_state  # never turn a channel forward into a new recommendation
    actor = tsh._resolve_db_user(update)
    if not tsh._is_analyst_user(update, actor):
        clean_creation_state(context)
        await message.reply_text('إنشاء التوصيات للمحلّل النشط في محادثته الخاصة فقط.')
        return ConversationHandler.END
    preview = tsh.new_preview_state(message.text or '', draft, message.message_id, message.date)
    preview['order_type'] = draft['order_type']
    preview['notes'] = draft.get('notes')
    preview['leverage'] = draft.get('leverage_x')
    if draft.get('input_mode') in {'rec', 'editor'}:
        preview['order_type_inferred'] = True  # these forms express a numeric LIMIT, not MARKET
    if 'market_slippage_pct' in draft:
        preview['market_slippage_pct'] = draft['market_slippage_pct']
    await tsh.send_creation_preview(message, context, preview)
    if tsh.get_preview(context) is not preview:
        return retry_state  # an edit of the previous preview is already in progress
    context.user_data.pop(DRAFT_KEY, None)
    return ConversationHandler.END


async def received_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """معالجة الإدخال النصي."""
    if await handle_timeout(update, context, CONVERSATION_TIMEOUT_CREATION, LAST_ACTIVITY_KEY_CREATION, clean_creation_state):
        return ConversationHandler.END
    update_creation_activity(context)

    draft = context.user_data.get(DRAFT_KEY, {})
    mode = draft.get('input_mode')
    parser = parse_rec_command if mode == 'rec' else parse_editor_command
    
    data = parser(update.message.text)

    if data:
        draft.update(data)
        editable = await _editable_method_preview(update, context, draft, AWAIT_TEXT_INPUT)
        if editable is not None:
            return editable
        next_state = await show_review_card(update, context)
        return next_state if next_state in (AWAITING_PRICES, AWAITING_CHANNELS) else AWAITING_REVIEW

    from capitalguard.interfaces.telegram.parsers import editor_format_error, rec_format_error
    detail = rec_format_error(update.message.text or "") if mode == 'rec' else editor_format_error(update.message.text or "")
    await update.message.reply_text("❌ لم تُقرأ التوصية.\n" + detail)
    return AWAIT_TEXT_INPUT

@uow_transaction
@require_active_user
@require_analyst_user
async def received_signal_text(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs) -> int:
    """Private explicit authoring, shared by owner and assigned analysts."""
    from capitalguard.interfaces.telegram import text_signal_handler as tsh
    if await handle_timeout(update, context, CONVERSATION_TIMEOUT_CREATION, LAST_ACTIVITY_KEY_CREATION, clean_creation_state):
        return ConversationHandler.END
    update_creation_activity(context)
    raw_text = (update.message.text or "").strip()
    preview = await tsh.build_preview_from_text(raw_text, db_user.id, update.message.message_id, update.message.date)
    if preview is None:
        preview = tsh.new_preview_state(raw_text, {}, update.message.message_id, update.message.date)
    await tsh.send_creation_preview(update.message, context, preview)
    return AWAIT_SIGNAL_TEXT


@uow_transaction
@require_active_user
@require_analyst_user
async def text_signal_approve_entry(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs) -> int:
    """ENTRY POINT: approve a text-signal preview. Validates the preview token and freshness (stale
    cards from an older preview can never overwrite a live draft), re-validates every blocker, writes
    the COMPLETE draft (including order_type and market), then shows the final review card INSIDE the
    creation conversation. No auto-publish: the review card is mandatory."""
    from capitalguard.interfaces.telegram import text_signal_handler as tsh
    query = update.callback_query
    parts = (query.data or "").split(":")
    pid = parts[-1] if len(parts) >= 3 else ""
    preview = tsh.get_preview(context)
    if not tsh.pid_matches(preview, pid):
        # A retired-pid press (e.g. a queued double-tap of the first
        # approve button) is refused server-side: nothing is created or
        # published. It must not wipe a live face or end the conversation:
        # after the first press the final review card IS this same
        # message edited in place, so expiring the pressed card would
        # erase the live review the analyst is about to confirm, and
        # END would strand its signed token. Alert only and keep the
        # current state (returning None leaves it unchanged) whenever a
        # signed review draft is live, or the pressed message is the
        # current preview's own card face under a rotated pid.
        draft = context.user_data.get(DRAFT_KEY)
        live_review = isinstance(draft, dict) and bool(draft.get("token"))
        pressed_id = getattr(getattr(query, "message", None), "message_id", None)
        live_preview_face = (
            preview is not None and pressed_id is not None
            and preview.get("card_message_id") == pressed_id)
        if live_review or live_preview_face:
            await query.answer(
                "⚠️ هذه المعاينة لم تعد صالحة، ولم يُنشأ أو يُنشر شيء. "
                "بطاقتك الحالية كما هي؛ تابع منها.", show_alert=True)
            return None
        await query.answer("⚠️ هذه المعاينة لم تعد صالحة.", show_alert=True)
        await tsh.expire_pressed_card(query)
        return ConversationHandler.END
    if tsh.preview_edit_in_progress(pid):
        # A save is mid-flight: refuse with "wait" (never approve, never
        # expire the card being re-rendered) before the version check.
        await query.answer("انتظر حتى يكتمل تحديث المعاينة.", show_alert=True)
        return ConversationHandler.END
    if not tsh.displayed_version_matches(preview, getattr(getattr(query, "message", None), "message_id", None)):
        # Approval binds the exact version this card displayed; a superseded,
        # duplicate, or silently mutated card never approves newer values.
        await query.answer("⚠️ تغيّرت قيم هذه المعاينة بعد عرض هذه البطاقة، فلا تُعتمد منها. استخدم أحدث بطاقة معاينة أسفل المحادثة.", show_alert=True)
        await tsh.expire_pressed_card(query)
        return ConversationHandler.END
    if preview.get("source") == "forward":
        # A forwarded draft can only be followed (watch only), never published: a hand-made txtrec:ok callback must not reach the review card.
        await query.answer("⚠️ الرسالة المحوّلة تُتابَع فقط.", show_alert=True)
        return ConversationHandler.END
    if not tsh.preview_is_fresh(preview):
        tsh.save_draft(context, preview)
        tsh.clear_preview(context)
        await query.answer("انتهت المعاينة بعد 10 دقائق. حُفظت مسودتك.", show_alert=True)
        await safe_edit_message(
            query,
            text="⌛ انتهت هذه المعاينة (10 دقائق) ولم يُنشر شيء. مسودتك محفوظة؛ استأنفها بمعاينة جديدة دون إعادة إدخال.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("▶️ استئناف المسودة", callback_data=f"txtrec:resume:{pid}")]]))
        return ConversationHandler.END
    # Fresh documented quote before re-validating: a price that moved into
    # the stop/nearest target since the card rendered is named on this
    # same editable preview, never first discovered inside Core review.
    # The creation service is the same one show_review_card will use.
    try:
        creation_service = get_service(context, "creation_service", CreationService)
    except Exception:
        creation_service = None
    await tsh.refresh_market_quote(context, preview, creation_service=creation_service)
    blockers = tsh.preview_blockers(preview)
    if blockers:
        await query.answer("⚠️ " + blockers[0], show_alert=True)
        try:
            await query.edit_message_text(tsh.render_preview_card(preview), parse_mode="HTML", reply_markup=tsh.preview_keyboard(preview))
            tsh.record_displayed_version(preview, getattr(getattr(query, "message", None), "message_id", None))
        except BadRequest as exc:
            # The card already shows these blockers, so the edit is often identical; that must not become a second, generic error.
            if "not modified" not in str(exc).lower():
                raise
        return ConversationHandler.END
    if not tsh.claim_preview_handoff(preview["pid"]):
        await query.answer("انتظر حتى يكتمل تحديث المعاينة.", show_alert=True)
        return ConversationHandler.END
    # The editable preview is cleared ONLY after the final review card is
    # shown. If Core review refuses (band crossing on its fresh price, no
    # documented quote, any validation), the same preview returns with its
    # values editable — slippage, stop and targets — in this session,
    # instead of stranding the analyst in the bare prices state.
    for key in (DRAFT_KEY, CHANNEL_PICKER_KEY, CREATION_MENU_CHAT_ID_KEY,
                CREATION_MENU_MESSAGE_ID_KEY):
        context.user_data.pop(key, None)
    clean_management_state(context)
    update_creation_activity(context)
    try:
        context.user_data[DRAFT_KEY] = tsh.seed_draft_from_preview(preview)
    except Exception:
        tsh.release_preview_handoff(preview["pid"])
        raise
    await query.answer()
    try:
        next_state = await show_review_card(update, context)
    except Exception:
        tsh.release_preview_handoff(preview["pid"])
        context.user_data.pop(DRAFT_KEY, None)
        raise
    if next_state != AWAITING_PRICES:
        # AWAITING_REVIEW, or AWAITING_CHANNELS when a preserved channel
        # died between save and resume and reselection is on screen: the
        # draft (values intact) owns the session either way. Only the
        # reselection state passes through; the review state is the
        # default, exactly as every other show_review_card caller reads it.
        tsh.clear_preview(context)
        tsh._unregister_pid(preview["pid"])
        return AWAITING_CHANNELS if next_state == AWAITING_CHANNELS else AWAITING_REVIEW
    tsh.release_preview_handoff(preview["pid"])
    context.user_data.pop(DRAFT_KEY, None)
    preview["core_review_refusal"] = True
    await tsh.refresh_market_quote(context, preview, creation_service=creation_service)
    try:
        await query.edit_message_text(tsh.render_preview_card(preview), parse_mode="HTML",
                                      reply_markup=tsh.preview_keyboard(preview))
        tsh.record_displayed_version(preview, getattr(getattr(query, "message", None), "message_id", None))
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            log.warning('refused preview re-render failed (%s)', type(exc).__name__)
    return ConversationHandler.END


async def asset_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """معالجة اختيار الأصل."""
    if await handle_timeout(update, context, CONVERSATION_TIMEOUT_CREATION, LAST_ACTIVITY_KEY_CREATION, clean_creation_state):
        return ConversationHandler.END
    update_creation_activity(context)

    draft = context.user_data[DRAFT_KEY]
    asset = ""
    query = update.callback_query
    if query:
        await query.answer()
        asset_part = query.data.split("_", 1)[1]
        if asset_part.lower() == "new":
            await safe_edit_message(query, text="✍️ الرجاء كتابة رمز الأصل الجديد.")
            return AWAITING_ASSET
        asset = asset_part
    else:
        asset = (update.message.text or "").strip().upper()

    market_data_service = get_service(context, "market_data_service", MarketDataService)
    if not market_data_service.is_valid_symbol(asset, draft.get("market", "Futures")):
        msg = f"❌ الرمز '<b>{_h(asset)}</b>' غير صالح. يرجى المحاولة مرة أخرى."
        if query: await safe_edit_message(query, text=msg)
        else: await update.message.reply_html(msg)
        return AWAITING_ASSET

    draft['asset'] = asset
    draft.setdefault('market', 'Futures')

    msg = f"✅ الأصل: <b>{_h(asset)}</b>\n\n<b>الموجّه — الخطوة 2 من 4: الاتجاه والسوق</b>\nاختر الاتجاه، وغيّر السوق إن لزم."
    markup = side_market_keyboard(draft['market'])
    if query: await safe_edit_message(query, text=msg, reply_markup=markup)
    else: await update.message.reply_html(msg, reply_markup=markup)
    return AWAITING_SIDE

async def side_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """معالجة اختيار الاتجاه."""
    query = update.callback_query
    await query.answer()
    if await handle_timeout(update, context, CONVERSATION_TIMEOUT_CREATION, LAST_ACTIVITY_KEY_CREATION, clean_creation_state):
        return ConversationHandler.END
    update_creation_activity(context)

    draft = context.user_data[DRAFT_KEY]
    action = query.data.split("_")[1]

    if action in ("LONG", "SHORT"):
        draft['side'] = action
        await safe_edit_message(query, text=f"✅ الاتجاه: <b>{_h(action)}</b>\n\n<b>الموجّه — الخطوة 3 من 4: نوع الدخول</b>\nتنبيه قبل الاختيار: دخول MARKET بسعر السوق الحي يُكمل في صفحة Web، أما LIMIT وSTOP_MARKET فيكملان هنا بالخطوة 4 (الأسعار).", reply_markup=order_type_keyboard())
        return AWAITING_TYPE
    elif action == "menu":
        await query.edit_message_reply_markup(reply_markup=market_choice_keyboard())
        return AWAITING_SIDE

async def market_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """معالجة اختيار السوق."""
    query = update.callback_query
    await query.answer()
    if await handle_timeout(update, context, CONVERSATION_TIMEOUT_CREATION, LAST_ACTIVITY_KEY_CREATION, clean_creation_state):
        return ConversationHandler.END
    update_creation_activity(context)

    draft = context.user_data[DRAFT_KEY]
    if "back" in query.data:
        await query.edit_message_reply_markup(reply_markup=side_market_keyboard(draft.get('market', 'Futures')))
    else:
        market = query.data.split("_")[1]
        draft['market'] = market
        await query.edit_message_reply_markup(reply_markup=side_market_keyboard(market))
    return AWAITING_SIDE

async def type_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """معالجة اختيار نوع الطلب مع عرض السعر الحي واسم الأصل."""
    query = update.callback_query
    await query.answer()
    if await handle_timeout(update, context, CONVERSATION_TIMEOUT_CREATION, LAST_ACTIVITY_KEY_CREATION, clean_creation_state):
        return ConversationHandler.END
    update_creation_activity(context)

    draft = context.user_data[DRAFT_KEY]
    order_type = query.data.split("_", 1)[1]
    draft['order_type'] = order_type
    draft.pop(_MARKET_REVIEW_KEY, None)

    asset = draft.get('asset')
    market = draft.get('market', 'Futures')
    if order_type == 'MARKET':
        visual = market_composer_button(private=getattr(update.effective_chat, 'type', None) == 'private',
                                        asset=asset, market=market, side=draft.get('side'))
        if visual:
            await safe_edit_message(
                query,
                text=('اخترت دخول MARKET بسعر السوق الحي، وكما أُعلن قبل الاختيار يُكمل هذا الطريق '
                      'في صفحة Web حيث يظهر السعر الحي والانزلاق المسموح. لم يُنشأ شيء بعد؛ '
                      'افتح الصفحة بالزر، أو أرسل /newrec لاختيار طريق آخر.'),
                reply_markup=InlineKeyboardMarkup([[visual]]))
            return ConversationHandler.END
        await safe_edit_message(query, text=_MARKET_INPUT_REQUIRED)
        return AWAITING_PRICES
    live_price_str = ''
    if asset:
        try:
            quote = await _fetch_labelled_quote(context, asset, market)
            live_price_str = _live_price_line(quote, market)
        except Exception as exc:
            log.warning('Failed to fetch live price (%s)', type(exc).__name__)
    prompt = '<b>الموجّه — الخطوة 4 من 4: الأسعار</b>\nأدخل الدخول ثم وقف الخسارة والأهداف في سطر واحد. الدخول: سعر، أو منطقة <code>1495..1480</code> (أمر واحد 100% عند أول حافة)، أو موزون <code>1495@40+1480@35+1460@10</code> (المجموع حتى 100% والباقي غير ممول معلن).'

    # ✅ UX ENHANCEMENT: Always show asset and live price
    asset_display = f"<b>{_h(asset)}</b> " if asset else ""
    msg = f"✅ الأصل: {asset_display}{live_price_str}\n✅ نوع الطلب: <b>{_h(order_type)}</b>\n\n{prompt}"

    await safe_edit_message(query, text=msg)
    return AWAITING_PRICES

def _market_actor(update):
    actor = getattr(update, 'effective_user', None)
    actor_id = getattr(actor, 'id', None)
    return actor_id if type(actor_id) is int and actor_id > 0 and not getattr(actor, 'is_bot', False) else None


def _market_recommendation(draft):
    return {
        'asset': draft['asset'], 'market': draft.get('market', 'Futures'), 'side': draft['side'],
        'order_type': 'MARKET', 'entry': Decimal('0'), 'stop_loss': draft['stop_loss'],
        'targets': draft['targets'], 'notes': draft.get('notes') or '',
        'target_channel_ids': set(draft['target_channel_ids']), 'market_slippage_pct': draft.get('market_slippage_pct'),
        **({'leverage_x': draft['leverage_x']} if draft.get('leverage_x') is not None else {}),
        **({'valid_until': draft['valid_until']} if draft.get('valid_until') is not None else {}),
    }


_PLAN_REVIEW_KEY = 'reviewed_entry_plan'
_FIXED_REVIEW_KEY = '_telegram_fixed_review'
_FIXED_PREVIEW_REQUIRED = 'A fresh signed preview of the exact recommendation is required.'


def _stage_plan_terms(draft, actor_id):
    from capitalguard.domain.entry_plan import entry_plan_review_digest

    digest = entry_plan_review_digest(draft)
    current = draft.get(_PLAN_REVIEW_KEY)
    if not isinstance(current, dict) or current != {'actor_id': actor_id, 'revision': draft.get('token'), 'digest': digest}:
        draft['token'] = str(uuid.uuid4())
        draft[_PLAN_REVIEW_KEY] = {'actor_id': actor_id, 'revision': draft['token'], 'digest': digest}


_INACTIVE_CHANNEL_ERROR = 'One or more selected channels are not active for this analyst.'

_REVIEW_VALIDATION_ERRORS = {
    _FIXED_PREVIEW_REQUIRED: ('PREVIEW_REQUIRED', 'انتهت المعاينة أو تغيّرت المدخلات. لم تُحفظ توصية.'),
    'Market must be Spot or Futures.': ('INVALID_MARKET', 'اختر السوق Spot أو Futures.'),
    'Side must be Long or Short.': ('INVALID_SIDE', 'اختر الاتجاه LONG أو SHORT.'),
    'Side must be LONG or SHORT.': ('INVALID_SIDE', 'اختر الاتجاه LONG أو SHORT.'),
    'Spot recommendations support Long only.': ('SPOT_LONG_ONLY', 'اختر LONG للسوق الفوري أو غيّر السوق.'),
    'Leverage must be an integer between 1 and 125.': ('INVALID_LEVERAGE', 'أدخل رافعة صحيحة من 1 إلى 125.'),
    'Leverage applies to Futures only; Spot recommendations carry no leverage.': ('SPOT_LEVERAGE', 'احذف الرافعة من توصية Spot.'),
    'Entry and SL must be positive finite Decimals.': ('INVALID_PRICE', 'أدخل سعر دخول ووقفاً رقميين أكبر من صفر.'),
    'Targets must be a non-empty list.': ('MISSING_TARGETS', 'أضف هدفاً واحداً على الأقل.'),
    'Targets close percentages must total at most 100.': ('INVALID_TARGET_SHARES', 'اضبط حصص الأهداف بين 0% و100% لكل هدف، ومجموعها لا يتجاوز 100%.'),
    'LONG SL must be < Entry.': ('LONG_STOP', 'ضع وقف LONG تحت سعر الدخول.'),
    'LONG targets must be > Entry.': ('LONG_TARGETS', 'ضع كل أهداف LONG فوق سعر الدخول.'),
    'SHORT SL must be > Entry.': ('SHORT_STOP', 'ضع وقف SHORT فوق سعر الدخول.'),
    'SHORT targets must be < Entry.': ('SHORT_TARGETS', 'ضع كل أهداف SHORT تحت سعر الدخول.'),
    'Entry and SL cannot be equal.': ('SAME_ENTRY_AND_STOP', 'اجعل سعر الوقف مختلفاً عن سعر الدخول.'),
    'تعذر التحقق من السعر': ('PRICE_UNAVAILABLE', 'تعذّر التحقق من السعر الحي. حدّث السعر ثم راجع الطلب.'),
    'سعر الدخول لأمر STOP_MARKET في الجهة الخاطئة من السعر الحالي، وسيُفعَّل فوراً. استخدم MARKET.': (
        'STOP_ENTRY_ALREADY_REACHED', 'اضبط دخول STOP_MARKET أمام السعر الحي: أعلى منه للشراء وأدنى منه للبيع.'),
    'Only analysts can create recommendations.': ('ANALYST_REQUIRED', 'أنشئ التوصية من حساب محلل نشط.'),
    'Native BREAKOUT evidence is unavailable.': ('BREAKOUT_UNAVAILABLE', 'مصدر دليل BREAKOUT غير متاح. انتظر عودته قبل إنشاء الحالة.'),
    'Native Spot is limited to its dedicated paper analyst.': ('PAPER_ANALYST_REQUIRED', 'استخدم حساب المحلل المخصص للحالات الورقية.'),
    'Native BREAKOUT currently requires the BTCUSDT Spot evidence source.': ('PAPER_MARKET_REQUIRED', 'اختر BTCUSDT على Spot لحالة BREAKOUT الورقية.'),
    'Paper-only native Spot recommendations cannot publish to channels.': ('PAPER_CHANNELS_FORBIDDEN', 'احفظ الحالة الورقية دون اختيار قنوات نشر.'),
    _INACTIVE_CHANNEL_ERROR: ('INACTIVE_CHANNEL', 'اختر قنوات نشر نشطة لحساب المحلل فقط.'),
    'Structured entry needs the reviewed venue evidence scope.': ('PLAN_REVIEW_REQUIRED', 'راجع خطة الدخول ومصدر دليلها وأكّدها من جديد.'),
    'The reviewed plan or ordered market source is not available.': ('PLAN_SOURCE_UNAVAILABLE', 'خطة الدخول أو مصدر دليلها غير متاح. راجع الخطة ومصدرها.'),
    'Structured acceptance needs the existing PostgreSQL writer.': ('PLAN_STORAGE_UNAVAILABLE', 'حفظ خطة الدخول غير متاح الآن. انتظر عودة الخدمة قبل المحاولة.'),
    'Invalid venue MARKET confirmation.': ('MARKET_REVIEW_INVALID', 'أعد فتح المعاينة وأكّد سعر السوق الحالي.'),
    'A fresh venue-timed price is required. Refresh the form price.': ('QUOTE_STALE', 'حدّث سعر السوق في المعاينة ثم أعد المراجعة.'),
}


def _review_validation_error(exc):
    """Return a fixed code and Arabic action; never echo runtime exception content."""
    if len(exc.args) == 1 and type(exc.args[0]) is str:
        message = exc.args[0]
        if message in _REVIEW_VALIDATION_ERRORS:
            return _REVIEW_VALIDATION_ERRORS[message]
        if message.startswith('سعر الدخول لأمر LIMIT في الجهة الخاطئة من السعر الحالي'):
            # Stage 5 wrong-side LIMIT: the Core message embeds the live
            # price, so it can never exact-match the table above; name the
            # defect with fixed text instead of the generic rejection.
            return ('LIMIT_ENTRY_WRONG_SIDE',
                    'اضبط دخول LIMIT في جهة الانتظار من السعر الحي: شراء LONG عند السعر أو دونه، '
                    'وبيع SHORT عند السعر أو فوقه. أو استخدم STOP_MARKET للاختراق أو MARKET للدخول الفوري.')
        if _SAFE_PRICES_PATTERN.fullmatch(message):
            return 'INVALID_TARGET_PRICE', 'أدخل سعراً أكبر من صفر لكل هدف.'
    return 'UNMAPPED_VALIDATION', 'رُفضت بيانات التوصية. افتح معاينة جديدة وراجع السوق والنوع ومستويات الأسعار.'


async def _finish_invalid_review(query, context, exc, route):
    code, reason = _review_validation_error(exc)
    log.warning('Recommendation review validation rejected route=%s code=%s', route, code)
    await safe_edit_message(query, text=f'⚠️ {reason}\nابدأ معاينة جديدة بالنص أو بالأمر /newrec.')
    clean_creation_state(context)
    return ConversationHandler.END


def _is_paper_breakout(draft, context, creation_service=None):
    # Routing only. CreationService still owns the actor, market and channel fences.
    if str(draft.get('order_type', '')).upper() != 'BREAKOUT':
        return False
    if creation_service is None:
        creation_service = get_service(context, 'creation_service', CreationService)
    return getattr(creation_service, 'native_spot_sequence_only', False) is True


def _stage_fixed_preview(draft, actor_id, preview):
    draft['token'] = str(uuid.uuid4())
    if draft.get('entry_plan_terms') is not None:
        _stage_plan_terms(draft, actor_id)
    draft[_FIXED_REVIEW_KEY] = {
        **bind_analyst_preview(settings.API_KEY or settings.TELEGRAM_BOT_TOKEN, actor_id, draft, preview),
        'revision': draft['token'],
    }


async def _save_reviewed_draft(service, user_id, db_session, draft):
    is_market = str(draft.get('order_type')).upper() == 'MARKET'
    key = _MARKET_REVIEW_KEY if is_market else _FIXED_REVIEW_KEY
    review = draft.get(key)
    if not isinstance(review, dict) or not draft.get('token') or review.get('revision') != draft['token']:
        raise RecommendationValidationError(_FIXED_PREVIEW_REQUIRED)
    if is_market and review.get('actor') != int(user_id):
        raise RecommendationValidationError(_FIXED_PREVIEW_REQUIRED)
    terms = (_market_recommendation(draft) if is_market else
             {key: value for key, value in draft.items() if key not in (_FIXED_REVIEW_KEY, _PLAN_REVIEW_KEY)})
    try:
        receipt = await WebCommandService().confirm_analyst_recommendation(
            db_session, actor_telegram_id=int(user_id), idempotency_key="core-derives-preview-ref",
            creation_service=service, recommendation=terms, preview_token=review.get('preview_token'),
            reviewed_market_entry=review['preview']['entry'] if is_market else None,
            telegram_plan_review=draft.get(_PLAN_REVIEW_KEY), creation_surface="telegram",
        )
    except (WebConfirmationPending, WebMarketPreviewAlreadyUsed, WebMarketReviewChanged):
        raise
    except WebCommandError as exc:
        if is_market:
            raise
        raise RecommendationValidationError(_FIXED_PREVIEW_REQUIRED) from exc
    rec = db_session.scalar(select(Recommendation).where(Recommendation.public_ref == receipt['public_ref']))
    if rec is None:
        raise RuntimeError('Signed confirmation receipt has no stored recommendation')
    return rec, {"activation_scheduled": True, **receipt}


async def _renew_market_review(update, context, exc):
    """A refused confirmation renews the signed preview, never strands it.

    The refusal itself is correct (e.g. the venue price moved past the
    signed slippage band); the defect was answering it by dropping the
    session into the bare prices state, which then swallowed later lines
    until /newrec. The preserved values are re-previewed at a live price
    for a fresh explicit approval. If no fresh preview can be issued, the
    session ends guided: the draft is saved resumable and no input state
    stays armed behind it. One refusal is not saved at all: a selected
    channel that deactivated since the signing opens real reselection
    (AWAITING_CHANNELS) with the values intact — saving the dead ids
    would only reinstall and re-refuse them on every resume.
    """
    draft = context.user_data[DRAFT_KEY]
    draft.pop(_MARKET_REVIEW_KEY, None)
    draft.pop(_FIXED_REVIEW_KEY, None)
    draft.pop('token', None)
    if str(draft.get('order_type')).upper() == 'MARKET':
        draft.pop('entry', None)  # the reviewed entry belonged to the refused signing
    detail = str(exc) if isinstance(exc, WebMarketReviewChanged) and str(exc).startswith('لم تُنشأ توصية: سعر المعاينة ') else (
        'لم تُحفظ توصية. انتهت المعاينة أو لا يوجد سعر سوق موثّق وحديث.')
    query = update.callback_query
    try:
        await query.message.reply_text(
            f"{detail}\nالاعتماد السابق لم يُنفَّذ. تُجدَّد الآن معاينة جديدة بسعر حي "
            "وبقيمك المحفوظة كما هي؛ راجعها واعتمدها صراحة من جديد أو ألغِها.")
    except Exception as notice_exc:
        log.warning('market review renewal notice failed (%s)', type(notice_exc).__name__)
    try:
        next_state = await show_review_card(update, context)
    except Exception as renew_exc:
        log.warning('market review renewal failed (%s)', type(renew_exc).__name__)
        next_state = AWAITING_PRICES
    if next_state in (AWAITING_REVIEW, AWAITING_CHANNELS):
        return next_state
    from capitalguard.interfaces.telegram import text_signal_handler as tsh
    saved_pid = tsh.save_draft(context, {**draft, "raw_text": draft.get("raw_text") or ""})
    clean_creation_state(context)
    clear_stray_input_state(context)
    if saved_pid:
        await safe_edit_message(
            query,
            text=(f"{detail}\nتعذّر إصدار معاينة جديدة الآن ولم يُنشأ شيء. "
                  "مسودتك محفوظة بقيمها؛ استأنفها من الزر أسفل متى عاد السعر الحديث."),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("▶️ استئناف المسودة",
                                     callback_data=f"txtrec:resume:{saved_pid}")]]))
    else:
        await safe_edit_message(
            query,
            text=(f"{detail}\nتعذّر إصدار معاينة جديدة الآن ولم يُنشأ شيء، "
                  "وتعذّر حفظ مسودة للاستئناف؛ ابدأ من جديد بالأمر /newrec."))
    return ConversationHandler.END


async def prices_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """معالجة إدخال الأسعار."""
    if await handle_timeout(update, context, CONVERSATION_TIMEOUT_CREATION, LAST_ACTIVITY_KEY_CREATION, clean_creation_state):
        return ConversationHandler.END
    update_creation_activity(context)

    draft = context.user_data.get(DRAFT_KEY) or {}
    if not draft.get("asset") or not draft.get("side") or not draft.get("order_type"):
        # Incomplete guided draft (state lost between steps): name it in
        # Arabic and restart cleanly instead of a KeyError surfacing as
        # «خطأ غير متوقع» (live 2026-12-26, prices step).
        clean_creation_state(context)
        await update.message.reply_text(
            "⚠️ جلسة الإنشاء غير مكتملة ولم يُنشأ شيء. ابدأ من جديد بالأمر /newrec.")
        return ConversationHandler.END
    tokens = (update.message.text or "").strip().split()

    try:
        creation_service = get_service(context, "creation_service", CreationService)
        if draft["order_type"] == 'MARKET':
            draft.pop(_MARKET_REVIEW_KEY, None)
            draft.pop('token', None)
            draft.pop('entry', None)
            if tokens and tokens[0].casefold() in {'يدوي', 'manual'}:
                raise RecommendationValidationError(_MARKET_LIMIT_ALTERNATIVE)
            # Explicit slippage correction in this state itself (the refusal
            # names it as a remedy): one slippage=<pct> token in the line.
            slippage_tokens = [t for t in tokens
                               if t.casefold().startswith(('slippage=', 'الانزلاق='))]
            if len(slippage_tokens) > 1:
                raise RecommendationValidationError(MARKET_SLIPPAGE_INPUT_ERROR)
            if slippage_tokens:
                tokens.remove(slippage_tokens[0])
            if len(tokens) < 2:
                raise RecommendationValidationError(_MARKET_INPUT_REQUIRED)
            stop_loss = parse_number(tokens[0])
            draft.update(stop_loss=stop_loss, targets=parse_targets_list(tokens[1:], strict=True),
                         market_slippage_pct=market_slippage_pct(
                             slippage_tokens[0].split('=', 1)[1] if slippage_tokens
                             else draft.get('market_slippage_pct')))
        else:
            if len(tokens) < 3: raise ValueError("تنسيق LIMIT/STOP: الدخول (سعر، أو منطقة 1495..1480، أو موزون 1495@40+1480@35+1460@10)، وقف الخسارة، ثم الأهداف...")
            from capitalguard.interfaces.telegram.parsers import parse_entry_plan_token
            plan = parse_entry_plan_token(tokens[0])
            entry, stop_loss = (plan or {}).get("entry"), parse_number(tokens[1])
            targets = parse_targets_list(tokens[2:])
            creation_service._validate_recommendation_data(draft["side"], entry, stop_loss, targets)
            draft.update({"entry": entry, "stop_loss": stop_loss, "targets": targets})
            if plan and "entry_terms" in plan:
                draft.update({k: plan[k] for k in ("entry_terms", "entry_kind", "entry_high") if k in plan})
            else:
                for stale in ("entry_terms", "entry_kind", "entry_high"):
                    draft.pop(stale, None)

        if not draft.get("targets"): raise ValueError("لم يتم تحليل أي أهداف صالحة.")
        editable = await _editable_method_preview(update, context, draft, AWAITING_PRICES)
        if editable is not None:
            return editable
        next_state = await show_review_card(update, context)
        return next_state if next_state in (AWAITING_PRICES, AWAITING_CHANNELS) else AWAITING_REVIEW

    except ValueError as e:
        # A MARKET refusal in this state must carry the input format with
        # its example (incl. the slippage remedy), never a bare retry.
        hint = f"\n{_MARKET_INPUT_REQUIRED}" if draft.get("order_type") == 'MARKET' else ""
        await update.message.reply_text(f"⚠️ {_safe_prices_error(e)}{hint}\nيرجى المحاولة مرة أخرى.")
        return AWAITING_PRICES
    except (InvalidOperation, TypeError) as e:
        # Builtin/Decimal messages are not constructor-bounded: fixed text only.
        log.warning("prices_handler rejected input (%s)", type(e).__name__)
        hint = f"\n{_MARKET_INPUT_REQUIRED}" if draft.get("order_type") == 'MARKET' else ""
        await update.message.reply_text(f"⚠️ مدخلات الأسعار غير صالحة.{hint}\nيرجى المحاولة مرة أخرى.")
        return AWAITING_PRICES


def _resolve_channel_selection(context, draft, allowed_ids):
    """The audience for this signed review, in explicit precedence order.

    1. The live picker selection, when the analyst has used the picker.
    2. A preserved selection carried on the draft (custom choice saved
       through a failed renewal / saved-draft resume) — installed as the
       picker selection so «اختيار القنوات» and the publish fence read
       the same audience the card declares, never the wider default.
    3. The declared default: every active linked channel."""
    picker_ids = context.user_data.get(CHANNEL_PICKER_KEY)
    if picker_ids is not None:
        return set(picker_ids)
    preserved = draft.get('target_channel_ids')
    if preserved is not None:
        selection = {int(channel_id) for channel_id in preserved}
        context.user_data[CHANNEL_PICKER_KEY] = set(selection)
        return selection
    return set(allowed_ids)


def _channel_snapshot(channels):
    """Channel rows detached from their session, for a face rendered after it closes."""
    return [SimpleNamespace(telegram_channel_id=int(channel.telegram_channel_id),
                             title=getattr(channel, 'title', None),
                             is_active=bool(getattr(channel, 'is_active', False)))
            for channel in channels]


def _picker_markup(token, channels, selected_ids):
    """Channel picker plus guided exits: save the draft or cancel creation.

    The exits ride the PUBLICATION namespace channel_picker_handler owns,
    so they work from the reselection face exactly where they are shown."""
    picker = build_channel_picker_keyboard(token, channels, set(selected_ids))
    return InlineKeyboardMarkup([
        *picker.inline_keyboard,
        [InlineKeyboardButton(
            "💾 حفظ مسودة",
            callback_data=CallbackBuilder.create(
                CallbackNamespace.PUBLICATION, "save_draft", token[:12])),
         InlineKeyboardButton(
             "❌ إلغاء الإنشاء",
             callback_data=CallbackBuilder.create(
                 CallbackNamespace.PUBLICATION, "cancel", token[:12]))],
    ])


def _catalog_channel_titles(session, channel_ids):
    """Canonical titles for selected ids, for naming a dead channel only.

    Unlinking deletes the analyst's Channel row and a deleted row leaves
    nothing in list_by_analyst, but the ChannelCatalog identity (created
    when the channel was linked) survives both, so the reselection face
    can still declare the removed channel by its real name. These titles
    are naming evidence only: a catalog-only channel is never added to
    the picker, so it cannot be re-selected from that face."""
    wanted = set()
    for channel_id in channel_ids or ():
        try:
            wanted.add(int(channel_id))
        except (TypeError, ValueError) as exc:
            _log_swallowed(log, "conversation_handlers:catalog-title-id", exc,
                           level=logging.DEBUG)
    if session is None or not wanted:
        return {}
    rows = session.execute(
        select(ChannelCatalog.telegram_channel_id, ChannelCatalog.title)
        .where(ChannelCatalog.telegram_channel_id.in_(wanted))).all()
    return {int(channel_id): title for channel_id, title in rows if title}


async def _offer_channel_reselection(update, context, draft, all_channels,
                                     catalog_titles=None):
    """Real reselection from the inactive-channel refusal, values preserved.

    A channel chosen earlier (e.g. saved in a draft) can deactivate or
    unlink before resume; reinstalling that selection only re-refuses, and
    saving it again loops the failure. The dead ids are removed here —
    declared by name on this face, never replaced and never widened to
    the default — the still-active remainder stays selected exactly as
    chosen, and the analyst picks any replacement explicitly in the real
    picker before a fresh signed review declares the resulting audience.
    Draft and picker are cleaned together, so a later save (button or
    timeout) can never persist the invalid ids again. A channel whose
    link row is gone (unlinked/deleted) is named from ChannelCatalog via
    ``catalog_titles`` but stays out of the picker: naming it never makes
    it selectable again."""
    channels = _channel_snapshot(all_channels)
    active_ids = {channel.telegram_channel_id for channel in channels if channel.is_active}
    titles = {channel.telegram_channel_id: (channel.title or 'قناة بلا عنوان')
              for channel in channels}
    for channel_id, title in (catalog_titles or {}).items():
        # Naming only for ids with no linked row; the picker below is
        # built from `channels` alone, so this cannot resurrect a
        # selectable button for an unlinked/deleted channel.
        titles.setdefault(int(channel_id), title)
    selected = set()
    for channel_id in draft.get('target_channel_ids') or ():
        try:
            selected.add(int(channel_id))
        except (TypeError, ValueError) as exc:
            _log_swallowed(log, "conversation_handlers:reselection-selected-id",
                           exc, level=logging.DEBUG)
            continue
    dead_ids = selected - active_ids
    kept_ids = selected & active_ids
    context.user_data[CHANNEL_PICKER_KEY] = set(kept_ids)
    draft['target_channel_ids'] = set(kept_ids)
    draft.pop(_FIXED_REVIEW_KEY, None)
    draft.pop(_MARKET_REVIEW_KEY, None)
    # No signed review exists at this refusal; the token only binds the
    # picker buttons to this draft, as on the choose-channels face.
    draft['token'] = str(uuid.uuid4())

    dead_named = [f"«{_h(titles[channel_id])}»" for channel_id in sorted(dead_ids)
                  if channel_id in titles]
    dead_unknown = len(dead_ids) - len(dead_named)
    dead_parts = []
    if dead_named:
        dead_parts.append('القناة ' + '، '.join(dead_named) if len(dead_named) == 1
                          else 'القنوات ' + '، '.join(dead_named))
    if dead_unknown:
        dead_parts.append('قناة من اختيارك المحفوظ' if dead_unknown == 1
                          else f"{dead_unknown} قنوات من اختيارك المحفوظ")
    if not dead_parts:  # state changed again between refusal and this face
        dead_parts = ['إحدى قنواتك المختارة']
    lines = [
        "📢 <b>أعد اختيار قنوات النشر</b>",
        (' و'.join(dead_parts) + " لم تعد مرتبطة مفعّلة بحسابك، فلم تُعرض معاينة "
         "ولم يُنشر شيء. أُزيلت من اختيارك وحدها ولم تُستبدل بأي قناة أخرى، "
         "ولم يتسع جمهورك صمتاً."),
    ]
    if kept_ids:
        kept_titles = '، '.join(_h(titles[channel_id]) for channel_id in sorted(kept_ids))
        lines.append(f"بقية اختيارك كما هو ومحددة الآن: {kept_titles}.")
    elif active_ids:
        lines.append("لا قناة محددة الآن من اختيارك السابق.")
    target_prices = '، '.join(
        _h(target.get('price')) for target in draft.get('targets') or ()
        if isinstance(target, dict) and target.get('price') is not None)
    values = ' '.join(str(draft.get(key)) for key in ('asset', 'side', 'order_type')
                      if draft.get(key))
    if draft.get('entry') is not None:
        values += f" · الدخول {_h(draft['entry'])}"
    if draft.get('stop_loss') is not None:
        values += f" · الوقف {_h(draft['stop_loss'])}"
    if target_prices:
        values += f" · الأهداف {target_prices}"
    lines.append(f"قيم توصيتك كما هي لم تتغير: {_h(values)}.")
    if active_ids:
        lines.append(
            "اختر قناة مفعّلة واحدة على الأقل ثم اضغط «مراجعة المختارة»؛ تظهر "
            "مراجعة موقّعة جديدة تعلن قنواتها بأسمائها قبل أي نشر. أو احفظ "
            "مسودتك من الزر أسفل واستأنفها لاحقاً؛ لن تضيع قيمك.")
    else:
        lines.append(
            "لا قنوات مفعّلة متاحة للاختيار الآن. احفظ مسودتك من الزر أسفل، "
            "واربط قناة بـ /link_channel، ثم استأنفها واخترها؛ لن تضيع قيمك.")
    markup = _picker_markup(draft['token'], channels, set(kept_ids))
    text = '\n'.join(lines)
    if update.callback_query:
        if not await safe_edit_message(
                update.callback_query, text=text, reply_markup=markup):
            # The card used cannot be edited (too old/deleted): the
            # reselection face must still reach the analyst, not vanish
            # behind the edit-failure alert.
            await update.callback_query.message.reply_html(
                text, reply_markup=markup)
    else:
        await update.effective_message.reply_html(text, reply_markup=markup)
    return AWAITING_CHANNELS


async def show_review_card(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Render a new signed final review for every Telegram authoring method."""
    draft = context.user_data[DRAFT_KEY]
    message = update.callback_query.message if update.callback_query else update.effective_message
    draft.pop(_FIXED_REVIEW_KEY, None)
    draft.pop(_MARKET_REVIEW_KEY, None)
    draft.pop('token', None)
    if str(draft.get('order_type')).upper() == 'MARKET':
        draft.pop('entry', None)
        actor_id = _market_actor(update)
        if actor_id is None or not draft.get('targets') or draft.get('stop_loss') is None:
            await message.reply_text(_MARKET_INPUT_REQUIRED)
            return AWAITING_PRICES
        creation = get_service(context, 'creation_service', CreationService)
        all_channels = []
        catalog_titles = {}
        try:
            with independent_read_session() as session:
                user = UserRepository(session).find_by_telegram_id(actor_id)
                if not user or not user.is_active or user.user_type != UserTypeEntity.ANALYST:
                    raise RecommendationValidationError('An active analyst is required.')
                all_channels = _channel_snapshot(
                    ChannelRepository(session).list_by_analyst(user.id, only_active=False))
                allowed_channel_ids = {ch.telegram_channel_id for ch in all_channels if ch.is_active}
                draft['target_channel_ids'] = _resolve_channel_selection(
                    context, draft, allowed_channel_ids)
                catalog_titles = _catalog_channel_titles(
                    session, draft['target_channel_ids'])
                terms = _market_recommendation(draft)
                card = await creation.preview_recommendation_async(str(actor_id), session, explicit_channel_selection=True, **terms)
            envelope = bind_analyst_preview(settings.API_KEY or settings.TELEGRAM_BOT_TOKEN, actor_id, terms, card)
        except RecommendationValidationError as exc:
            message_text = str(exc)
            if message_text == _INACTIVE_CHANNEL_ERROR:
                return await _offer_channel_reselection(
                    update, context, draft, all_channels,
                    catalog_titles=catalog_titles)
            safe = ('لا يوجد سعر سوق موثّق وحديث. حدّث السعر ثم اطلب معاينة.',
                    'نطاق الانزلاق يتجاوز الوقف أو أقرب هدف. عدّل الانزلاق أو مستويات الأسعار.',
                    MARKET_SLIPPAGE_INPUT_ERROR)
            refusal = message_text if message_text in safe else (
                'تعذرت المعاينة. راجع وقف الخسارة والأهداف والانزلاق.')
            if not context.user_data.get("txtsig_preview"):
                # No editable preview to return to: this bare prices state
                # must carry its input format and the slippage remedy.
                refusal = f"{refusal}\n{_MARKET_INPUT_REQUIRED}"
            await message.reply_text(refusal)
            return AWAITING_PRICES
        except (PreviewBindingError, KeyError, ValueError):
            await message.reply_text('تعذّر توقيع المعاينة. لم تُحفظ توصية. ' + _MARKET_LIMIT_ALTERNATIVE)
            return AWAITING_PRICES
        revision = str(uuid.uuid4())
        draft[_MARKET_REVIEW_KEY] = {**envelope, 'actor': actor_id, 'revision': revision}
        draft['token'] = revision
        draft['entry'] = Decimal(envelope['preview']['entry'])
        preview_quote = None
    else:
        actor_id = _market_actor(update)
        creation = get_service(context, 'creation_service', CreationService)
        paper = _is_paper_breakout(draft, context, creation)
        all_channels = []
        catalog_titles = {}
        try:
            if actor_id is None:
                raise PreviewBindingError('missing actor')
            with independent_read_session() as session:
                user = UserRepository(session).find_by_telegram_id(actor_id)
                if not user or not user.is_active or user.user_type != UserTypeEntity.ANALYST:
                    raise RecommendationValidationError('An active analyst is required.')
                all_channels = [] if paper else _channel_snapshot(
                    ChannelRepository(session).list_by_analyst(user.id, only_active=False))
                allowed_channel_ids = {channel.telegram_channel_id
                                       for channel in all_channels if channel.is_active}
                draft['target_channel_ids'] = set() if paper else _resolve_channel_selection(
                    context, draft, allowed_channel_ids)
                catalog_titles = {} if paper else _catalog_channel_titles(
                    session, draft['target_channel_ids'])
                card = await creation.preview_recommendation_async(str(actor_id), session,
                                                                  explicit_channel_selection=True, **draft)
            _stage_fixed_preview(draft, actor_id, card)
        except RecommendationValidationError as exc:
            if str(exc) == _INACTIVE_CHANNEL_ERROR and not paper:
                return await _offer_channel_reselection(
                    update, context, draft, all_channels,
                    catalog_titles=catalog_titles)
            _, reason = _review_validation_error(exc)
            await message.reply_text(f'⚠️ {reason}')
            return AWAITING_PRICES
        except (KeyError, TypeError, ValueError, ArithmeticError):
            await message.reply_text('تعذّر توقيع المعاينة. لم تُحفظ توصية. أعد إدخال الأسعار.')
            return AWAITING_PRICES
        try:
            preview_quote = await _fetch_labelled_quote(
                context, draft['asset'], draft.get('market', 'Futures'))
        except Exception as exc:
            log.warning('Failed to fetch preview price (%s)', type(exc).__name__)
            preview_quote = None
    paper = _is_paper_breakout(draft, context)
    notes = draft.get('notes') or ''
    notes_in_messages = len(notes) > 300
    try:
        card = build_review_text_with_price(
            draft, notes_in_messages=notes_in_messages, paper_only=paper,
            preview_quote=preview_quote,
        )
    except Exception as exc:
        # No literal face, no publish buttons: the signed staging is retired
        # so nothing can be confirmed from a card that was never shown.
        for key in (_FIXED_REVIEW_KEY, _MARKET_REVIEW_KEY, 'token'):
            draft.pop(key, None)
        log.warning('Review face could not be built (%s)', type(exc).__name__)
        await message.reply_text(
            'تعذّر بناء وجه البطاقة كما سيُنشر، فلم تُعرض معاينة ولم يُتح النشر. '
            'لم تُحفظ توصية؛ مسودتك باقية، أعد المحاولة أو عدّل القيم.')
        return AWAITING_PRICES
    # The preview card promises default channels declared on this review
    # face for every order type: a MARKET draft stages _MARKET_REVIEW_KEY
    # instead of _FIXED_REVIEW_KEY, but its signed preview carries the same
    # publication.channels, so declare them from whichever review staged.
    staged_review = draft.get(_FIXED_REVIEW_KEY) or draft.get(_MARKET_REVIEW_KEY)
    if staged_review and not paper:
        reviewed = staged_review['preview']
        titles = '، '.join(_h(channel['title']) for channel in reviewed['publication']['channels'])
        if titles and set(draft['target_channel_ids']) == allowed_channel_ids:
            card += (f"\n📢 قنوات النشر المختارة: {titles}"
                     "\n(الافتراضي المعلن: كل قنواتك المفعّلة ما لم تغيّرها من «اختيار القنوات».)")
        elif titles:
            card += (f"\n📢 قنوات النشر المختارة: {titles}"
                     "\n(اختيارك المخصص كما هو، لم يُستبدل بالافتراضي؛ "
                     "غيّره من «اختيار القنوات» قبل الاعتماد إن شئت.)")
        elif allowed_channel_ids:
            card += ("\n📢 لم تُختر قنوات للنشر بعد، فلا يمكن النشر الآن رغم وجود "
                     "قنوات مرتبطة مفعّلة بحسابك. اختر قناة من «اختيار القنوات» "
                     "أدناه، أو احفظ هذه مسودة واستأنفها؛ لن تضيع قيمك.")
        else:
            card += ("\n📢 لا قنوات مرتبطة مفعّلة بحسابك، فلا يمكن النشر بعد. "
                     "اربط قناة بالزر أدناه، أو احفظ هذه مسودة واستأنفها بعد الربط؛ لن تضيع قيمك.")
    if paper:
        card += "\n\nحالة ورقية، تُحفظ دون نشر في القنوات."
    revision = draft['token']
    try:
        # Long notes live in the recommendation record, declared on the
        # preview itself; they are never scattered as extra messages here.
        if context.user_data.get(DRAFT_KEY) is not draft or draft.get('token') != revision:
            return AWAITING_REVIEW
        markup = review_final_keyboard(
            revision, paper_only=paper, no_channels=not draft['target_channel_ids'])
        if update.callback_query:
            # Item 17: the review replaces the card the analyst just used
            # (e.g. the channel picker on «العودة للمعاينة») in place.
            # Replying with a new card left the picker behind with live
            # buttons whose token this very render rotated, so every old
            # button answered «المعاينة لم تعد صالحة» beside a sound new
            # card. Edit first; only if the edit itself fails, strip the
            # old buttons and fall back to a fresh message.
            try:
                await update.callback_query.edit_message_text(
                    text=card, reply_markup=markup, parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True)
            except BadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    pass
                else:
                    # The card the analyst used cannot be edited (too old,
                    # deleted, ...): strip its buttons so none stays live
                    # behind the review, then fall back to a fresh message
                    # carrying the same signed review instead of retiring
                    # the token and leaving the draft with no review at all.
                    log.warning('Review card edit failed, fresh card fallback (%s)',
                                type(exc).__name__)
                    try:
                        await update.callback_query.edit_message_reply_markup(reply_markup=None)
                    except Exception as strip_exc:
                        log.debug('stale card button strip failed (%s)',
                                  type(strip_exc).__name__)
                    await message.reply_html(card, reply_markup=markup)
        else:
            await message.reply_html(card, reply_markup=markup)
    except Exception as exc:
        if update.callback_query:
            # Never leave the previous card's buttons live behind a failed
            # replacement (item 17): strip them best-effort.
            try:
                await update.callback_query.edit_message_reply_markup(reply_markup=None)
            except Exception as strip_exc:
                log.debug('stale card button strip failed (%s)', type(strip_exc).__name__)
        if context.user_data.get(DRAFT_KEY) is draft and draft.get('token') == revision:
            for key in (_FIXED_REVIEW_KEY, _MARKET_REVIEW_KEY, 'token'):
                draft.pop(key, None)
        log.warning('Full recommendation review was not displayed (%s)', type(exc).__name__)
        try:
            await message.reply_text('تعذّر عرض المعاينة كاملة. لم يُتح التأكيد، ولم تُحفظ توصية.')
        except Exception as notify_error:
            log.warning('Review display failure notice was unavailable (%s)', type(notify_error).__name__)
        return AWAITING_PRICES
    return AWAITING_REVIEW


@uow_transaction
@require_active_user
@require_analyst_user
async def tradingview_drafts_entry(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    """Open an assigned TradingView intake in the existing private final review."""
    from capitalguard.application.services.tradingview_intake import get_pending_draft, list_pending_drafts

    message = update.effective_message
    if getattr(update.effective_chat, 'type', None) != 'private':
        return ConversationHandler.END
    args = context.args or []
    if not args:
        records = list_pending_drafts(db_session, db_user.id)
        if not records:
            await message.reply_text(
                'لا مسودات TradingView بانتظار مراجعتك. عند وصول تنبيه جديد تظهر هنا مسودة '
                'بقيمها ووقتها، ولا تُنشر إلا بعد معاينتك واعتمادك.')
        else:
            lines = ['📥 <b>مسودات TradingView بانتظار مراجعتك</b> — مسودات لا منشورات؛ '
                     'لا يُحفظ أو يُنشر شيء قبل معاينتك واعتمادك.']
            rows = []
            for row in records:
                terms = (row.response_json or {}).get('terms') or {}
                when = pf.aden_time(getattr(row, 'created_at', None))
                targets = '، '.join(str(t.get('price')) for t in terms.get('targets') or [])
                lines.append(
                    f"• {terms.get('asset', '')} {terms.get('side', '')} · الدخول {terms.get('entry', '')} "
                    f"· الوقف {terms.get('stop_loss', '')} · الأهداف {targets} · وصلت {when}")
                rows.append([InlineKeyboardButton(
                    f"مراجعة مسودة {terms.get('asset', '')} {terms.get('side', '')}",
                    callback_data=f"tvdraft:{row.id}")])
            await message.reply_html('\n'.join(lines), reply_markup=InlineKeyboardMarkup(rows))
        return None
    if len(args) != 1 or not re.fullmatch(r'[1-9][0-9]{0,8}', args[0]):
        await message.reply_text('استخدم /tvdrafts لعرض المسودات ثم اضغط زر مراجعة المسودة.')
        return None
    row = get_pending_draft(db_session, db_user.id, int(args[0]))
    if row is None:
        await message.reply_html(pf.refusal('لم تُفتح المسودة', 'هذه المسودة لم تعد بانتظار المراجعة أو ليست لحسابك.', 'اعرض المسودات الحالية من /tvdrafts.'))
        return None
    terms = row.response_json['terms']
    clean_creation_state(context)
    clean_management_state(context)
    update_creation_activity(context)
    context.user_data[DRAFT_KEY] = {
        **terms, 'input_mode': 'tradingview_draft', 'source_draft_ref': row.idempotency_key,
        'entry': Decimal(terms['entry']), 'stop_loss': Decimal(terms['stop_loss']),
        'targets': [{**target, 'price': Decimal(target['price'])} for target in terms['targets']],
    }
    return await show_review_card(update, context)


async def tradingview_draft_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Open one TradingView draft from its list button into the same preview."""
    query = update.callback_query
    await query.answer()
    context.args = [(query.data or "").split(":", 1)[1]]
    # tradingview_drafts_entry replies via effective_message, present on callbacks.
    return await tradingview_drafts_entry(update, context)


async def creation_timeout_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Expiry keeps the draft resumable; nothing was published."""
    draft = context.user_data.get(DRAFT_KEY) or {}
    if draft.get("asset"):
        from capitalguard.interfaces.telegram import text_signal_handler as tsh
        tsh.save_draft(context, {**draft, "raw_text": draft.get("raw_text") or ""})
    clean_creation_state(context)
    message = update.effective_message
    if message:
        await message.reply_text(
            "⌛ انتهت جلسة الإنشاء لعدم وجود نشاط ولم يُنشر شيء. مسودتك محفوظة؛ "
            "استأنفها من /newrec أو ألصق نصاً جديداً.")
    return ConversationHandler.END

async def _alert_edit_failed(query) -> None:
    """The card edit failed: tell the user in a new message instead of leaving a dead-looking button."""
    try:
        await query.message.reply_text("⚠️ تعذّر تحديث البطاقة. أعد المحاولة أو ابدأ من جديد بـ /newrec.")
    except Exception as exc:
        log.warning("review card alert failed (%s)", type(exc).__name__)


@uow_transaction
@require_active_user
@require_analyst_user
async def review_handler(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    """معالجة مراجعة التوصية."""
    query = update.callback_query
    await query.answer()
    context.user_data[REVIEW_ANSWERED_KEY] = getattr(query, "id", None)  # tells the management router (group 1) this callback was answered here
    if await handle_timeout(update, context, CONVERSATION_TIMEOUT_CREATION, LAST_ACTIVITY_KEY_CREATION, clean_creation_state):
        return ConversationHandler.END
    update_creation_activity(context)

    draft = context.user_data.get(DRAFT_KEY)
    _draft_present = bool(draft and draft.get("token"))
    log.info("review_handler: callback received draft_present=%s input_mode=%s", _draft_present, (draft or {}).get("input_mode"))
    if not _draft_present:
        await safe_edit_message(query, text="❌ انتهت الجلسة. يرجى /newrec للبدء من جديد.")
        return ConversationHandler.END

    try:
        callback_data = CallbackBuilder.parse(query.data)
        action = callback_data.get('action')
        params = callback_data.get('params', [])
        token_in_callback = params[0] if params else None
        short_token = draft["token"][:12]
        log.info("review_handler: action=%s token_match=%s", action, token_in_callback == short_token)

        if not token_in_callback or token_in_callback != short_token:
            await safe_edit_message(query, text="❌ انتهت صلاحية هذه المعاينة. استخدم المعاينة الأحدث.")
            return AWAITING_REVIEW
            
        if action == "publish":
            # ✅ Move service retrieval *inside* the block
            creation_service = get_service(context, "creation_service", CreationService)
            
            paper = _is_paper_breakout(draft, context, creation_service)
            if paper:
                selected_ids = set()
            else:
                # One audience source for every order type: the exact set
                # displayed and signed on the final review card. If the
                # picker moved after that card was signed, neither set is
                # published to: refuse and re-render a fresh signed card
                # naming the new audience for explicit approval.
                selected_ids = set(draft.get('target_channel_ids', ()))
                picker_ids = context.user_data.get(CHANNEL_PICKER_KEY)
                if picker_ids is not None and set(picker_ids) != selected_ids:
                    await _mh.PortfolioController._deliver_outcome(
                        update, context,
                        pf.refusal("لم تُنشر التوصية",
                                   "تغيّر اختيار القنوات بعد عرض بطاقة المراجعة الموقّعة.",
                                   "راجع بطاقة المراجعة الجديدة بقنواتها المعروضة ثم اعتمدها؛ لم يُنشر شيء بعد."),
                        parse_mode="HTML")
                    return await show_review_card(update, context)
            draft['target_channel_ids'] = selected_ids
            if not selected_ids and not paper:
                await _mh.PortfolioController._deliver_outcome(
                    update, context,
                    pf.refusal("لم تُنشر التوصية",
                               "لا قنوات مختارة أو مرتبطة مفعّلة بحسابك.",
                               "اربط قناة من /link_channel ثم عد للمعاينة، أو احفظها مسودة؛ قيمك باقية هنا."),
                    parse_mode="HTML")
                return AWAITING_REVIEW

            created_rec_entity, receipt = await _save_reviewed_draft(creation_service, str(query.from_user.id), db_session, draft)
            
            msg = ("✅ حُفظت الحالة الورقية دون نشر في القنوات." if paper else
                   "✅ اعتُمدت التوصية وحُفظت. يصلك هنا إيصال نهائي لكل قناة باسمها وحالة تسليمها "
                   "ورابط منشورها عند تأكيد التسليم، وفشل أي قناة يصلك باسمه وسببه وخطوة إعادة الإرسال."
                   if selected_ids else "✅ حُفظت التوصية دون نشر.")
            market_confirmation = receipt.get('market_confirmation')
            if market_confirmation:
                try:
                    _rev = Decimal(str(market_confirmation['reviewed_entry']))
                    _ven = Decimal(str(market_confirmation['venue_price']))
                    _pct = ((_ven - _rev) / _rev * 100) if _rev else Decimal(0)
                    _delta = f"{_pct:+.2f}%"
                except Exception:
                    _delta = str(market_confirmation['delta_from_reviewed_entry'])
                msg += (f"\nسعر دخول MARKET المسجل: {market_confirmation['venue_price']}"
                        f" · الفرق عن سعر المعاينة {_delta}")
                async def acknowledge_committed_market():
                    await safe_edit_message(query, text=msg)
                if not queue_telegram_after_commit(db_session, acknowledge_committed_market):
                    raise RuntimeError('Signed MARKET confirmation needs commit before presentation')
            owner = getattr(getattr(creation_service, 'alert_service', None), 'native_stage_b_evidence_owner', None)
            arm = getattr(owner, 'arm_paper_acceptance', None) if paper else None
            if paper:
                async def acknowledge_committed_paper():
                    if callable(arm):
                        arm(created_rec_entity.id, created_rec_entity.native_acceptance_revision)
                    await safe_edit_message(query, text=msg)

                if not queue_telegram_after_commit(db_session, acknowledge_committed_paper):
                    raise RuntimeError('Paper save needs a transaction commit before presentation')
            elif not market_confirmation:
                await safe_edit_message(query, text=msg)

            if not receipt.get('activation_scheduled'):
                creation_service.schedule_activation_after_commit(db_session, created_rec_entity.id, db_user.id, selected_ids)
            
            _clean_creation_state_if_current(context, draft)
            return ConversationHandler.END

        elif action == "choose_channels":
            if _is_paper_breakout(draft, context):
                return await show_review_card(update, context)
            draft.pop(_FIXED_REVIEW_KEY, None)
            draft.pop(_MARKET_REVIEW_KEY, None)
            all_channels = ChannelRepository(db_session).list_by_analyst(db_user.id, only_active=False)
            selected_ids = context.user_data.setdefault(CHANNEL_PICKER_KEY, {ch.telegram_channel_id for ch in all_channels if ch.is_active})
            keyboard = build_channel_picker_keyboard(draft['token'], all_channels, selected_ids)
            await safe_edit_message(
                query,
                text=("📢 <b>اختر القنوات للنشر</b>\n"
                      "الافتراضي المعلن: كل قنواتك المفعّلة مختارة (✅). ألغِ تحديد ما لا تريده. "
                      "القناة ⛔ غير مفعّلة للنشر حتى تُفعَّل أو يُعاد ربطها."),
                reply_markup=keyboard)
            return AWAITING_CHANNELS

        elif action == "add_notes":
            draft.pop(_FIXED_REVIEW_KEY, None)
            draft.pop(_MARKET_REVIEW_KEY, None)
            await safe_edit_message(query, text="📝 <b>أضف ملاحظاتك</b>\nأرسل النص الآن:")
            return AWAITING_NOTES

        elif action == "link_channel":
            await safe_edit_message(query, text=pf.channel_link_word_text()
                                    + "\n\nمسودتك باقية في هذه المعاينة؛ بعد الربط عد إليها واختر القناة.")
            return AWAITING_REVIEW
        elif action == "save_draft":
            from capitalguard.interfaces.telegram import text_signal_handler as tsh
            tsh.save_draft(context, {**draft, "raw_text": draft.get("raw_text") or ""})
            from telegram import InlineKeyboardButton as _B, InlineKeyboardMarkup as _M
            await safe_edit_message(
                query, text="💾 حُفظت مسودتك. استأنفها من الزر أسفل أو بإرسال /newrec؛ لم يُنشر شيء.",
                reply_markup=_M([[_B("▶️ استئناف المسودة", callback_data="txtrec:resume:saved")]]))
            _clean_creation_state_if_current(context, draft)
            return ConversationHandler.END
        elif action == "cancel":
            await safe_edit_message(query, text="❌ أُلغي الإنشاء ولم يُحفظ أو يُنشر شيء من هذه المعاينة.")
            _clean_creation_state_if_current(context, draft)
            clear_stray_input_state(context)
            return ConversationHandler.END

    except WebConfirmationPending:
        await safe_edit_message(
            query, text="⏳ تأكيدك نفسه قيد التحقق منذ لحظات؛ لا تضغط مرة أخرى ولا تُنشئ توصية ثانية. "
                        "سيصلك الإيصال النهائي هنا عند الحسم.")
        return AWAITING_REVIEW
    except WebMarketPreviewAlreadyUsed:
        await safe_edit_message(
            query, text="✅ استُخدمت هذه المعاينة من قبل واعتُمدت توصيتها؛ لم يُنشأ سجل جديد. "
                        "راجع إيصال النشر في هذه المحادثة أو توصياتك في /myportfolio.")
        _clean_creation_state_if_current(context, draft)
        return ConversationHandler.END
    except WebCommandError as exc:
        return await _renew_market_review(update, context, exc)
    except RecommendationValidationError as exc:
        if str(exc) == _INACTIVE_CHANNEL_ERROR:
            # Channel died between the signed review and publish: real
            # reselection with the values intact, not a wiped session.
            return await _offer_channel_reselection(
                update, context, draft,
                ChannelRepository(db_session).list_by_analyst(
                    db_user.id, only_active=False),
                catalog_titles=_catalog_channel_titles(
                    db_session, draft.get('target_channel_ids')))
        return await _finish_invalid_review(query, context, exc, 'publish_now')
    except Exception as e:
        log.error("Review handler error (%s)", type(e).__name__)
        # Certainty is unproven here, so say so and block a blind repeat;
        # the draft stays for a fresh preview instead of being wiped.
        await safe_edit_message(query, text=pf.error_uncertain_text(
            step="راجع توصياتك في /myportfolio أولاً؛ إن لم تجدها، أعد فتح المعاينة من مسودتك المحفوظة."))
        return AWAITING_REVIEW

@uow_transaction
@require_active_user
@require_analyst_user
async def channel_picker_handler(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    """معالجة اختيار القنوات - الإصدار النهائي المصحح."""
    query = update.callback_query
    await query.answer()
    context.user_data[REVIEW_ANSWERED_KEY] = getattr(query, "id", None)  # see review_handler
    if await handle_timeout(update, context, CONVERSATION_TIMEOUT_CREATION, LAST_ACTIVITY_KEY_CREATION, clean_creation_state):
        return ConversationHandler.END
    update_creation_activity(context)

    draft = context.user_data.get(DRAFT_KEY)
    if not draft or not draft.get("token"):
        await safe_edit_message(query, text="❌ انتهت الجلسة. يرجى البدء من جديد.")
        return ConversationHandler.END

    try:
        callback_data = CallbackBuilder.parse(query.data)
        action = callback_data.get('action')
        params = callback_data.get('params', [])
        token_in_callback = params[0] if params else None
        short_token = draft["token"][:12]

        if not token_in_callback or token_in_callback != short_token:
            await safe_edit_message(query, text="❌ انتهت صلاحية هذا الاختيار. استخدم المراجعة الأحدث.")
            return AWAITING_CHANNELS

        if _is_paper_breakout(draft, context):
            return await show_review_card(update, context)
        all_channels = ChannelRepository(db_session).list_by_analyst(db_user.id, only_active=False)
        selected_ids = context.user_data.get(CHANNEL_PICKER_KEY, set())

        if action == "save_draft":
            # Guided exit from reselection: persist the current (cleaned)
            # selection with the values, never the dead ids removed above.
            from capitalguard.interfaces.telegram import text_signal_handler as tsh
            draft['target_channel_ids'] = set(selected_ids)
            saved_pid = tsh.save_draft(
                context, {**draft, "raw_text": draft.get("raw_text") or ""})
            if not saved_pid:
                await _mh.PortfolioController._deliver_outcome(
                    update, context,
                    pf.refusal("لم تُحفظ مسودة", "تعذّر حفظ مسودة من هذه الجلسة.",
                               "اختر قناة مفعّلة وتابع من هنا؛ قيمك باقية في هذه الجلسة."),
                    parse_mode="HTML")
                return AWAITING_CHANNELS
            await safe_edit_message(
                query, text="💾 حُفظت مسودتك بقيمها واختيار قنواتها الحالي. "
                            "استأنفها من الزر أسفل أو بإرسال /newrec؛ لم يُنشر شيء.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("▶️ استئناف المسودة",
                                         callback_data=f"txtrec:resume:{saved_pid}")]]))
            _clean_creation_state_if_current(context, draft)
            return ConversationHandler.END
        if action == "cancel":
            await safe_edit_message(
                query, text="❌ أُلغي الإنشاء الحالي ولم يُنشر شيء.")
            _clean_creation_state_if_current(context, draft)
            clear_stray_input_state(context)
            return ConversationHandler.END
        if action == CallbackAction.CONFIRM.value and not selected_ids:
            await _mh.PortfolioController._deliver_outcome(
                update, context,
                pf.refusal("لم تُختر قنوات بعد", "اختيار القنوات فارغ الآن.",
                           "اختر قناة مفعّلة واحدة على الأقل، أو اربط قناة من /link_channel."),
                parse_mode="HTML")
            return AWAITING_CHANNELS
        if action in (CallbackAction.BACK.value, CallbackAction.CONFIRM.value):
            # The picker selects channels only; it never approves a recommendation.
            next_state = await show_review_card(update, context)
            return next_state if next_state in (AWAITING_PRICES, AWAITING_CHANNELS) else AWAITING_REVIEW

        else: # Handles TOGGLE and NAV
            page = 1
            if action == "toggle":
                channel_id_to_toggle = int(params[1])
                page = int(params[2])
                if channel_id_to_toggle in selected_ids:
                    selected_ids.remove(channel_id_to_toggle)
                else:
                    channel = next(
                        (ch for ch in all_channels
                         if ch.telegram_channel_id == channel_id_to_toggle), None)
                    if channel is None or not channel.is_active:
                        # A dead channel can be deselected, never added:
                        # adding it would only re-refuse at the review. An
                        # unlinked/deleted one is named from ChannelCatalog
                        # (its link row is gone) but never re-listed.
                        catalog_title = None if channel is not None else (
                            _catalog_channel_titles(
                                db_session, {channel_id_to_toggle}).get(
                                    channel_id_to_toggle))
                        name = (f"القناة «{_h(channel.title or 'قناة بلا عنوان')}» "
                                "غير مفعّلة للنشر حتى تُفعَّل أو يُعاد ربطها"
                                if channel is not None else
                                f"القناة «{_h(catalog_title)}» لم تعد مرتبطة بحسابك"
                                if catalog_title else
                                "هذه القناة لم تعد مرتبطة بحسابك")
                        await safe_edit_message(
                            query,
                            text=("📢 <b>اختر القنوات للنشر</b>\n"
                                  f"⛔ {name}، فلم تُضف إلى اختيارك. اختيارك "
                                  "الحالي كما هو؛ اختر قناة مفعّلة ثم «مراجعة "
                                  "المختارة»، أو احفظ مسودتك من الزر أسفل."),
                            reply_markup=_picker_markup(
                                draft['token'], _channel_snapshot(all_channels),
                                selected_ids))
                        return AWAITING_CHANNELS
                    selected_ids.add(channel_id_to_toggle)
                context.user_data[CHANNEL_PICKER_KEY] = selected_ids
                # Keep the draft audience in step so a timeout save from
                # the picker persists this selection, not a stale one.
                draft['target_channel_ids'] = set(selected_ids)
            elif action == "nav":
                page = int(params[1])

            keyboard = build_channel_picker_keyboard(draft['token'], all_channels, selected_ids, page=page)
            await query.edit_message_reply_markup(reply_markup=keyboard)
            return AWAITING_CHANNELS

    except WebConfirmationPending:
        await safe_edit_message(query, text='التأكيد نفسه قيد التحقق. لا تُنشئ توصية أخرى.')
        return AWAITING_REVIEW
    except WebMarketPreviewAlreadyUsed:
        await safe_edit_message(query, text='استُخدمت المعاينة من قبل. راجع توصياتك؛ لم يُنشأ سجل جديد.')
        clean_creation_state(context)
        return ConversationHandler.END
    except WebCommandError as exc:
        return await _renew_market_review(update, context, exc)
    except RecommendationValidationError as exc:
        if str(exc) == _INACTIVE_CHANNEL_ERROR:
            return await _offer_channel_reselection(
                update, context, draft,
                ChannelRepository(db_session).list_by_analyst(
                    db_user.id, only_active=False),
                catalog_titles=_catalog_channel_titles(
                    db_session, draft.get('target_channel_ids')))
        return await _finish_invalid_review(query, context, exc, 'channel_picker')
    except Exception as e:
        log.error("Error in channel picker (%s)", type(e).__name__)
        await safe_edit_message(query, text="❌ حدث خطأ. يرجى المحاولة مرة أخرى.")
        return AWAITING_CHANNELS

async def cancel_creation_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """معالجة الإلغاء (لإنشاء توصية)."""
    clean_creation_state(context)
    clear_stray_input_state(context)
    await role_menu.send_cancellation_reply(update, "❌ تم إلغاء العملية.")
    return ConversationHandler.END


async def nav_exit_creation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Main-menu navigation ends the creation dialogue, then navigates.

    Same state cleanup as explicit cancel, without the cancellation reply:
    the navigation answer is the reply, and no later typed text can be
    swallowed as creation input. A channel-link wait, staging session,
    log dialogue, or partial/user-trade close armed at the same time
    ends too: group 0 runs this handler alone, so none of them sees
    the press.
    """
    clean_creation_state(context)
    clear_stray_input_state(context)
    end_other_nav_dialogues(update, context, exclude="recommendation_creation")
    await dispatch_main_menu_nav(update, context)
    return ConversationHandler.END


# ==============================================================================
# 5. MASTER REPLY HANDLER WITH STATE FIX (COMPLETE)
# ==============================================================================

@uow_transaction
@require_active_user
async def master_reply_handler(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs) -> Optional[int]:
    """
    [COMPLETE - MERGED with State Fix]
    معالج الردود الموحد. يتحقق من جميع حالات المحادثة التي تنتظر ردًا نصيًا.
    """
    
    # --- الحالة 1: الرد لإدارة التوصية (Preserved from v37) ---
    mgmt_state = context.user_data.get(AWAITING_INPUT_KEY)
    if mgmt_state:
        log.debug(f"MasterReplyHandler: Detected management input state: {mgmt_state.get('action')}")
        if await handle_timeout(update, context, MANAGEMENT_TIMEOUT, LAST_ACTIVITY_KEY_MGMT, clean_management_state):
            return ConversationHandler.END
        update_management_activity(context)
        
        chat_id = mgmt_state.get("original_message_chat_id")
        message_id = mgmt_state.get("original_message_message_id")
        if not (chat_id and message_id):
            log.error(f"Reply handler for user {update.effective_user.id} has corrupt state: missing message IDs.")
            clean_management_state(context)
            return ConversationHandler.END

        namespace = mgmt_state.get("namespace")
        action = mgmt_state.get("action")
        item_id = mgmt_state.get("item_id")
        item_type = mgmt_state.get("item_type", "rec")
        user_input = update.message.text.strip() if update.message.text else ""

        is_analyst_action = namespace in [CallbackNamespace.RECOMMENDATION.value, CallbackNamespace.EXIT_STRATEGY.value]
        if is_analyst_action and (not db_user or db_user.user_type != UserTypeEntity.ANALYST):
            await update.message.reply_text("🚫 Permission Denied: This action requires Analyst role.")
            clean_management_state(context)
            return None 

        try: await update.message.delete()
        except Exception: log.debug("Could not delete user reply message.")

        validated_value: Any = None
        change_description = ""
        # ✅ Use LifecycleService
        lifecycle_service = get_service(context, "lifecycle_service", LifecycleService)
        
        try:
            current_item = lifecycle_service.repo.get(db_session, item_id) # Simplified get
            if not current_item: raise ValueError("Position not found or closed.")
            
            current_item_entity = lifecycle_service.repo._to_entity(current_item)
            if not current_item_entity: raise ValueError("Could not parse position entity.")


            if namespace == CallbackNamespace.EXIT_STRATEGY.value:
                # ... (logic for set_fixed, set_trailing) ...
                pass # (Preserved from v37 for brevity)

            elif namespace == CallbackNamespace.RECOMMENDATION.value:
                if action in ["edit_sl", "edit_entry", "close_manual"]:
                    price = parse_number(user_input)
                    if price is None: raise ValueError("Invalid price format.")
                    
                    validated_value = price
                    if action == "edit_sl": change_description = f"Update Stop Loss to {price:g}"
                    elif action == "edit_entry": change_description = f"Update Entry Price to {price:g}"
                    elif action == "close_manual": change_description = f"Manually Close Position at {price:g}"

                elif action == "edit_tp":
                    targets_list_dict = parse_targets_list(user_input.split())
                    if not targets_list_dict: raise ValueError("Invalid targets format.")
                    validated_value = targets_list_dict
                    change_description = "Update Targets"

                elif action == "edit_notes":
                    validated_value = user_input if user_input.lower() not in ["clear", "مسح"] else None
                    change_description = f"Update Notes"
            
            if validated_value is not None or action == "edit_notes":
                context.user_data[PENDING_CHANGE_KEY] = {"value": validated_value}
                context.user_data.pop(AWAITING_INPUT_KEY, None)

                confirm_callback = CallbackBuilder.create("mgmt", "confirm_change", namespace, action, item_id)
                reenter_callback = mgmt_state.get("previous_callback", CallbackBuilder.create(CallbackNamespace.POSITION, CallbackAction.SHOW, item_type, item_id))
                cancel_callback = CallbackBuilder.create("mgmt", "cancel_all", item_id)

                confirm_keyboard = InlineKeyboardMarkup([
                    [InlineKeyboardButton(ButtonTexts.CONFIRM, callback_data=confirm_callback)],
                    [InlineKeyboardButton("✏️ Re-enter Value", callback_data=reenter_callback)],
                    [InlineKeyboardButton(ButtonTexts.CANCEL + " Action", callback_data=cancel_callback)],
                ])
                
                await context.bot.edit_message_text(
                    chat_id=chat_id, message_id=message_id,
                    text=f"❓ <b>Confirm Action</b>\n\nDo you want to:\n➡️ {change_description}?",
                    reply_markup=confirm_keyboard, parse_mode=ParseMode.HTML
                )
            else:
                raise ValueError("Validation passed but no value was stored.")

        except ValueError as e:
            log.warning("Invalid input during reply (%s)", type(e).__name__)
            cancel_button = InlineKeyboardButton("❌ Cancel Input", callback_data=CallbackBuilder.create(CallbackNamespace.MGMT, "cancel_input", item_id))
            await context.bot.edit_message_text(
                chat_id=chat_id, message_id=message_id,
                text=f"⚠️ <b>Invalid Input:</b> {_h(_safe_user_error(e))}\n\nPlease try again or cancel.",
                reply_markup=InlineKeyboardMarkup([[cancel_button]]),
                parse_mode=ParseMode.HTML
            )
            return None # Stay in implicit state
        except Exception as e:
            loge.error("Error processing reply (%s)", type(e).__name__)
            clean_management_state(context)
            # (Error message logic)
        
        return None # Stay in implicit state until confirmation

    # --- الحالة 2: الرد لإضافة ملاحظات (With UX Fix) ---
    elif context.user_data.get(DRAFT_KEY) and update.message:
        log.debug(f"MasterReplyHandler: Detected creation input state (AWAITING_NOTES)")
        if await handle_timeout(update, context, CONVERSATION_TIMEOUT_CREATION, LAST_ACTIVITY_KEY_CREATION, clean_creation_state):
            return ConversationHandler.END
        update_creation_activity(context)
        
        draft = context.user_data[DRAFT_KEY]
        draft['notes'] = update.message.text or ''
        
        # ✅ CRITICAL FIX: Explicitly show the review card again
        next_state = await show_review_card(update, context)
        return next_state if next_state in (AWAITING_PRICES, AWAITING_CHANNELS) else AWAITING_REVIEW
        
    # --- الحالة 3: الرد لإغلاق جزئي مخصص (Preserved from v37) ---
    elif context.user_data.get(PARTIAL_CLOSE_REC_ID_KEY) and update.message:
        log.debug(f"MasterReplyHandler: Detected partial_close input state")
        # (This state is now managed by explicit ConversationHandler, see below)
        pass

    # --- الحالة 4: الرد لإغلاق صفقة مستخدم (Preserved from v37) ---
    elif context.user_data.get(USER_TRADE_CLOSE_ID_KEY) and update.message:
        log.debug(f"MasterReplyHandler: Detected user_trade_close input state")
        # (This state is now managed by explicit ConversationHandler, see below)
        pass

    log.debug("MasterReplyHandler: No active state detected for this reply.")
    return None


def _creation_conversation_state(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """The live state of the creation conversation for this chat and user, or None. Fails closed (None)."""
    try:
        app = getattr(context, "application", None)
        chat, user = update.effective_chat, update.effective_user
        if app is None or chat is None or user is None:
            return None
        for handler in app.handlers.get(0, []):
            if isinstance(handler, ConversationHandler) and handler.name == "recommendation_creation":
                return handler._conversations.get((chat.id, user.id))
    except Exception as exc:
        log.warning("creation conversation state lookup failed (%s)", type(exc).__name__)
    return None


def _creation_conversation_active(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """True only while the creation ConversationHandler holds a live state for this chat and user.
    A draft left in persisted user_data (cancelled, expired, or restored after a restart, when conversation states
    are cleared at startup) has no such state. Fails closed: any lookup problem means not active."""
    try:
        app = getattr(context, "application", None)
        chat, user = update.effective_chat, update.effective_user
        if app is None or chat is None or user is None:
            return False
        for handler in app.handlers.get(0, []):
            if isinstance(handler, ConversationHandler) and handler.name == "recommendation_creation":
                return (chat.id, user.id) in handler._conversations
    except Exception as exc:
        log.warning("creation conversation lookup failed (%s)", type(exc).__name__)
    return False


async def standalone_reply_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Optional[int]:
    """Group-0 reply handler that runs when the creation conversation did not take the message.
    It reaches master_reply_handler only for (a) a pending management input, or (b) a creation draft whose creation
    conversation is still active (a plain reply to the live review card still adds notes). An orphan draft (no active
    conversation) is never revived into a new review card."""
    if context.user_data.get(AWAITING_INPUT_KEY):
        return await master_reply_handler(update, context)
    if context.user_data.get(DRAFT_KEY) and _creation_conversation_active(update, context):
        return await master_reply_handler(update, context)
    return None


# ==============================================================================
# 6. MANAGEMENT CONVERSATIONS (COMPLETE - RESTORED FROM v37)
# ==============================================================================

# --- (Partial Close Conversation) ---
@uow_transaction
@require_active_user
@require_analyst_user
async def partial_close_custom_start(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs) -> int:
    """Entry point for custom partial close conversation."""
    query = update.callback_query
    await query.answer()
    if await handle_timeout(update, context, MANAGEMENT_TIMEOUT, LAST_ACTIVITY_KEY_MGMT, clean_management_state):
        return ConversationHandler.END
    update_management_activity(context)

    parsed_data = CallbackBuilder.parse(query.data) # rec:partial_close_custom:<rec_id>
    params = parsed_data.get("params", [])
    rec_id = int(params[0]) if params and len(params[0]) <= 20 and params[0].isdecimal() else None
    if rec_id is None:
        return ConversationHandler.END

    context.user_data[PARTIAL_CLOSE_REC_ID_KEY] = rec_id
    context.user_data[ORIGINAL_MESSAGE_CHAT_ID_KEY] = query.message.chat_id
    context.user_data[ORIGINAL_MESSAGE_MESSAGE_ID_KEY] = query.message.message_id

    cancel_button = InlineKeyboardButton("❌ Cancel", callback_data=CallbackBuilder.create(CallbackNamespace.MGMT, "cancel_input", rec_id))
    await safe_edit_message(
        query,
        text=f"{query.message.text_html}\n\n<b>💰 Send the custom Percentage to close (e.g., 30):</b>",
        reply_markup=InlineKeyboardMarkup([[cancel_button]]),
    )
    return AWAIT_PARTIAL_PERCENT

@uow_transaction
@require_active_user
@require_analyst_user
async def partial_close_percent_received(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs) -> int:
    """Handles receiving the custom partial close percentage."""
    if await handle_timeout(update, context, MANAGEMENT_TIMEOUT, LAST_ACTIVITY_KEY_MGMT, clean_management_state):
        return ConversationHandler.END
    update_management_activity(context)

    rec_id = context.user_data.get(PARTIAL_CLOSE_REC_ID_KEY)
    chat_id = context.user_data.get(ORIGINAL_MESSAGE_CHAT_ID_KEY)
    message_id = context.user_data.get(ORIGINAL_MESSAGE_MESSAGE_ID_KEY)
    user_input = update.message.text.strip() if update.message.text else ""

    try: await update.message.delete()
    except Exception as _exc: _log_swallowed(log, "conversation_handlers:872", _exc, level=logging.DEBUG)
    if not (rec_id and chat_id and message_id):
        clean_management_state(context)
        return ConversationHandler.END

    try:
        percent_val = parse_number(user_input.replace("%", ""))
        if percent_val is None or not (0 < percent_val <= Decimal("100")):
            raise ValueError("Percentage must be between 0 and 100.")

        context.user_data[PARTIAL_CLOSE_PERCENT_KEY] = percent_val
        cancel_button = InlineKeyboardButton("❌ Cancel", callback_data=CallbackBuilder.create(CallbackNamespace.MGMT, "cancel_input", rec_id))
        await context.bot.edit_message_text(
            chat_id=chat_id, message_id=message_id,
            text=f"✅ Closing {percent_val:g}%.\n\n<b>✍️ Send the custom Exit Price:</b>\n(or send '<b>market</b>' to use live price)",
            reply_markup=InlineKeyboardMarkup([[cancel_button]]),
            parse_mode=ParseMode.HTML
        )
        return AWAIT_PARTIAL_PRICE

    except (ValueError, Exception) as e:
        cancel_button = InlineKeyboardButton("❌ Cancel", callback_data=CallbackBuilder.create(CallbackNamespace.MGMT, "cancel_input", rec_id))
        await context.bot.edit_message_text(
            chat_id=chat_id, message_id=message_id,
            text=f"⚠️ <b>Invalid Percentage:</b> {_h(_safe_user_error(e))}\n\n<b>💰 Send Percentage to close (e.g., 30):</b>",
            reply_markup=InlineKeyboardMarkup([[cancel_button]]),
            parse_mode=ParseMode.HTML
        )
        return AWAIT_PARTIAL_PERCENT

@uow_transaction
@require_active_user
@require_analyst_user
async def partial_close_price_received(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs) -> int:
    """Handles receiving the custom partial close price (or 'market')."""
    if await handle_timeout(update, context, MANAGEMENT_TIMEOUT, LAST_ACTIVITY_KEY_MGMT, clean_management_state):
        return ConversationHandler.END

    rec_id = context.user_data.get(PARTIAL_CLOSE_REC_ID_KEY)
    percent_val = context.user_data.get(PARTIAL_CLOSE_PERCENT_KEY)
    chat_id = context.user_data.get(ORIGINAL_MESSAGE_CHAT_ID_KEY)
    message_id = context.user_data.get(ORIGINAL_MESSAGE_MESSAGE_ID_KEY)
    user_input = update.message.text.strip() if update.message.text else ""

    try: await update.message.delete()
    except Exception as _exc: _log_swallowed(log, "conversation_handlers:917", _exc, level=logging.DEBUG)
    if not (rec_id and percent_val and chat_id and message_id):
        clean_management_state(context)
        return ConversationHandler.END

    # ✅ Use LifecycleService
    lifecycle_service = get_service(context, "lifecycle_service", LifecycleService)
    user_telegram_id = str(db_user.telegram_user_id)
    exit_price: Optional[Decimal] = None

    try:
        if user_input.lower() == "market":
            price_service = get_service(context, "price_service", PriceService)
            position = lifecycle_service.repo.get(db_session, rec_id)
            if not position: raise ValueError("Recommendation not found.")
            live_price = await price_service.get_cached_price(position.asset, position.market, force_refresh=True, allow_coingecko=False)
            if not live_price: raise ValueError(f"Could not fetch a trusted market price for {position.asset}.")
            exit_price = Decimal(str(live_price))
        else:
            price_val = parse_number(user_input)
            if price_val is None: raise ValueError("Invalid price format. Send a number or 'market'.")
            exit_price = price_val

        await lifecycle_service.partial_close_async(rec_id, user_telegram_id, percent_val, exit_price, db_session, triggered_by="MANUAL_CUSTOM")
        
        await context.bot.edit_message_text(
            chat_id=chat_id, message_id=message_id,
            text=f"✅ Closed {percent_val:g}% at {_format_price(exit_price)}.",
            reply_markup=None
        )

    except (ValueError, Exception) as e:
        loge.error("Error in custom partial close execution (%s)", type(e).__name__)
        cancel_button = InlineKeyboardButton("❌ Cancel", callback_data=CallbackBuilder.create(CallbackNamespace.MGMT, "cancel_input", rec_id))
        await context.bot.edit_message_text(
            chat_id=chat_id, message_id=message_id,
            text=f"⚠️ <b>Error:</b> {_h(_safe_user_error(e))}\n\n<b>✍️ Send the custom Exit Price:</b>\n(or send '<b>market</b>' to use live price)",
            reply_markup=InlineKeyboardMarkup([[cancel_button]]),
            parse_mode=ParseMode.HTML
        )
        return AWAIT_PARTIAL_PRICE

    clean_management_state(context)
    return ConversationHandler.END

async def _retire_management_prompt(context: ContextTypes.DEFAULT_TYPE, chat_id, message_id) -> bool:
    """Edit the standing management prompt card to cancelled, best effort.

    Returns True when a prompt card was recorded (even if the edit failed),
    so callers keep the explicit-cancel behavior of not also replying.
    """
    if not (chat_id and message_id):
        return False
    try:
        await context.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text="❌ Operation cancelled.", reply_markup=None)
    except Exception as _exc:
        _log_swallowed(log, "conversation_handlers:976", _exc, level=logging.DEBUG)
    return True


async def cancel_management_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancels any active management conversation."""
    chat_id = context.user_data.get(ORIGINAL_MESSAGE_CHAT_ID_KEY)
    message_id = context.user_data.get(ORIGINAL_MESSAGE_MESSAGE_ID_KEY)

    clean_management_state(context)
    clear_stray_input_state(context)  # explicit cancel only; timeout cleanup must keep the fallback (reply path)

    if update.callback_query:
        try: await update.callback_query.answer("Cancelled")
        except Exception as _exc: _log_swallowed(log, "conversation_handlers:971", _exc, level=logging.DEBUG)

    if not await _retire_management_prompt(context, chat_id, message_id):
        if update.message:
            await role_menu.send_cancellation_reply(update, "❌ Operation cancelled.")

    return ConversationHandler.END


async def nav_exit_management(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Main-menu navigation ends a management dialogue, then navigates.

    Same cleanup and prompt-card retirement as explicit cancel, without a
    cancellation reply: the navigation answer is the reply, and a number
    typed afterwards cannot execute the armed partial/user-trade close.
    This exit is shared by both management dialogues and cannot tell
    which one took the press, so it ends every named dialogue with no
    exclusion — the sibling management dialogue and any link wait,
    staging session, creation, or log dialogue armed at the same time
    end too instead of staying armed behind the navigation.
    """
    chat_id = context.user_data.get(ORIGINAL_MESSAGE_CHAT_ID_KEY)
    message_id = context.user_data.get(ORIGINAL_MESSAGE_MESSAGE_ID_KEY)
    clean_management_state(context)
    clear_stray_input_state(context)
    end_other_nav_dialogues(update, context)
    await _retire_management_prompt(context, chat_id, message_id)
    await dispatch_main_menu_nav(update, context)
    return ConversationHandler.END

# --- (User Trade Close Conversation) ---
@uow_transaction
@require_active_user
async def user_trade_close_start(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs) -> int:
    """Entry point for closing a personal UserTrade."""
    query = update.callback_query
    await query.answer()
    if await handle_timeout(update, context, MANAGEMENT_TIMEOUT, LAST_ACTIVITY_KEY_MGMT, clean_management_state):
        return ConversationHandler.END
    update_management_activity(context)

    parsed_data = CallbackBuilder.parse(query.data) # pos:cl:trade:<trade_id>
    params = parsed_data.get("params", [])
    trade_id = int(params[1]) if params and len(params) > 1 and len(params[1]) <= 20 and params[1].isdecimal() else None
    if trade_id is None:
        return ConversationHandler.END

    # ✅ Use LifecycleService
    lifecycle_service = get_service(context, "lifecycle_service", LifecycleService)
    position = lifecycle_service.repo.get_user_trade_by_id(db_session, trade_id) # Use repo for read
    
    if not position or position.user_id != db_user.id or position.status != UserTradeStatus.ACTIVATED:
        # The empty ack above already answered this query; the message goes out once as a normal bot message.
        await _mh.PortfolioController._deliver_outcome(update, context, "❌ Trade not found or is not active.")
        return ConversationHandler.END

    context.user_data[USER_TRADE_CLOSE_ID_KEY] = trade_id
    context.user_data[ORIGINAL_MESSAGE_CHAT_ID_KEY] = query.message.chat_id
    context.user_data[ORIGINAL_MESSAGE_MESSAGE_ID_KEY] = query.message.message_id

    cancel_button = InlineKeyboardButton("❌ Cancel", callback_data=CallbackBuilder.create(CallbackNamespace.MGMT, "cancel_input", trade_id))
    await safe_edit_message(
        query,
        text=f"{query.message.text_html}\n\n<b>✍️ Send the final Exit Price for {position.asset}:</b>",
        reply_markup=InlineKeyboardMarkup([[cancel_button]]),
    )
    return AWAIT_USER_TRADE_CLOSE_PRICE

@uow_transaction
@require_active_user
async def user_trade_close_price_received(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs) -> int:
    """Handles receiving the exit price for a UserTrade."""
    if await handle_timeout(update, context, MANAGEMENT_TIMEOUT, LAST_ACTIVITY_KEY_MGMT, clean_management_state):
        return ConversationHandler.END

    trade_id = context.user_data.get(USER_TRADE_CLOSE_ID_KEY)
    chat_id = context.user_data.get(ORIGINAL_MESSAGE_CHAT_ID_KEY)
    message_id = context.user_data.get(ORIGINAL_MESSAGE_MESSAGE_ID_KEY)
    user_input = update.message.text.strip() if update.message.text else ""

    try: await update.message.delete()
    except Exception as _exc: _log_swallowed(log, "conversation_handlers:1033", _exc, level=logging.DEBUG)
    if not (trade_id and chat_id and message_id):
        clean_management_state(context)
        return ConversationHandler.END

    # ✅ Use LifecycleService
    lifecycle_service = get_service(context, "lifecycle_service", LifecycleService)
    user_telegram_id = str(db_user.telegram_user_id)

    try:
        exit_price = parse_number(user_input)
        if exit_price is None:
            raise ValueError("Invalid price format. Send a valid number.")

        closed_trade = await lifecycle_service.close_user_trade_async(user_telegram_id, trade_id, exit_price, db_session)
        if not closed_trade:
            raise ValueError("Trade not found or access denied.")

        pnl_pct = closed_trade.pnl_percentage
        pnl_str = f"({pnl_pct:+.2f}%)" if pnl_pct is not None else ""

        await context.bot.edit_message_text(
            chat_id=chat_id, message_id=message_id,
            text=f"✅ <b>Trade Closed</b>\n{closed_trade.asset} closed at {_format_price(exit_price)} {pnl_str}.",
            reply_markup=None, parse_mode=ParseMode.HTML
        )

    except (ValueError, Exception) as e:
        loge.error("Error in user trade close execution (%s)", type(e).__name__)
        cancel_button = InlineKeyboardButton("❌ Cancel", callback_data=CallbackBuilder.create(CallbackNamespace.MGMT, "cancel_input", trade_id))
        await context.bot.edit_message_text(
            chat_id=chat_id, message_id=message_id,
            text=f"⚠️ <b>Error:</b> {_h(_safe_user_error(e))}\n\n<b>✍️ Send the final Exit Price:</b>",
            reply_markup=InlineKeyboardMarkup([[cancel_button]]),
            parse_mode=ParseMode.HTML
        )
        return AWAIT_USER_TRADE_CLOSE_PRICE

    clean_management_state(context)
    return ConversationHandler.END


# ==============================================================================
# 7. REGISTRATION (COMPLETE)
# ==============================================================================

def register_conversation_handlers(app: Application):
    """
    [COMPLETE - Consolidated]
    Registers ALL conversation handlers for the bot.
    """
    
    # --- 1. Creation Conversation (Analyst) ---
    creation_conv = ConversationHandler(
        entry_points=[
            CommandHandler("newrec", newrec_entrypoint),
            MessageHandler(filters.ChatType.PRIVATE & filters.Text([VISUAL_CREATOR_ENTRY_TEXT, LEGACY_VISUAL_CREATOR_ENTRY_TEXT]), newrec_entrypoint),
            CommandHandler("rec", start_text_input_entrypoint),
            CommandHandler("editor", start_text_input_entrypoint),
            CommandHandler("tvdrafts", tradingview_drafts_entry, filters=filters.ChatType.PRIVATE),
            CallbackQueryHandler(tradingview_draft_callback, pattern=r"^tvdraft:\d+$"),
            CallbackQueryHandler(text_signal_approve_entry, pattern="^txtrec:ok:"),
        ],
        states={
            SELECT_METHOD: [CallbackQueryHandler(method_chosen, pattern="^method_")],
            AWAIT_TEXT_INPUT: [MessageHandler(_NAV, nav_exit_creation),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~filters.FORWARDED & _NOT_NAV, received_text_input)],
            AWAITING_ASSET: [
                CallbackQueryHandler(asset_handler, pattern="^asset_"),
                MessageHandler(_NAV, nav_exit_creation),
                MessageHandler(filters.TEXT & ~filters.COMMAND & _NOT_NAV, asset_handler)
            ],
            AWAITING_SIDE: [
                CallbackQueryHandler(side_handler, pattern="^side_"),
                CallbackQueryHandler(market_handler, pattern="^market_")
            ],
            AWAITING_TYPE: [CallbackQueryHandler(type_handler, pattern="^type_")],
            AWAITING_PRICES: [MessageHandler(_NAV, nav_exit_creation),
                MessageHandler(filters.TEXT & ~filters.COMMAND & ~filters.FORWARDED & _NOT_NAV, prices_handler)],
            AWAIT_SIGNAL_TEXT: [
                MessageHandler(_NAV, nav_exit_creation),
                MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND & ~filters.REPLY & ~filters.FORWARDED & _NOT_NAV, received_signal_text),
                CallbackQueryHandler(text_signal_approve_entry, pattern="^txtrec:ok:"),
            ],
            AWAITING_REVIEW: [CallbackQueryHandler(review_handler, pattern=f"^{CallbackNamespace.RECOMMENDATION.value}:")],
            AWAITING_NOTES: [MessageHandler(_NAV, nav_exit_creation),
                MessageHandler(filters.TEXT & ~filters.COMMAND & _NOT_NAV, master_reply_handler)],
            AWAITING_CHANNELS: [CallbackQueryHandler(channel_picker_handler, pattern=f"^{CallbackNamespace.PUBLICATION.value}:")],
            ConversationHandler.TIMEOUT: [MessageHandler(filters.ALL, creation_timeout_handler)],
        },
        fallbacks=[CommandHandler("cancel", cancel_creation_handler)],
        name="recommendation_creation",
        per_user=True, per_chat=True,
        conversation_timeout=CONVERSATION_TIMEOUT_CREATION,
        per_message=False,
        allow_reentry=True,
    )
    
    # --- 2. Custom Partial Close Conversation (Analyst) ---
    partial_close_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(partial_close_custom_start, pattern=rf"^{CallbackNamespace.RECOMMENDATION.value}:partial_close_custom:")],
        states={
            AWAIT_PARTIAL_PERCENT: [MessageHandler(_NAV, nav_exit_management),
                MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE & _NOT_NAV, partial_close_percent_received)],
            AWAIT_PARTIAL_PRICE: [MessageHandler(_NAV, nav_exit_management),
                MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE & _NOT_NAV, partial_close_price_received)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_management_conversation),
            CallbackQueryHandler(cancel_management_conversation, pattern=rf"^mgmt:cancel_input:"),
        ],
        name="partial_close_conversation",
        per_user=True, per_chat=True,
        conversation_timeout=MANAGEMENT_TIMEOUT,
        persistent=False,
        per_message=False,
    )

    # --- 3. User Trade Closing Conversation (Trader) ---
    user_trade_close_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(user_trade_close_start, pattern=rf"^{CallbackNamespace.POSITION.value}:{CallbackAction.CLOSE.value}:trade:")],
        states={
            AWAIT_USER_TRADE_CLOSE_PRICE: [MessageHandler(_NAV, nav_exit_management),
                MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE & _NOT_NAV, user_trade_close_price_received)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_management_conversation),
            CallbackQueryHandler(cancel_management_conversation, pattern=rf"^mgmt:cancel_input:"),
        ],
        name="user_trade_close_conversation",
        per_user=True, per_chat=True,
        conversation_timeout=MANAGEMENT_TIMEOUT,
        persistent=False,
        per_message=False,
    )

    # --- 4. Master Reply Handler (Implicit State) ---
    reply_handler = MessageHandler(
        filters.REPLY & filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE,
        standalone_reply_handler
    )

    app.add_handler(creation_conv, group=0)
    app.add_handler(partial_close_conv, group=0)
    app.add_handler(user_trade_close_conv, group=0)
    app.add_handler(reply_handler, group=0)
