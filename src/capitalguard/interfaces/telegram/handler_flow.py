"""Handler flow helpers.

python-telegram-bot runs ONE handler per group and then continues with the next group unless
ApplicationHandlerStop is raised. A private forward therefore reaches the group-1 legacy forward parser even
after a group-0 handler (channel linking, historical intake) already answered it. A consumer that owns an
update calls `consumes_update` so the update has exactly one outcome.
"""
import functools

from telegram.ext import ApplicationHandlerStop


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
