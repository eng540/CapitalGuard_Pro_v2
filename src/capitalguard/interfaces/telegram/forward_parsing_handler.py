# --- START OF FILE src/capitalguard/interfaces/telegram/forward_parsing_handler.py ---

# File: src/capitalguard/interfaces/telegram/forward_parsing_handler.py
# Version: v6.0.3 (Full Production Ready with Critical Fix)
# ✅ THE FIX: (Critical Status Mapping Fix + Full Feature Preservation)
#    - 1. (CRITICAL) إصلاح تعيين الحالة الصحيح في `review_callback_handler`
#    - 2. (PRESERVED) الحفاظ على جميع الوظائف والمنطق (800+ سطر)
#    - 3. (COMPATIBLE) التوافق الكامل مع النظام

import logging
import httpx
import os
import re
import html
import json 
import time
import asyncio
from decimal import Decimal
from typing import Dict, Any, Optional

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, Bot
from telegram.ext import Application, CallbackQueryHandler, ContextTypes, ConversationHandler, MessageHandler, filters
from telegram.constants import ParseMode
from telegram.error import TelegramError, BadRequest

# Infrastructure & Application specific imports
from capitalguard.infrastructure.db.uow import uow_transaction
from capitalguard.interfaces.telegram.helpers import get_service
from capitalguard.interfaces.telegram.auth import require_active_user
from capitalguard.interfaces.telegram.historical_forwarding_handler import historical_forwarding_active
from capitalguard.application.services.creation_service import CreationService
from capitalguard.application.services.trade_service import TradeService
from capitalguard.application.services.image_parsing_service import ImageParsingService 
from capitalguard.interfaces.telegram.keyboards import (
    CallbackBuilder, CallbackNamespace, CallbackAction,
    build_editable_review_card, ButtonTexts, MAIN_MENU_NAV_TEXTS
)
from capitalguard.interfaces.telegram.parsers import parse_number, parse_targets_list, targets_from_structured
from capitalguard.infrastructure.db.models import ParsingAttempt
from capitalguard.infrastructure.db.repository import ParsingRepository
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed


def _h(value) -> str:
    """Escape a value for Telegram HTML parse mode."""
    return html.escape(str(value), quote=True)

log = logging.getLogger(__name__)
loge = logging.getLogger("capitalguard.errors")

# --- Conversation States (Shared) ---
(AWAIT_REVIEW, AWAIT_CORRECTION_VALUE, AWAIT_SAVE_TEMPLATE_CONFIRM) = range(3)

# --- State Keys ---
PARSING_ATTEMPT_ID_KEY = "parsing_attempt_id"
ORIGINAL_PARSED_DATA_KEY = "original_parsed_data"
CURRENT_EDIT_DATA_KEY = "current_edit_data"
EDITING_FIELD_KEY = "editing_field_key"
RAW_FORWARDED_TEXT_KEY = "raw_forwarded_text"
ORIGINAL_MESSAGE_ID_KEY = "parsing_review_message_id"
LAST_ACTIVITY_KEY = "last_activity_management"
FORWARD_AUDIT_DATA_KEY = "forward_audit_data"

# ✅ الثابت البديل لـ MANAGEMENT_TIMEOUT

# Forward review/edit shows validation text to the user. Only these hand-written constants (and the fixed-shape
# target messages) are shown; any other exception text (driver, parser, upstream) is replaced by a fixed line.
_SAFE_FORWARD_VALIDATION = frozenset({
    "Asset symbol cannot be empty.",
    "Side must be LONG or SHORT.",
    "Invalid price format (must be > 0).",
    "Invalid targets format or no valid targets found.",
    "Entry and SL must be positive finite Decimals.",
    "Targets must be a non-empty list.",
    "No valid target prices found.",
    "Targets close percentages must total at most 100.",
    "LONG SL must be < Entry.",
    "SHORT SL must be > Entry.",
    "LONG targets must be > Entry.",
    "SHORT targets must be < Entry.",
})
_SAFE_FORWARD_PATTERN = re.compile(r"Target \d{1,3} (?:invalid format|price invalid)\.")
_GENERIC_FORWARD_ERROR = "تعذّر التحقق من القيمة. راجعها ثم حاول مرة أخرى."
_FORWARD_ERRORS_AR = {
    "Asset symbol cannot be empty.": "أدخل رمز الأصل.",
    "Side must be LONG or SHORT.": "اختر الاتجاه LONG أو SHORT.",
    "Invalid price format (must be > 0).": "أدخل سعراً رقمياً أكبر من صفر.",
    "Invalid targets format or no valid targets found.":
        "أدخل أهدافاً صالحة بصيغة سعر أو سعر@حصة.",
    "Entry and SL must be positive finite Decimals.":
        "أدخل سعر دخول ووقفاً رقميين أكبر من صفر.",
    "Targets must be a non-empty list.": "أضف هدفاً واحداً على الأقل.",
    "No valid target prices found.": "لم يُعثر على أسعار أهداف صالحة.",
    "Targets close percentages must total at most 100.":
        "اضبط حصص الأهداف بين 0% و100% لكل هدف، ومجموعها لا يتجاوز 100%.",
    "LONG SL must be < Entry.": "ضع وقف LONG تحت سعر الدخول.",
    "SHORT SL must be > Entry.": "ضع وقف SHORT فوق سعر الدخول.",
    "LONG targets must be > Entry.": "ضع كل أهداف LONG فوق سعر الدخول.",
    "SHORT targets must be < Entry.": "ضع كل أهداف SHORT تحت سعر الدخول.",
}


def _forward_error_text(exc: BaseException) -> str:
    """Static Arabic text for a failed forward validation.

    Never echoes arbitrary exception text; the internal English validation
    message stays internal and its Arabic action line is shown instead.
    """
    if type(exc) is ValueError:
        msg = str(exc)
        if msg in _FORWARD_ERRORS_AR:
            return _FORWARD_ERRORS_AR[msg]
        if _SAFE_FORWARD_PATTERN.fullmatch(msg):
            return "أدخل سعراً أكبر من صفر لكل هدف."
    return _GENERIC_FORWARD_ERROR


AI_SERVICE_URL = os.getenv("AI_SERVICE_URL")

if not AI_SERVICE_URL:
    log.critical(
        "AI_SERVICE_URL environment variable is not set! Forward parsing will fail."
    )

# --- Helper Functions ---
def _serialize_data_for_db(data: Dict[str, Any]) -> Dict[str, Any]:
    if not data: return {}
    entry = data.get("entry")
    stop_loss = data.get("stop_loss")
    targets = data.get("targets", [])
    return {
        "asset": data.get("asset"), "side": data.get("side"),
        "entry": str(entry) if entry is not None else None,
        "stop_loss": str(stop_loss) if stop_loss is not None else None,
        "targets": [
            {"price": str(t.get("price")) if t.get("price") is not None else "0", "close_percent": t.get("close_percent", 0.0)}
            for t in targets
        ],
        "market": data.get("market"),  # None when not stated: recovery must not read an assumed Futures as stated (M2b)
        "order_type": data.get("order_type", "LIMIT"),
        "notes": data.get("notes"),
        "leverage_x": data.get("leverage_x")
    }


def _hydrate_review_data(raw: Dict[str, Any]) -> Dict[str, Any]:
    """F-71: build review-session data from AI-service JSON or a stored attempt's
    result_data. Targets come from the structured values (no 'price@percent'
    string round-trip), so a null close_percent defaults to 0 and never drops
    its target."""
    out = {
        "asset": raw.get("asset"),
        "side": raw.get("side"),
        "entry": parse_number(raw.get("entry")),
        "stop_loss": parse_number(raw.get("stop_loss")),
        "targets": targets_from_structured(raw.get("targets", [])),
    }
    stated = str(raw.get("market") or "").strip().upper()
    if stated in ("SPOT", "FUTURES"):  # M2b: the market the AI read from the post is kept; absent = not stated (assumed at creation)
        out["market"] = "Spot" if stated == "SPOT" else "Futures"
    return out

def clean_parsing_conversation_state(context: ContextTypes.DEFAULT_TYPE):
    keys_to_pop = [
        PARSING_ATTEMPT_ID_KEY, ORIGINAL_PARSED_DATA_KEY, CURRENT_EDIT_DATA_KEY,
        EDITING_FIELD_KEY, RAW_FORWARDED_TEXT_KEY, ORIGINAL_MESSAGE_ID_KEY,
        LAST_ACTIVITY_KEY, 'fwd_msg_text', 'pending_trade', FORWARD_AUDIT_DATA_KEY,
    ]
    for key in keys_to_pop: context.user_data.pop(key, None)
    user_id = getattr(context, "_user_id", None)
    log.debug(f"Parsing conversation state cleared for user {user_id}.")

async def smart_safe_edit(
    bot: Bot, chat_id: int, message_id: int,
    text: str = None, reply_markup=None, parse_mode: str = ParseMode.HTML
) -> bool:
    """✅ FIXED (Telegram Bounded Retry): up to 3 attempts with 0.25s/0.5s backoff.

    Retry applies ONLY to transient TelegramErrors/Exceptions.
    BadRequest (parse errors, message-not-modified) remains fail-fast as before.
    No DB re-execution is triggered by this retry.
    """
    max_attempts = 3
    backoff_seconds = (0.25, 0.5)

    for attempt in range(max_attempts):
        try:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup,
                parse_mode=parse_mode, disable_web_page_preview=True,
            )
            return True
        except BadRequest as e:
            if "message is not modified" in str(e).lower(): return True
            if "can't parse entities" in str(e).lower() or "unsupported start tag" in str(e).lower():
                log.warning(f"HTML/Markdown parse failed for msg {chat_id}:{message_id}. Retrying with parse_mode=None ({type(e).__name__}).")
                try:
                    clean_text = html.unescape(re.sub(r'<[^>]+>', '', text or ""))
                    await bot.edit_message_text(
                        chat_id=chat_id, message_id=message_id, text=clean_text, reply_markup=reply_markup,
                        parse_mode=None, disable_web_page_preview=True,
                    )
                    return True
                except Exception as e_retry:
                    loge.error(f"Failed to edit message {chat_id}:{message_id} even after retry ({type(e_retry).__name__}).")
                    return False
            loge.warning(f"Handled BadRequest in smart_safe_edit ({type(e).__name__}).")
            return False
        except TelegramError as e:
            if attempt < max_attempts - 1:
                await asyncio.sleep(backoff_seconds[attempt])
                continue
            loge.error(f"TelegramError in smart_safe_edit {chat_id}:{message_id} ({type(e).__name__}).")
            return False
        except Exception as e_other:
            if attempt < max_attempts - 1:
                await asyncio.sleep(backoff_seconds[attempt])
                continue
            loge.error(f"Unexpected error in smart_safe_edit {chat_id}:{message_id} ({type(e_other).__name__}).")
            return False
    return False

# --- Entry Point 1: Text Forward ---
@uow_transaction
@require_active_user
async def forwarded_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs) -> int:
    message = update.message
    if historical_forwarding_active(context):
        log.info("Historical forwarding batch is active; live text parser will not consume the forwarded message.")
        return ConversationHandler.END
    if not message or not message.text or len(message.text) < 10:
        return ConversationHandler.END

    if context.user_data.get(EDITING_FIELD_KEY) \
       or context.user_data.get('rec_creation_draft') \
       or context.user_data.get('awaiting_management_input'):
        log.debug("Forwarded message ignored because another conversation is active.")
        return ConversationHandler.END

    clean_parsing_conversation_state(context)

    if not AI_SERVICE_URL:
        await message.reply_text("❌ Feature unavailable: The analysis service is not configured.")
        return ConversationHandler.END

    original_published_at = None
    channel_info = None
    if getattr(message, "forward_origin", None):
        forward_origin = message.forward_origin
        original_published_at = getattr(forward_origin, "date", None)
        origin_chat = getattr(forward_origin, "chat", None)
        if origin_chat:
            channel_info = {"id": getattr(origin_chat, "id", None), "title": getattr(origin_chat, "title", "Unknown Channel")}
    if not original_published_at:
        await message.reply_html("❌ <b>Error:</b> Please <b>forward</b> the original message, not a copy-paste.")
        clean_parsing_conversation_state(context)
        return ConversationHandler.END

    context.user_data[RAW_FORWARDED_TEXT_KEY] = message.text
    context.user_data[FORWARD_AUDIT_DATA_KEY] = {
        "original_published_at": original_published_at,
        "channel_info": channel_info
    }

    analyzing_message = await message.reply_text("⏳ Analyzing forwarded message...")
    context.user_data[ORIGINAL_MESSAGE_ID_KEY] = analyzing_message.message_id
    user_db_id = db_user.id
    
    parsing_repo = ParsingRepository(db_session)
    attempt = parsing_repo.add_attempt(
        user_id=user_db_id, raw_content=message.text,
        was_successful=False, parser_path_used="pending"
    )
    attempt_id = attempt.id
    context.user_data[PARSING_ATTEMPT_ID_KEY] = attempt_id
    db_session.commit() 

    hydrated_data = None
    final_error_message = "Could not recognize a valid trade signal."
    parser_path_used = "failed"
    latency_ms = 0
    start_time = time.monotonic()

    try:
        log.debug(f"Calling AI Service for user {user_db_id} (Attempt {attempt_id})")
        async with httpx.AsyncClient() as client:
            from capitalguard.application.services.ai_service_auth import ai_service_headers
            response = await client.post(
                AI_SERVICE_URL,
                json={"text": message.text, "user_id": user_db_id},
                timeout=20.0,
                headers=ai_service_headers(),
            )
        
        json_data = response.json()
        latency_ms = json_data.get("latency_ms", int((time.monotonic() - start_time) * 1000))
        
        if response.status_code >= 400:
            log.error(f"AI Service returned HTTP {response.status_code}.")
            final_error_message = f"Error {response.status_code}: Analysis service failed."
        else:
            parser_path_used = json_data.get("parser_path_used", "ai_service")

            if json_data.get("status") == "success" and json_data.get("data"):
                try:
                    raw = json_data["data"]
                    hydrated_data = _hydrate_review_data(raw)
                    trade_service: TradeService = get_service(context, "trade_service", TradeService)
                    
                    # ✅ الإصلاح: استخدام التوقيع الجديد لدالة التحقق
                    trade_service._validate_recommendation_data(
                        side=hydrated_data['side'],
                        entry=hydrated_data['entry'],
                        stop_loss=hydrated_data['stop_loss'],
                        targets=hydrated_data['targets']
                    )
                    
                except (ValueError, TypeError) as e:
                    log.warning(f"AI Service returned invalid data for attempt {attempt_id} ({type(e).__name__}).")
                    final_error_message = "Analysis failed: the service returned unusable data."
                    hydrated_data = None
                except Exception as e:
                    log.error(f"Failed to re-hydrate JSON from AI service ({type(e).__name__}).")
                    final_error_message = "Failed to process valid response from AI."
                    hydrated_data = None
            else:
                final_error_message = "Analysis failed: the service reported an error."  # provider text is never shown, logged or stored

    except httpx.RequestError as e:
        latency_ms = int((time.monotonic() - start_time) * 1000)
        log.error(f"HTTP request to AI Service failed ({type(e).__name__}).")
        final_error_message = "Analysis service is unreachable. Please try again later."
    except Exception as e:
        latency_ms = int((time.monotonic() - start_time) * 1000)
        log.error(f"Critical error during AI service call ({type(e).__name__}).")
        final_error_message = "An unexpected error occurred. Please try again."

    # --- Graceful Degradation ---
    channel_name = channel_info.get("title") if channel_info else "Unknown Channel"
    
    if hydrated_data:
        # --- مسار النجاح ---
        context.user_data[ORIGINAL_PARSED_DATA_KEY] = hydrated_data
        context.user_data[CURRENT_EDIT_DATA_KEY] = hydrated_data.copy()

        parsing_repo.update_attempt(
            attempt_id=attempt_id,
            was_successful=True,
            result_data=_serialize_data_for_db(hydrated_data),
            parser_path_used=parser_path_used,
            latency_ms=latency_ms
        )
        
        keyboard = build_editable_review_card(hydrated_data, channel_name=channel_name)
        await smart_safe_edit(
            context.bot, analyzing_message.chat.id, analyzing_message.message_id,
            text=f"📊 <b>Review Parsed Data</b>\n<b>Source:</b> <code>{_h(channel_name)}</code>\n\nPlease verify the data and choose an action:",
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML
        )
    else:
        # --- مسار الفشل (الانحدار التدريجي) ---
        log.warning(f"Analysis failed for attempt {attempt_id}. Degrading to manual input mode. Error: {final_error_message}")
        parsing_repo.update_attempt(
            attempt_id=attempt_id,
            was_successful=False,
            result_data={"error": final_error_message},
            parser_path_used=parser_path_used,
            latency_ms=latency_ms
        )
        
        # إنشاء مسودة فارغة
        blank_draft = {
            "asset": None, "side": None, "entry": None, "stop_loss": None, "targets": []
        }
        context.user_data[ORIGINAL_PARSED_DATA_KEY] = blank_draft
        context.user_data[CURRENT_EDIT_DATA_KEY] = blank_draft.copy()
        
        keyboard = build_editable_review_card(blank_draft, channel_name=channel_name)
        escaped_error = _h(final_error_message)
        
        await smart_safe_edit(
            context.bot, analyzing_message.chat.id, analyzing_message.message_id,
            text=f"❌ <b>Analysis Failed:</b> <code>{escaped_error}</code>\n\n👇 <b>Please enter the data manually:</b>",
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML
        )

    db_session.commit()
    return AWAIT_REVIEW

# --- Entry Point 2: Image Forward ---
@uow_transaction
@require_active_user
async def forwarded_photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs) -> int:
    message = update.message
    if historical_forwarding_active(context):
        log.info("Historical forwarding batch is active; live image parser will not consume the forwarded message.")
        return ConversationHandler.END
    if not message or not message.photo:
        return ConversationHandler.END

    if context.user_data.get(EDITING_FIELD_KEY) \
       or context.user_data.get('rec_creation_draft') \
       or context.user_data.get('awaiting_management_input'):
        log.debug("Forwarded photo ignored because another conversation is active.")
        return ConversationHandler.END

    clean_parsing_conversation_state(context)

    original_published_at = None
    channel_info = None
    if getattr(message, "forward_origin", None):
        forward_origin = message.forward_origin
        original_published_at = getattr(forward_origin, "date", None)
        origin_chat = getattr(forward_origin, "chat", None)
        if origin_chat:
            channel_info = {"id": getattr(origin_chat, "id", None), "title": getattr(origin_chat, "title", "Unknown Channel")}
    if not original_published_at:
        await message.reply_html("❌ <b>Error:</b> Please <b>forward</b> the original message, not a copy-paste.")
        clean_parsing_conversation_state(context)
        return ConversationHandler.END
        
    photo = message.photo[-1]
    file_id = photo.file_id
    user_db_id = db_user.id
    
    context.user_data[RAW_FORWARDED_TEXT_KEY] = f"image_file_id:{file_id}"
    context.user_data[FORWARD_AUDIT_DATA_KEY] = {
        "original_published_at": original_published_at,
        "channel_info": channel_info
    }

    analyzing_message = await message.reply_text("⏳ Analyzing forwarded image (this may take a moment)...")
    context.user_data[ORIGINAL_MESSAGE_ID_KEY] = analyzing_message.message_id
    
    parsing_repo = ParsingRepository(db_session)
    attempt = parsing_repo.add_attempt(
        user_id=user_db_id,
        raw_content=f"image_file_id:{file_id}",
        was_successful=False,
        parser_path_used="pending"
    )
    attempt_id = attempt.id
    context.user_data[PARSING_ATTEMPT_ID_KEY] = attempt_id
    db_session.commit()

    hydrated_data = None
    parsing_result_json = None
    final_error_message = "Could not recognize a valid trade signal from the image."
    parser_path_used = "failed"
    latency_ms = 0
    start_time = time.monotonic()

    try:
        # ✅ استدعاء خدمة تحليل الصور الحقيقية مع AI
        img_parser_service = get_service(context, "image_parsing_service", ImageParsingService)
        parsing_result_json = await img_parser_service.parse_image_from_file_id(user_db_id, file_id)
        latency_ms = parsing_result_json.get("latency_ms", int((time.monotonic() - start_time) * 1000))
        parser_path_used = parsing_result_json.get("parser_path_used", "vision")

        if parsing_result_json.get("status") == "success" and parsing_result_json.get("data"):
            try:
                raw = parsing_result_json["data"]
                hydrated_data = _hydrate_review_data(raw)
                trade_service: TradeService = get_service(context, "trade_service", TradeService)
                
                # ✅ الإصلاح: استخدام التوقيع الجديد لدالة التحقق
                trade_service._validate_recommendation_data(
                    side=hydrated_data['side'],
                    entry=hydrated_data['entry'],
                    stop_loss=hydrated_data['stop_loss'],
                    targets=hydrated_data['targets']
                )
                
            except (ValueError, TypeError) as e:
                log.warning(f"AI Service (Image) returned invalid data for attempt {attempt_id} ({type(e).__name__}).")
                final_error_message = "Analysis failed: the service returned unusable data."
                hydrated_data = None
            except Exception as e:
                log.error(f"Failed to re-hydrate JSON from AI service (Image) ({type(e).__name__}).")
                final_error_message = "Failed to process valid response from AI."
                hydrated_data = None
        elif parsing_result_json.get("error_code") == "image_service_not_configured":
            final_error_message = "خدمة تحليل الصور غير مهيأة حاليًا؛ لم تُقرأ الصورة."
        else:
            final_error_message = "Image analysis failed: the service reported an error."  # provider text is never shown, logged or stored

    except Exception as e:
        latency_ms = int((time.monotonic() - start_time) * 1000)
        log.error(f"Critical error during image parsing ({type(e).__name__}).")
        final_error_message = "An unexpected error occurred. Please try again."

    # --- Graceful Degradation ---
    channel_name = channel_info.get("title") if channel_info else "Unknown Channel"
    
    if hydrated_data:
        # --- مسار النجاح ---
        context.user_data[ORIGINAL_PARSED_DATA_KEY] = hydrated_data
        context.user_data[CURRENT_EDIT_DATA_KEY] = hydrated_data.copy()

        parsing_repo.update_attempt(
            attempt_id=attempt_id,
            was_successful=True,
            result_data=_serialize_data_for_db(hydrated_data),
            parser_path_used=parser_path_used,
            latency_ms=latency_ms
        )
        
        keyboard = build_editable_review_card(hydrated_data, channel_name=channel_name)
        await smart_safe_edit(
            context.bot, analyzing_message.chat.id, analyzing_message.message_id,
            text=f"📊 <b>Review Parsed Image Data</b>\n<b>Source:</b> <code>{_h(channel_name)}</code>\n\nPlease verify the data and choose an action:",
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML
        )
    else:
        # --- مسار الفشل (الانحدار التدريجي) ---
        log.warning(f"Image Analysis failed for attempt {attempt_id}. Degrading to manual input mode. Error: {final_error_message}")
        parsing_repo.update_attempt(
            attempt_id=attempt_id,
            was_successful=False,
            result_data={"error": final_error_message},
            parser_path_used=parser_path_used,
            latency_ms=latency_ms
        )
        
        blank_draft = {
            "asset": None, "side": None, "entry": None, "stop_loss": None, "targets": []
        }
        context.user_data[ORIGINAL_PARSED_DATA_KEY] = blank_draft
        context.user_data[CURRENT_EDIT_DATA_KEY] = blank_draft.copy()
        
        keyboard = build_editable_review_card(blank_draft, channel_name=channel_name)
        escaped_error = _h(final_error_message)
        
        await smart_safe_edit(
            context.bot, analyzing_message.chat.id, analyzing_message.message_id,
            text=f"❌ <b>Image Analysis Failed:</b> <code>{escaped_error}</code>\n\n👇 <b>Please enter the data manually:</b>",
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML
        )

    db_session.commit()
    return AWAIT_REVIEW

# --- Helper: Record Corrections ---
async def _record_correction_local(
    db_session,
    attempt_id: int, 
    corrected_data: Dict[str, Any], 
    original_data: Optional[Dict[str, Any]]
):
    if not attempt_id or original_data is None:
        log.warning("record_correction_local skipped: missing data.")
        return
    diff = {}
    keys = set(original_data.keys()) | set(corrected_data.keys())
    def norm(v):
        if isinstance(v, Decimal): return str(v)
        if isinstance(v, list):
            try:
                return sorted([(str(t['price']), t.get('close_percent', 0.0)) for t in v])
            except Exception: return v
        return v
    for k in keys:
        norm_old = norm(original_data.get(k))
        norm_new = norm(corrected_data.get(k))
        if norm_old != norm_new:
            diff[k] = {
                "old": _serialize_data_for_db(original_data).get(k), 
                "new": _serialize_data_for_db(corrected_data).get(k)
            }
    if not diff:
        log.info(f"No differences to record for correction on attempt {attempt_id}.")
        return
    try:
        parsing_repo = ParsingRepository(db_session)
        parsing_repo.update_attempt(
            attempt_id=attempt_id, 
            was_corrected=True, 
            corrections_diff=diff
        )
        db_session.commit()
        log.info(f"Recorded correction locally for attempt {attempt_id}")
    except Exception as e:
        log.error(f"Failed to record correction locally ({type(e).__name__}).")
        db_session.rollback()

# --- Review Callback Handler ---
@uow_transaction
@require_active_user
async def review_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    query = update.callback_query
    _answered = False
    async def _answer_once(*a, **k):
        nonlocal _answered
        if not _answered:
            _answered = True
            await query.answer(*a, **k)

    callback_data = CallbackBuilder.parse(query.data)
    action = callback_data.get('action')
    params = callback_data.get('params', [])
    current_data = context.user_data.get(CURRENT_EDIT_DATA_KEY)
    original_message_id = context.user_data.get(ORIGINAL_MESSAGE_ID_KEY)
    audit_data = context.user_data.get(FORWARD_AUDIT_DATA_KEY)
    
    if not (current_data and original_message_id and audit_data):
        # Recovery logic
        attempt_id = context.user_data.get(PARSING_ATTEMPT_ID_KEY)
        if not original_message_id and query.message:
            original_message_id = query.message.message_id
        if attempt_id and original_message_id:
            try:
                attempt = db_session.get(ParsingAttempt, attempt_id)
                if attempt and getattr(attempt, "result_data", None):
                    raw = attempt.result_data
                    restored = _hydrate_review_data(raw)
                    _staged = {CURRENT_EDIT_DATA_KEY: restored, ORIGINAL_PARSED_DATA_KEY: restored,
                               FORWARD_AUDIT_DATA_KEY: {"channel_info": {"title": "Unknown (Recovered)"}},
                               ORIGINAL_MESSAGE_ID_KEY: original_message_id}
                    if getattr(attempt, "raw_content", None):
                        _staged[RAW_FORWARDED_TEXT_KEY] = attempt.raw_content
                    log.info(f"Successfully recovered session for user {update.effective_user.id} from attempt {attempt_id}")
                    # F-71: show the restored card again and require explicit
                    # confirmation instead of acting on the stale button press
                    # with silently rebuilt data.
                    keyboard = build_editable_review_card(restored, channel_name="Unknown (Recovered)")
                    _redrawn = await smart_safe_edit(
                        context.bot, query.message.chat.id, query.message.message_id,
                        text="📊 <b>Session recovered</b>\n<b>Source:</b> <code>Unknown (Recovered)</code>\n\nThe parsed data was restored from the saved attempt. Please verify it and choose an action again:",
                        reply_markup=keyboard,
                        parse_mode=ParseMode.HTML
                    )
                    if _redrawn is False:
                        await _answer_once("تعذّر عرض المراجعة المستعادة؛ اضغط الزر من جديد.", show_alert=True)
                        return AWAIT_REVIEW
                    context.user_data.update(_staged)
                    await _answer_once()
                    return AWAIT_REVIEW
                else:
                    raise ValueError("Attempt not found or has no result data.")
            except Exception as e_recover:
                log.error(f"Failed to recover session from DB for attempt {attempt_id} ({type(e_recover).__name__}).")
                await _answer_once("انتهت جلسة المراجعة القديمة. أعد توجيه الرسالة الأصلية للبدء من جديد.", show_alert=True)
                clean_parsing_conversation_state(context)
                return ConversationHandler.END
        else:
            await _answer_once("انتهت جلسة المراجعة القديمة. أعد توجيه الرسالة الأصلية للبدء من جديد.", show_alert=True)
            clean_parsing_conversation_state(context)
            return ConversationHandler.END

    if action != CallbackAction.EDIT_FIELD.value:
        await _answer_once()
    # Handle actions
    if action in (CallbackAction.CONFIRM.value, CallbackAction.WATCH_CHANNEL.value):
        trade_service: TradeService = get_service(context, "trade_service", TradeService)
        attempt_id = context.user_data.get(PARSING_ATTEMPT_ID_KEY)
        original_data = context.user_data.get(ORIGINAL_PARSED_DATA_KEY)
        raw_text = context.user_data.get(RAW_FORWARDED_TEXT_KEY)
        was_corrected = (original_data != current_data)

        # ✅✅✅ الإصلاح الحاسم: تعيين الحالة بشكل صحيح
        status_to_set = "PENDING_ACTIVATION" if action == CallbackAction.CONFIRM.value else "WATCHLIST"
        action_verb = "Activated" if status_to_set == "PENDING_ACTIVATION" else "Added to Watchlist"

        try:
            # ✅ الإصلاح: استخدام التوقيع الجديد لدالة التحقق
            trade_service._validate_recommendation_data(
                side=current_data['side'],
                entry=current_data['entry'],
                stop_loss=current_data['stop_loss'],
                targets=current_data['targets']
            )
        except ValueError as e:
            error_text = f"❌ <b>Error saving trade:</b> {_h(_forward_error_text(e))}"
            await smart_safe_edit(context.bot, query.message.chat.id, original_message_id,
                               text=error_text, reply_markup=None, parse_mode=ParseMode.HTML)
            return AWAIT_REVIEW

        try:
            original_published_at_dt = audit_data.get("original_published_at")
            
            if action == CallbackAction.WATCH_CHANNEL.value:
                # M3: WATCH creates a tracked item outside the portfolio.
                result = await trade_service.create_watch_from_review_async(
                    user_id=str(db_user.telegram_user_id), trade_data=current_data, original_text=raw_text,
                    original_published_at=original_published_at_dt,
                    channel_info=audit_data.get("channel_info") if audit_data else None, db_session=db_session,
                )
            else:
                result = await trade_service.create_trade_from_forwarding_async(
                    user_id=str(db_user.telegram_user_id),
                    trade_data=current_data,
                    original_text=raw_text,
                    db_session=db_session,
                    status_to_set=status_to_set,  # ✅ استخدام الحالة الصحيحة
                    original_published_at=original_published_at_dt, 
                    channel_info=audit_data.get("channel_info") if audit_data else None
                )
        except Exception as e:
            log.error(f"Error calling create_trade_from_forwarding_async ({type(e).__name__}).")
            await smart_safe_edit(context.bot, query.message.chat.id, original_message_id,
                                  text="❌ Error saving trade. Please try again later.", reply_markup=None)
            clean_parsing_conversation_state(context)
            return ConversationHandler.END

        if attempt_id and was_corrected:
            log.debug(f"Recording correction for attempt {attempt_id} locally...")
            await _record_correction_local(db_session, attempt_id, current_data, original_data)
        
        if result.get('success'):
            success_msg = f"✅ <b>Trade #{_h(result['trade_id'])}</b> for <b>{_h(result['asset'])}</b> {_h(action_verb)} successfully!"
            await smart_safe_edit(context.bot, query.message.chat.id, original_message_id, text=success_msg, reply_markup=None)
            
            template_used_initially = False
            if attempt_id:
                try:
                    attempt = db_session.get(ParsingAttempt, attempt_id)
                    if attempt:
                        template_used_initially = bool(attempt.used_template_id)
                except Exception as e:
                    log.error(f"Error checking template usage for suggestion on attempt {attempt_id} ({type(e).__name__}).")

            if was_corrected and not template_used_initially:
                try:
                    from capitalguard.interfaces.telegram.keyboards import build_confirmation_keyboard
                    confirm_kb = build_confirmation_keyboard(
                        CallbackNamespace.SAVE_TEMPLATE, attempt_id,
                        confirm_text="💾 Yes, Save Format", cancel_text="🚫 No, Thanks"
                    )
                    await context.bot.send_message(
                        chat_id=query.message.chat.id,
                        text="You corrected the parsed data.\nSave this message format as a personal template?",
                        reply_markup=confirm_kb
                    )
                except Exception as _e_tpl:
                    log.error("Failed to send template suggestion prompt (%s)", type(_e_tpl).__name__)
            
            clean_parsing_conversation_state(context)
            return ConversationHandler.END
        else:
            error_text = f"❌ <b>Error saving trade:</b> {_h(result.get('error', 'Unknown'))}"
            await smart_safe_edit(context.bot, query.message.chat.id, original_message_id, text=error_text, reply_markup=None, parse_mode=ParseMode.HTML)
            clean_parsing_conversation_state(context)
            return ConversationHandler.END

    elif action == CallbackAction.EDIT_FIELD.value:
        if not params:
            await _answer_once("زر تحرير غير صالح؛ افتح البطاقة من جديد.", show_alert=True)
            return AWAIT_REVIEW
        field_to_edit = params[0]
        prompts = {
            "asset": "✍️ Send the correct Asset symbol (e.g., BTCUSDT):",
            "side": "↔️ Send the correct Side (LONG or SHORT):",
            "entry": "💰 Send the correct Entry price:",
            "stop_loss": "🛑 Send the correct Stop Loss price:",
            "targets": "🎯 Send the correct Targets (e.g., 61k 62k@50):",
            "leverage": "⚖️ Send the Leverage as an integer 1-125 (e.g., 20), or 'none' to clear it:",
        }
        prompt_text = prompts.get(field_to_edit, f"Send the new value for '{_h(field_to_edit)}':")
        if field_to_edit == "targets":
            _cur = (context.user_data.get(CURRENT_EDIT_DATA_KEY) or {}).get("targets") or []
            _lines = []
            for _i, _t in enumerate(_cur, 1):
                _share = _t.get("close_percent") if isinstance(_t, dict) else None
                _price = _t.get("price") if isinstance(_t, dict) else _t
                _lines.append(f"TP{_i}: {_price}" + (f"@{_share}%" if _share is not None else ""))
            # Paginated within Telegram's 4096 limit, whole lines only.
            _chunk = "الأهداف الحالية كاملة:"
            try:
                for _line in _lines:
                    if len(_chunk) + len(_line) + 1 > 3500:
                        await context.bot.send_message(query.message.chat.id, _chunk)
                        _chunk = _line
                    else:
                        _chunk += "\n" + _line
                if _lines:
                    await context.bot.send_message(query.message.chat.id, _chunk)
            except Exception:
                await _answer_once("تعذّر إرسال الأهداف كاملة؛ اضغط الزر من جديد.", show_alert=True)
                return AWAIT_REVIEW
        cancel_edit_button = InlineKeyboardButton(
            ButtonTexts.CANCEL + " Edit",
            callback_data=CallbackBuilder.create(CallbackNamespace.FORWARD_PARSE, CallbackAction.CANCEL, "edit")
        )
        input_keyboard = InlineKeyboardMarkup([[cancel_edit_button]])
        try:
            _ok = await smart_safe_edit(
                context.bot, query.message.chat.id, original_message_id,
                text=f"📝 <b>Editing Field: {_h(field_to_edit.replace('_',' ').title())}</b>\n\n{prompt_text}",
                reply_markup=input_keyboard
            )
        except Exception:
            _ok = False
        if _ok is False:
            await _answer_once("تعذّر عرض موجه التحرير؛ اضغط الزر من جديد.", show_alert=True)
            return AWAIT_REVIEW
        await _answer_once()
        context.user_data[EDITING_FIELD_KEY] = field_to_edit
        return AWAIT_CORRECTION_VALUE

    elif action == CallbackAction.CANCEL.value:
        await smart_safe_edit(context.bot, query.message.chat.id, original_message_id, text="❌ Operation cancelled.", reply_markup=None)
        clean_parsing_conversation_state(context)
        return ConversationHandler.END

    log.warning(f"Unhandled callback action in review state: {action} from data: {query.data}")
    return AWAIT_REVIEW

# Static labels only: field_to_edit comes from callback data and is never echoed.
_EDIT_FIELD_LABELS = {
    "asset": "Asset",
    "side": "Side",
    "entry": "Entry",
    "stop_loss": "Stop Loss",
    "targets": "Targets",
    "leverage": "Leverage",
}

# --- Correction Value Handler ---
@uow_transaction
@require_active_user
async def correction_value_handler(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs) -> int:
    field_to_edit = context.user_data.get(EDITING_FIELD_KEY)
    current_data = context.user_data.get(CURRENT_EDIT_DATA_KEY)
    original_message_id = context.user_data.get(ORIGINAL_MESSAGE_ID_KEY)
    audit_data = context.user_data.get(FORWARD_AUDIT_DATA_KEY)
    user_input = update.message.text.strip() if update.message and update.message.text else ""
    try: await update.message.delete()
    except Exception as _exc: _log_swallowed(log, "forward_parsing_handler:710", _exc, level=logging.DEBUG)
    if not (field_to_edit and current_data and original_message_id and audit_data):
        log.warning(f"Correction value handler called with invalid state for user {update.effective_user.id}.")
        clean_parsing_conversation_state(context)
        return ConversationHandler.END
    try:
        validated = False
        temp_data = current_data.copy()
        if field_to_edit == "asset":
            new_asset = user_input.upper()
            if not new_asset: raise ValueError("Asset symbol cannot be empty.")
            temp_data['asset'] = new_asset
            validated = True
        elif field_to_edit == "side":
            side_upper = user_input.upper()
            if side_upper in ["LONG", "SHORT"]:
                temp_data['side'] = side_upper
                validated = True
            else: raise ValueError("Side must be LONG or SHORT.")
        elif field_to_edit in ["entry", "stop_loss"]:
            price = parse_number(user_input)
            if price is None or price <= 0: raise ValueError("Invalid price format (must be > 0).")
            temp_data[field_to_edit] = price
            validated = True
        elif field_to_edit == "targets":
            tokens = re.split(r'[\s\n,]+', user_input)
            targets = parse_targets_list(tokens)
            if not targets: raise ValueError("Invalid targets format or no valid targets found.")
            temp_data['targets'] = targets
            validated = True
        elif field_to_edit == "leverage":
            # strict_leverage is the only accepted rule (integer 1..125, no truncation); anything
            # else is rejected here so the value is re-asked, and 'none' clears the field. Never guessed.
            from capitalguard.interfaces.telegram.leverage_text import strict_leverage
            if user_input.strip().lower() in {"none", "clear", "-", "بدون", "لا"}:
                temp_data['leverage_x'] = None
                validated = True
            else:
                lev = strict_leverage(user_input)
                if lev is None: raise ValueError("Leverage must be an integer between 1 and 125.")
                temp_data['leverage_x'] = lev
                validated = True
        
        if validated:
            trade_service = get_service(context, "trade_service", TradeService)
            temp_data.setdefault('side', current_data.get('side', 'LONG'))
            temp_data.setdefault('entry', current_data.get('entry', Decimal('1')))
            temp_data.setdefault('stop_loss', current_data.get('stop_loss', Decimal('0.5')))
            temp_data.setdefault('targets', current_data.get('targets', [{"price":Decimal('2'), "close_percent":100}]))
            
            # the leverage edit field stores under its model name, leverage_x
            if field_to_edit == "leverage":
                current_data['leverage_x'] = temp_data['leverage_x']
            else:
                current_data[field_to_edit] = temp_data[field_to_edit]
            log.info(f"Field '{field_to_edit}' corrected successfully by user {update.effective_user.id}")
            context.user_data.pop(EDITING_FIELD_KEY, None)
            
            channel_name = audit_data.get("channel_info", {}).get("title", "Unknown Channel")
            keyboard = build_editable_review_card(current_data, channel_name=channel_name)
            await smart_safe_edit(
                context.bot, update.effective_chat.id, original_message_id,
                text=f"✅ Value updated.\nPlease review again:\n<b>Source:</b> <code>{_h(channel_name)}</code>",
                reply_markup=keyboard,
                parse_mode=ParseMode.HTML
            )
            return AWAIT_REVIEW
        else:
            raise ValueError("Internal validation failed for the edited field.")
    except ValueError as e:
        cancel_edit_button = InlineKeyboardButton(
            ButtonTexts.CANCEL + " Edit",
            callback_data=CallbackBuilder.create(CallbackNamespace.FORWARD_PARSE, CallbackAction.CANCEL, "edit")
        )
        error_text = f"⚠️ <b>Invalid Input:</b> {_h(_forward_error_text(e))}\nPlease try again for <b>{_h(_EDIT_FIELD_LABELS.get(field_to_edit, 'this field'))}</b> or cancel:"
        await smart_safe_edit(
            context.bot, update.effective_chat.id, original_message_id,
            text=error_text,
            reply_markup=InlineKeyboardMarkup([[cancel_edit_button]]),
            parse_mode=ParseMode.HTML
        )
        return AWAIT_CORRECTION_VALUE
    except Exception as e:
        clean_parsing_conversation_state(context)
        return ConversationHandler.END

# --- Save Template Confirmation Handler ---
@uow_transaction
@require_active_user
async def save_template_confirm_handler(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    query = update.callback_query
    _answered = False
    async def _answer_once(*a, **k):
        nonlocal _answered
        if not _answered:
            _answered = True
            await query.answer(*a, **k)
    callback_data = CallbackBuilder.parse(query.data)
    action = callback_data.get('action')
    params = callback_data.get('params', [])
    attempt_id = int(params[0]) if params and isinstance(params[0], str) and len(params[0]) <= 20 and params[0].isdecimal() else None
    await _answer_once()
    try:
        await smart_safe_edit(context.bot, query.message.chat.id, query.message.message_id, text=query.message.text_html, reply_markup=None)
    except Exception as _exc: _log_swallowed(log, "forward_parsing_handler:792", _exc, level=logging.DEBUG)
    if action == CallbackAction.CONFIRM.value and attempt_id:
        log.debug(f"User confirmed saving template for attempt {attempt_id}. Saving locally.")
        try:
            parsing_repo = ParsingRepository(db_session)
            attempt = parsing_repo.session.get(ParsingAttempt, attempt_id)
            if not attempt:
                raise ValueError("Attempt ID not found.")
            if not attempt.was_corrected or attempt.user_id != db_user.id:
                raise ValueError("Invalid suggestion request (not corrected or wrong user).")
            template_name = f"User {db_user.id} Suggestion (Attempt {attempt_id})"
            raw_content_display = attempt.raw_content
            if raw_content_display.startswith("http") or raw_content_display.startswith("image_file_id:"):
                raw_content_display = f"[Image Content: {raw_content_display}]"
            pattern_placeholder = (
                f"# REVIEW NEEDED: Source Attempt ID {attempt.id}\n"
                f"# User ID: {db_user.id}\n"
                f"# Corrections:\n{json.dumps(attempt.corrections_diff, indent=2)}\n\n"
                f"# --- Original Content ---\n{raw_content_display}"
            )
            new_template = parsing_repo.add_template(
                name=template_name,
                pattern_type="regex_review_needed",
                pattern_value=pattern_placeholder,
                analyst_id=db_user.id,
                is_public=False,
                stats={"source_attempt_id": attempt.id}
            )
            db_session.commit()
            await query.message.reply_text(f"✅ Template suggestion (ID: {new_template.id}) submitted for review.")
        except Exception as e:
            log.error(f"Error saving template suggestion from attempt {attempt_id} ({type(e).__name__}).")
            await query.message.reply_text("❌ Error submitting template suggestion. Please try again.")
            db_session.rollback()
    else:
        await query.message.reply_text("ℹ️ Template suggestion discarded.")
    await _answer_once()
    return ConversationHandler.END

# --- Historical Forward Isolation ---
async def suppress_forwarded_live_fallback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """End stale live parsing silently; Group 0 already stages the forward historically."""
    clean_parsing_conversation_state(context)
    log.info("Suppressed forwarded message from stale live parser conversation; historical router owns the update.")
    return ConversationHandler.END

# --- Cancel Conversation ---
async def cancel_parsing_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message_text = "❌ Operation cancelled."
    target_chat_id = update.effective_chat.id if update.effective_chat else None
    target_message_id = context.user_data.get(ORIGINAL_MESSAGE_ID_KEY)
    if update.callback_query:
        await update.callback_query.answer()
        if not target_message_id and update.callback_query.message:
            target_message_id = update.callback_query.message.message_id
    clean_parsing_conversation_state(context)
    try:
        if target_message_id and target_chat_id:
            await smart_safe_edit(context.bot, target_chat_id, target_message_id, text=message_text, reply_markup=None)
        elif update.message:
            await update.message.reply_text(message_text)
        elif target_chat_id:
            await context.bot.send_message(chat_id=target_chat_id, text=message_text)
    except Exception:
        log.debug("Failed to send cancel confirmation; ignoring.")
    return ConversationHandler.END

async def nav_exit_parsing(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Main-menu navigation ends the correction-value dialogue.

    This conversation lives in group 1, so the group-0 commands.py
    navigation handler has already navigated before this runs: dispatching
    again would navigate twice. What remained was the swallow — the
    correction handler matched the label as typed input, deleted the
    message, and could store it as the edited field (e.g. asset). Same
    cleanup and review-card retirement as explicit cancel, without a
    cancellation reply; the callback-only review state is untouched.
    """
    target_chat_id = update.effective_chat.id if update.effective_chat else None
    target_message_id = context.user_data.get(ORIGINAL_MESSAGE_ID_KEY)
    clean_parsing_conversation_state(context)
    if target_message_id and target_chat_id:
        await smart_safe_edit(context.bot, target_chat_id, target_message_id,
                              text="❌ Operation cancelled.", reply_markup=None)
    return ConversationHandler.END

# --- Registration ---
async def expired_forward_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query is not None:
        await query.answer("انتهت جلسة المراجعة القديمة. أعد توجيه الرسالة الأصلية للبدء من جديد.", show_alert=True)


def register_forward_parsing_handlers(app: Application):
    _pat = f"^{CallbackNamespace.FORWARD_PARSE.value}:"
    app.add_handler(ConversationHandler(
        entry_points=[CallbackQueryHandler(review_callback_handler, pattern=_pat)],
        states={
            AWAIT_REVIEW: [CallbackQueryHandler(review_callback_handler, pattern=_pat)],
            AWAIT_CORRECTION_VALUE: [
                MessageHandler(filters.Text(list(MAIN_MENU_NAV_TEXTS)) & ~filters.FORWARDED, nav_exit_parsing),
                MessageHandler(filters.TEXT & ~filters.COMMAND
                               & ~filters.Text(list(MAIN_MENU_NAV_TEXTS)), correction_value_handler),
                CallbackQueryHandler(review_callback_handler, pattern=_pat),
            ],
        },
        fallbacks=[CallbackQueryHandler(cancel_parsing_conversation, pattern=_pat)],
        # Named so inline navigation can end the armed correction-value
        # state (handler_flow.end_dialogues_for_inline_nav); the
        # callback-only review state is not a nav dialogue.
        name="forward_parse_review",
        per_message=False,
    ), group=1)
    # Keep the independent saved-template callback for already delivered buttons.
    app.add_handler(CallbackQueryHandler(
        save_template_confirm_handler,
        pattern=f"^{CallbackNamespace.SAVE_TEMPLATE.value}:"
    ), group=1)

# --- END OF FILE ---
