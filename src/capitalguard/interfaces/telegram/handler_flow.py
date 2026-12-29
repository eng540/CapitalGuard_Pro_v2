"""Handler flow helpers.

python-telegram-bot runs ONE handler per group and then continues with the next group unless
ApplicationHandlerStop is raised. A private forward therefore reaches the group-1 legacy forward parser even
after a group-0 handler (channel linking, historical intake) already answered it. A consumer that owns an
update calls `consumes_update` so the update has exactly one outcome.
"""
import functools
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from enum import Enum

from telegram import Update

from telegram.ext import ApplicationHandlerStop, ConversationHandler

from capitalguard.infrastructure.observability.swallow import log_swallowed


class EventsRouteStage(Enum):
    NOT_DISPATCHED = "not_dispatched"
    DISPATCHED = "dispatched"
    AUTHORIZED_HANDLER_ENTERED = "authorized_handler_entered"
    REPLY_FAILED = "reply_failed"
    RESULT_REPLY_FAILED_FALLBACK_ACCEPTED = "result_reply_failed_fallback_accepted"
    RESULT_ACCEPTED_BY_TELEGRAM = "result_accepted_by_telegram"
    STATUS_ACCEPTED_BY_TELEGRAM = "status_accepted_by_telegram"


# Uvicorn's default INFO console already serves this diagnostics namespace.
# Reuse it for this marker only, without changing root or transport levels.
_events_route_log = logging.getLogger("uvicorn.error.capitalguard.private_events")
_events_stage: ContextVar[EventsRouteStage | None] = ContextVar("events_route_stage", default=None)


def set_events_route_stage(stage: EventsRouteStage) -> None:
    current = _events_stage.get()
    if current is None:
        return
    if current is EventsRouteStage.REPLY_FAILED and stage is EventsRouteStage.STATUS_ACCEPTED_BY_TELEGRAM:
        stage = EventsRouteStage.RESULT_REPLY_FAILED_FALLBACK_ACCEPTED
    _events_stage.set(stage)


@contextmanager
def track_private_events_dispatch(update: Update):
    """Trace a fixed command class within an authenticated webhook; persist no IDs or arguments."""
    msg = getattr(update, "message", None)
    if (msg is None or msg.chat.type != "private" or not msg.text
            or msg.text.split(maxsplit=1)[0:1] != ["/events"]
            or not any(e.type == "bot_command" and e.offset == 0 and e.length == 7 for e in msg.entities)):
        yield
        return
    token = _events_stage.set(EventsRouteStage.NOT_DISPATCHED)
    try:
        yield
    finally:
        try:
            _events_route_log.info("private_events_route stage=%s", _events_stage.get().value)
        except Exception:
            # Count and report a fixed failure class, never a sink exception payload.
            # The shared helper cannot mask the original handler exception.
            log_swallowed(_events_route_log, "private_events_route:emit", RuntimeError())
        finally:
            _events_stage.reset(token)


def consumes_update(callback):
    """Wrap a handler callback: run it (its own commit/rollback completes first), then stop later groups.

    The callback's return value (a ConversationHandler state) is preserved as the stop state, so the
    conversation still advances or ends exactly as before.

    A failing callback is not swallowed: the application's error handlers run exactly once for it (the user
    still gets the visible failure), and the update is then consumed too. Without this, PTB continues to the
    next group after an error and the legacy parser would answer the same forward. The stop state on error is
    None, which leaves the conversation state unchanged (same as an exception escaping a conversation callback).
    Cancellation (BaseException) is never caught.
    """

    @functools.wraps(callback)
    async def _consumer(update, context, *args, **kwargs):
        try:
            state = await callback(update, context, *args, **kwargs)
        except Exception as exc:
            await context.application.process_error(update=update, error=exc)
            raise ApplicationHandlerStop() from None
        raise ApplicationHandlerStop(state)

    return _consumer


log = logging.getLogger(__name__)

SAFE_FAILURE_TEXT = "⚠️ تعذّر إكمال العملية بسبب خطأ غير متوقع. حاول مرة أخرى لاحقًا."
USER_NOTIFIED_ATTR = "cg_user_notified"


def mark_user_notified(exc: BaseException) -> None:
    """Record that the user already received a failure reply for this exception (best effort)."""
    try:
        setattr(exc, USER_NOTIFIED_ATTR, True)
    except Exception as attr_error:  # exception types that refuse attributes
        log.debug("Could not mark exception as notified: error_type=%s", type(attr_error).__name__)


async def safe_update_error_handler(update, context) -> None:
    """Application error handler: type-only log, one fixed safe reply, never raises.

    No exc_info, no str(exc), no traceback and no update content: exception text can carry a bot token, a
    database URL or a provider response. A reply is sent once, only when the update has a message to answer and
    no earlier layer (the UoW decorator) already told the user.
    """
    error = getattr(context, "error", None)
    log.error(
        "Update handler failed: error_type=%s update_type=%s",
        type(error).__name__,
        type(update).__name__,
    )
    if error is not None:
        # Type + location only, for the owner face (/ops_status): hosted
        # logs may be unreachable, and the generic reply alone cannot be
        # diagnosed. The exception message is never recorded.
        from capitalguard.infrastructure.observability.handler_failure import (
            record_handler_failure,
        )
        record_handler_failure(error)
    if error is not None and getattr(error, USER_NOTIFIED_ATTR, False):
        return
    message = getattr(update, "effective_message", None)
    if message is None:
        return
    try:
        await message.reply_text(SAFE_FAILURE_TEXT)
    except Exception as notify_error:  # a failing notice must not raise out of the error handler
        log.error("Failure notice not sent: error_type=%s", type(notify_error).__name__)


# Main-menu reply-keyboard navigation (labels in keyboards.MAIN_MENU_NAV_TEXTS,
# routed in commands.register_commands). A navigation press inside a text-input
# dialogue ends that dialogue and navigates: the dialogue's own handler cleans
# its state, calls dispatch_main_menu_nav, and returns ConversationHandler.END,
# so no armed input state survives behind the navigation (reviewer
# 2026-12-29 12:46 Aden: a number typed after «محفظتي» executed a partial
# close with no confirmation). Keep this map in sync with MAIN_MENU_NAV_TEXTS.
_MAIN_MENU_NAV_TARGETS = {
    "📂 محفظتي": "portfolio_command_entry",
    "📂 My Portfolio": "portfolio_command_entry",
    "📱 محفظة الويب": "portfolio_webapp_handler",
    "📱 Web Portfolio": "portfolio_webapp_handler",
    "📚 دليل الأوامر": "commands_cmd",
    "📚 /commands": "commands_cmd",
    "🎓 طلب الترقية إلى محلل": "request_analyst_upgrade",
    "💎 ترقية لمحلل (Upgrade)": "request_analyst_upgrade",
    "🛠️ لوحة الإدارة": "_admin_panel_entry",
    "🛠️ /admin": "_admin_panel_entry",
}


async def dispatch_main_menu_nav(update, context) -> bool:
    """Run the navigation target for a main-menu label; never raises.

    The caller has already ended its dialogue, so a navigation failure must
    not propagate and resurrect the dialogue state: it is logged by type and
    answered with the fixed safe failure line instead.
    """
    message = getattr(update, "effective_message", None)
    target_name = _MAIN_MENU_NAV_TARGETS.get(getattr(message, "text", None))
    if target_name is None:
        return False
    try:
        from . import commands

        await getattr(commands, target_name)(update, context)
    except Exception as exc:
        log.error("Main-menu navigation failed: error_type=%s", type(exc).__name__)
        if message is not None:
            try:
                await message.reply_text(SAFE_FAILURE_TEXT)
            except Exception as notify_error:
                log.error(
                    "Navigation failure notice not sent: error_type=%s",
                    type(notify_error).__name__,
                )
    return True


# Group-0 text-input dialogues that can be armed at the same time for one
# chat/user (each is entered by its own command or button, which matches
# no text state of the others). PTB runs one handler per group, so a
# navigation press taken by one dialogue never reaches another armed
# dialogue: the dialogue that takes the press ends the others explicitly
# instead of leaving them armed behind the navigation (a later channel
# forward would link with no confirmation, a later forward meant as
# Direct intake would enter the old staging batch, a later typed text
# would be swallowed as creation/log input, a later typed number would
# execute an armed partial/user-trade close). Callback-only states
# (unlink confirm) are not listed: their later button press is itself
# the confirmation.
NAV_DIALOGUE_NAMES = (
    "channel_linking_conversation",
    "historical_forwarding_intake",
    "recommendation_creation",
    "direct_trade_log",
    "partial_close_conversation",
    "user_trade_close_conversation",
)


def _clean_ended_nav_dialogue(name, context) -> None:
    """Run one ended dialogue's own state cleanup (lazy imports: the owning
    modules import this one). Only called when the dialogue was armed."""
    if name == "channel_linking_conversation":
        from .channel_linking_handler import clean_linking_state

        clean_linking_state(context)
    elif name == "historical_forwarding_intake":
        from .historical_forwarding_handler import _clear_staging_session

        _clear_staging_session(context)
    elif name == "recommendation_creation":
        from .conversation_handlers import clean_creation_state, clear_stray_input_state

        clean_creation_state(context)
        clear_stray_input_state(context)
    elif name == "direct_trade_log":
        from .log_handler import _clear_log_state

        _clear_log_state(context)
    elif name in ("partial_close_conversation", "user_trade_close_conversation"):
        from .conversation_handlers import (
            clean_management_state,
            clear_stray_input_state,
        )

        clean_management_state(context)
        clear_stray_input_state(context)


def end_other_nav_dialogues(update, context, *, exclude=()) -> set:
    """End every other armed NAV_DIALOGUE_NAMES conversation for this
    chat/user, with its own cleanup. ``exclude`` is the caller's own
    dialogue name (or names to spare); a shared exit that owns more than
    one dialogue passes no exclusion, so its sibling ends too — removing
    the caller's own state here is harmless because PTB's END handling
    only deletes the key if it is still present. Returns the names
    actually ended. Never raises into the navigation: any lookup
    problem is logged by type only. Same registry lookup pattern as
    conversation_handlers._creation_conversation_state."""
    ended = set()
    excluded = {exclude} if isinstance(exclude, str) else set(exclude)
    try:
        app = getattr(context, "application", None)
        chat, user = update.effective_chat, update.effective_user
        if app is None or chat is None or user is None:
            return ended
        key = (chat.id, user.id)
        for handler in app.handlers.get(0, []):
            if not isinstance(handler, ConversationHandler):
                continue
            if handler.name not in NAV_DIALOGUE_NAMES or handler.name in excluded:
                continue
            if handler._conversations.pop(key, None) is None:
                continue
            job = handler.timeout_jobs.pop(key, None)
            if job is not None:
                job.schedule_removal()
            _clean_ended_nav_dialogue(handler.name, context)
            ended.add(handler.name)
    except Exception as exc:
        log.warning("ending other nav dialogues failed (%s)", type(exc).__name__)
    return ended
