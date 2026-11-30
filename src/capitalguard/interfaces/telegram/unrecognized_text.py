"""Reply to typed private text that no flow wants.

Before this, typed text outside an active flow (New Signal, price prompts, management prompts) got no answer at
all: the last handler returns silently when nothing is pending. The reply must never touch a flow, so it is
decided from a snapshot taken BEFORE any handler runs:

* group -1 records whether a group 0 or group 1 handler (conversations, buttons, commands) would take the
  update, and whether a management prompt is waiting for text;
* group 3 (after every other group) answers only when neither was true.

Any failure while taking the snapshot means "treat as handled": the old silent behavior, never a wrong reply.
"""
import logging
import re

from telegram import Update
from telegram.ext import Application, ContextTypes, MessageHandler, TypeHandler, filters

from .session import KEY_AWAITING_INPUT

log = logging.getLogger(__name__)

SNAPSHOT_KEY = "cg_unrecognized_text_snapshot"
OWNED_GROUPS = (0, 1)
HINT_TEXT = (
    "لم أفهم هذه الرسالة.\n"
    "لتحليل توصية: أعد توجيه رسالة التوصية (أو صورتها) إلى هنا مباشرة.\n"
    "للمساعدة: /help"
)


_NUMBER = re.compile(r"\d+(?:[.,]\d+)?\s*[kK]?")


def looks_like_trade_text(text: str) -> bool:
    """Cheap gate only (the readers decide for real): at least three numbers, so a greeting or a question never
    reaches the AI. A typed message that passes is read exactly like a forwarded one."""
    return len(_NUMBER.findall(text or "")) >= 3


def _is_private_text(update: Update) -> bool:
    message = getattr(update, "message", None)
    chat = getattr(update, "effective_chat", None)
    return bool(
        message is not None
        and getattr(message, "text", None)
        and chat is not None
        and getattr(chat, "type", None) == "private"
    )


def would_be_handled(application, update) -> bool:
    """True when a handler in an owned group would take this update. Fail closed (True) on any error."""
    try:
        for group in OWNED_GROUPS:
            for handler in application.handlers.get(group, []):
                if handler.check_update(update):
                    return True
        return False
    except Exception as exc:
        log.warning("unrecognized_text snapshot failed: error_type=%s", type(exc).__name__)
        return True


async def take_snapshot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        if not _is_private_text(update):
            return
        text = (update.message.text or "").strip()
        pending = bool(context.user_data.get(KEY_AWAITING_INPUT) or context.user_data.get("last_input_state"))
        handled = text.startswith("/") or pending or would_be_handled(context.application, update)
        context.chat_data[SNAPSHOT_KEY] = (update.update_id, handled)
    except Exception as exc:
        log.warning("unrecognized_text snapshot error: error_type=%s", type(exc).__name__)


async def reply_if_unhandled(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        snap = context.chat_data.pop(SNAPSHOT_KEY, None)
        if snap is None or snap[0] != update.update_id or snap[1]:
            return
        if looks_like_trade_text(update.message.text or ""):
            from capitalguard.interfaces.telegram.historical_forwarding_handler import direct_historical_forward_handler

            await direct_historical_forward_handler(update, context)  # same reader, same staging, no channel (unverified source)
            return
        await update.message.reply_text(HINT_TEXT)
    except Exception as exc:
        log.warning("unrecognized_text reply failed: error_type=%s", type(exc).__name__)


def register_unrecognized_text_handler(application: Application) -> None:
    application.add_handler(TypeHandler(Update, take_snapshot), group=-1)
    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & ~filters.FORWARDED & filters.ChatType.PRIVATE,
            reply_if_unhandled,
        ),
        group=3,
    )
