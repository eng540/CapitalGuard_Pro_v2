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
    conversation still advances or ends exactly as before. Exceptions propagate unchanged.
    """

    @functools.wraps(callback)
    async def _consumer(update, context, *args, **kwargs):
        state = await callback(update, context, *args, **kwargs)
        raise ApplicationHandlerStop(state)

    return _consumer
