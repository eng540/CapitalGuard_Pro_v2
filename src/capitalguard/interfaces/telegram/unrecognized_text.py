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
import time

from telegram import ReplyParameters, Update
from telegram.ext import Application, ApplicationHandlerStop, CommandHandler, ContextTypes, MessageHandler, TypeHandler, filters

from .session import KEY_AWAITING_INPUT

log = logging.getLogger(__name__)

SNAPSHOT_KEY = "cg_unrecognized_text_snapshot"
OWNED_GROUPS = (0, 1)
AUDIT_TEXT_UNTIL = "cg_audit_text_until"
HINT_TEXT = (
    "لم أتعرّف على طلب في هذه الرسالة، فلم يُنشأ ولم يُحفظ شيء.\n"
    "لتحليل توصية: أعد توجيه رسالة التوصية (أو صورتها) من قناتها الأصلية إلى هنا مباشرة.\n"
    "لإنشاء توصية جديدة (للمحلل): ألصق نصها هنا أو استخدم /newrec.\n"
    "للمساعدة بحسب دورك: /help"
)


_NUMBER = re.compile(r"\d+(?:[.,]\d+)?\s*[kK]?")
_TRADE_WORD = re.compile(
    r"\b(?:long|short|buy|sell|entry|enter|stop|sl|tp\d*|target|targets|tgt)\b|شراء|بيع|لونج|شورت|دخول|الدخول|وقف|ستوب|هدف|الهدف|اهداف|أهداف",
    re.IGNORECASE,
)
_RATE: dict = {}  # user id -> recent typed-read timestamps (in memory; per process)
RATE_PER_MINUTE, RATE_PER_HOUR = 5, 60


def looks_like_trade_text(text: str) -> bool:
    """Cheap gate only (the readers decide for real): at least three numbers AND a trade word (side, entry, stop or
    target). A greeting, a question or a list of numbers never reaches the AI."""
    t = text or ""
    return len(_NUMBER.findall(t)) >= 3 and bool(_TRADE_WORD.search(t))


def typed_read_allowed(user_id, now: float | None = None) -> bool:
    """Per-user cap on AI reads of typed text: 5 a minute, 60 an hour. Counts only reads that were allowed."""
    now = time.monotonic() if now is None else now
    hits = [t for t in _RATE.get(user_id, []) if now - t < 3600]
    if len(hits) >= RATE_PER_HOUR or sum(1 for t in hits if now - t < 60) >= RATE_PER_MINUTE:
        _RATE[user_id] = hits
        return False
    hits.append(now)
    _RATE[user_id] = hits
    if len(_RATE) > 5000:
        _RATE.pop(next(iter(_RATE)))
    return True


_PHOTO_DAY: dict = {}   # user id -> recent photo-read timestamps (daily cap, in memory per process)
_NOTICE: dict = {}      # user id -> last time the "limited" notice was shown
PHOTO_PER_DAY = 40
NOTICE_WINDOW = 60.0


def photo_read_decision(user_id, now: float | None = None) -> str:
    """"ok" | "notice" | "silent". Counted BEFORE the AI call and keyed by user id, so an album (one update per photo)
    cannot bypass it. The minute/hour caps are the typed-text ones; the day cap is 40 reads. The "limited" notice is
    shown at most once per minute: further photos in the same burst get nothing extra."""
    now = time.monotonic() if now is None else now
    day = [t for t in _PHOTO_DAY.get(user_id, []) if now - t < 86400]
    _PHOTO_DAY[user_id] = day
    if len(day) >= PHOTO_PER_DAY or not typed_read_allowed(user_id, now):
        if now - _NOTICE.get(user_id, -1e9) >= NOTICE_WINDOW:
            _NOTICE[user_id] = now
            return "notice"
        return "silent"
    day.append(now)
    if len(_PHOTO_DAY) > 5000:
        _PHOTO_DAY.pop(next(iter(_PHOTO_DAY)))
    return "ok"


_HINTS: dict = {}  # user id -> recent hint timestamps
HINTS_PER_MINUTE = 3


def hint_decision(user_id, now: float | None = None) -> str:
    """"ok" | "notice" | "silent" for the not-understood hint: 3 a minute per user, then one short notice per minute and
    silence (eight rapid test messages used to get eight identical replies)."""
    now = time.monotonic() if now is None else now
    recent = [t for t in _HINTS.get(user_id, []) if now - t < 60]
    if len(recent) < HINTS_PER_MINUTE:
        recent.append(now)
        _HINTS[user_id] = recent
        return "ok"
    _HINTS[user_id] = recent
    last = _NOTICE.get(("hint", user_id), -1e9)
    if now - last >= NOTICE_WINDOW:
        _NOTICE[("hint", user_id)] = now
        return "notice"
    return "silent"


def _is_private_photo(update: Update) -> bool:
    message = getattr(update, "message", None)
    chat = getattr(update, "effective_chat", None)
    return bool(message is not None and getattr(message, "photo", None) and chat is not None
                and getattr(chat, "type", None) == "private")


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
        if not (_is_private_text(update) or _is_private_photo(update)):
            return
        text = (update.message.text or "").strip()
        if (text and not text.startswith('/') and not getattr(update.message, 'forward_origin', None)
                and context.chat_data.get(AUDIT_TEXT_UNTIL, 0) > time.monotonic()):
            context.chat_data.pop(AUDIT_TEXT_UNTIL, None)
            context.chat_data.pop(SNAPSHOT_KEY, None)
            try:
                if typed_read_allowed(getattr(update.effective_user, 'id', None)):
                    from capitalguard.interfaces.telegram.historical_forwarding_handler import direct_historical_forward_handler
                    await direct_historical_forward_handler(update, context)
                else:
                    from capitalguard.interfaces.telegram.private_face import read_limit_text
                    await update.message.reply_text(read_limit_text(
                        "5 قراءات في الدقيقة و60 في الساعة", 60,
                        alternative="انتظر دقيقة ثم أعد الإرسال، أو أعد توجيه المنشور الأصلي من قناته."))
            except Exception as exc:
                log.warning('explicit audit read failed: error_type=%s', type(exc).__name__)
            raise ApplicationHandlerStop
        pending = bool(context.user_data.get(KEY_AWAITING_INPUT) or context.user_data.get("last_input_state"))
        handled = would_be_handled(context.application, update) if text.startswith("/") else pending or would_be_handled(context.application, update)
        context.chat_data[SNAPSHOT_KEY] = (update.update_id, handled)
    except ApplicationHandlerStop:
        raise
    except Exception as exc:
        log.warning("unrecognized_text snapshot error: error_type=%s", type(exc).__name__)


async def ask_for_audit_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.chat_data[AUDIT_TEXT_UNTIL] = time.monotonic() + 120
    await update.message.reply_text('أرسل النص الخارجي الآن خلال دقيقتين لقراءته فقط. لن يُنشأ سجل توصية ولن يُنشر شيء. للمحاكاة التاريخية أعد توجيه منشور القناة الأصلية. حد القراءة: 5 في الدقيقة و60 في الساعة.')


async def reply_if_unhandled(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        snap = context.chat_data.pop(SNAPSHOT_KEY, None)
        if snap is None or snap[0] != update.update_id or snap[1]:
            return
        opted_audit = context.chat_data.pop(AUDIT_TEXT_UNTIL, 0) > time.monotonic()
        if (opted_audit or looks_like_trade_text(update.message.text or "")) and not typed_read_allowed(getattr(update.effective_user, "id", None)):
            from capitalguard.interfaces.telegram.private_face import read_limit_text
            await update.message.reply_text(read_limit_text(
                "5 قراءات في الدقيقة و60 في الساعة", 60,
                alternative="انتظر دقيقة ثم أعد الإرسال؛ لم تُقرأ هذه الرسالة ولم يُحفظ شيء."),
                reply_parameters=ReplyParameters(message_id=update.message.message_id, allow_sending_without_reply=True))
            return
        if opted_audit or looks_like_trade_text(update.message.text or ""):
            if not opted_audit:
                from capitalguard.interfaces.telegram.text_signal_handler import try_text_signal_preview_for_analyst
                if await try_text_signal_preview_for_analyst(update, context):
                    return
            if not opted_audit:
                # A trader pasting: explain his path and the upgrade before
                # the historical reading runs (never a silent reroute).
                try:
                    from capitalguard.interfaces.telegram.text_signal_handler import _is_analyst_user, _resolve_db_user
                    if not _is_analyst_user(update, _resolve_db_user(update)):
                        from capitalguard.interfaces.telegram.private_face import trader_paste_explanation
                        _txt, _kb = trader_paste_explanation()
                        await update.message.reply_text(_txt, reply_markup=_kb,
                            reply_parameters=ReplyParameters(message_id=update.message.message_id, allow_sending_without_reply=True))
                except Exception as _tp_exc:
                    log.warning("trader paste explanation failed error_type=%s", type(_tp_exc).__name__)
            from capitalguard.interfaces.telegram.historical_forwarding_handler import direct_historical_forward_handler
            await direct_historical_forward_handler(update, context)
            return
        verdict = hint_decision(getattr(update.effective_user, "id", None))
        if verdict == "silent":
            return  # documented silence after one notice per minute
        if verdict == "ok":
            await update.message.reply_text(HINT_TEXT, reply_parameters=ReplyParameters(message_id=update.message.message_id, allow_sending_without_reply=True))
        else:
            from capitalguard.interfaces.telegram.private_face import read_limit_text
            await update.message.reply_text(read_limit_text(
                "3 تنبيهات عدم فهم في الدقيقة", 60,
                alternative="أرسل توصية واضحة بأصل ودخول ووقف وأهداف، أو أعد توجيهها من قناتها الأصلية."),
                reply_parameters=ReplyParameters(message_id=update.message.message_id, allow_sending_without_reply=True))
    except Exception as exc:
        log.warning("unrecognized_text reply failed: error_type=%s", type(exc).__name__)


async def reply_to_unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    snap = context.chat_data.pop(SNAPSHOT_KEY, None)
    if snap != (update.update_id, False):
        return
    token = ((update.message.text or "").split(maxsplit=1) or [""])[0]
    if "@" in token and token.rsplit("@", 1)[1].lower() != (context.bot.username or "").lower():
        return
    await update.message.reply_text(
        "الأمر غير معروف. للمساعدة استخدم /help، ولعرض الأوامر استخدم /commands.",
        reply_parameters=ReplyParameters(message_id=update.message.message_id, allow_sending_without_reply=True),
    )


async def reply_to_typed_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A photo sent directly (not forwarded) had no handler at all: silence. Read it like a forwarded chart; with no
    channel origin the reply is the reading only (nothing staged). Only when no other handler took the update."""
    try:
        snap = context.chat_data.pop(SNAPSHOT_KEY, None)
        if snap is None or snap[0] != update.update_id or snap[1]:
            return  # another handler owns this photo (attachment flow, avatar...): no AI call
        verdict = photo_read_decision(getattr(update.effective_user, "id", None))
        if verdict == "silent":
            return  # documented silence after one notice per minute
        if verdict == "notice":
            from capitalguard.interfaces.telegram.private_face import read_limit_text
            await update.message.reply_text(read_limit_text(
                "40 صورة في اليوم، و5 قراءات في الدقيقة و60 في الساعة", 60,
                alternative="انتظر دقيقة وأعد إرسال الصورة، أو ألصق نص التوصية، أو أعد توجيه منشور القناة الأصلية."),
                reply_parameters=ReplyParameters(message_id=update.message.message_id, allow_sending_without_reply=True))
            return
        from capitalguard.interfaces.telegram.historical_forwarding_handler import direct_historical_forward_handler

        await direct_historical_forward_handler(update, context)
    except Exception as exc:
        log.warning("unrecognized_text photo reply failed: error_type=%s", type(exc).__name__)
        try:
            await update.message.reply_text("⚠️ تعذّرت قراءة الصورة الآن. أعد إرسالها بعد قليل.", reply_parameters=ReplyParameters(message_id=update.message.message_id, allow_sending_without_reply=True))
        except Exception as exc2:
            log.warning("unrecognized_text photo failure notice failed: error_type=%s", type(exc2).__name__)


def register_unrecognized_text_handler(application: Application) -> None:
    application.add_handler(TypeHandler(Update, take_snapshot), group=-1)
    application.add_handler(CommandHandler('audit_text', ask_for_audit_text, filters=filters.ChatType.PRIVATE), group=3)
    application.add_handler(MessageHandler(
        filters.COMMAND & ~filters.FORWARDED & filters.ChatType.PRIVATE, reply_to_unknown_command,
    ), group=3)
    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & ~filters.FORWARDED & filters.ChatType.PRIVATE,
            reply_if_unhandled,
        ),
        group=3,
    )
    application.add_handler(
        MessageHandler(filters.PHOTO & ~filters.FORWARDED & ~filters.COMMAND & filters.ChatType.PRIVATE, reply_to_typed_photo),
        group=3,
    )
