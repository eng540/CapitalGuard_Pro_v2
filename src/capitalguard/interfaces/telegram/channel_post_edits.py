"""Handle edit updates Telegram already sends to the authenticated webhook."""
from telegram.ext import MessageHandler, filters

from capitalguard.application.services.channel_post_edit_audit import observe_edit
from capitalguard.infrastructure.db.uow import uow_transaction


@uow_transaction
async def channel_post_edited(update, context, db_session, **kwargs):
    message = update.edited_channel_post
    if message is None or message.chat.type != "channel" or message.edit_date is None:
        return
    outbox = context.bot_data.get("services", {}).get("publication_outbox_service")
    if outbox is None:
        return
    text = message.text if message.text is not None else message.caption
    observe_edit(db_session, outbox, channel_id=message.chat_id, message_id=message.message_id,
                 timestamp=int(message.edit_date.timestamp()), text=text)


def register_channel_post_edits(application):
    application.add_handler(MessageHandler(filters.UpdateType.EDITED_CHANNEL_POST & filters.ChatType.CHANNEL,
                                           channel_post_edited), group=0)
