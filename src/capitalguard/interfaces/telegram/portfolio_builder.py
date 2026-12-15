"""بنّاء المحفظة الشخصية - Telegram surface (owner phase, خطة v5: «أي توصية من أي قناة متاحة للتحليل
ضمن نقاء سجل القناة»).

/portfolio_builder            -> the canonical analysis channels with their analyzed-signal counts
/portfolio_builder <code>     -> the channel's newest analyzed signals, each with «أضف إلى محفظتي»

The add press goes through the ONE creation hinge (TradeService.create_watch_from_review_async, the same
writer the WATCH press uses) with the reading reconstructed from the signal's stored fields. Declared scope
(owner definition «متاحة للتحليل»): the forward-card policies (12 h eligibility, 30-minute card validity)
do NOT apply to a stored analyzed signal; the item is added for analysis/monitoring (WATCHLIST via the one
hinge, never ACTIVATED). Channel-record purity: the press writes only the user's own rows.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes
from sqlalchemy import select

from capitalguard.infrastructure.db.models import ChannelCatalog, HistoricalSignal
from capitalguard.infrastructure.db.uow import uow_transaction
from capitalguard.interfaces.telegram.auth import require_active_user

log = logging.getLogger(__name__)

CALLBACK_PREFIX = "portfolio-builder"
_PAGE = 10

_STATE_AR = {
    "CLOSED_STOP": "أُغلقت بالوقف",
    "CLOSED_TARGETS": "أُغلقت بالأهداف",
    "ACTIVE_POSITION": "في مركز",
    "PENDING_ORDER": "بانتظار الدخول",
    "NOT_RUN": "لم تُحاكَ",
}

_REFUSAL_AR = {
    "PUBLISH_TIME_MISSING": "وقت النشر مجهول؛ لا تُضاف.",
    "ENTRY_PENDING": "الدخول غير محدد؛ لا تُضاف.",
    "MARKET_UNKNOWN": "السوق غير معروف للنظام؛ لا تُضاف.",
    "DUPLICATE": "موجودة في محفظتك مسبقًا.",
}


def _service():
    from capitalguard.application.services.portfolio_builder_service import PortfolioBuilderService
    return PortfolioBuilderService()


@uow_transaction
@require_active_user
async def portfolio_builder_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    if not update.message or not db_user:
        return
    svc = _service()
    args = list(context.args or [])
    if not args:
        channels = svc.list_channels(db_session)
        if not channels:
            await update.message.reply_text("📭 لا قنوات تحليل قانونية بعد.")
            return
        lines = ["🏗️ بنّاء المحفظة — قنوات التحليل:"]
        for ch in channels:
            lines.append(f"• {ch['title']} ({ch['code']}) — {ch['signal_count']} توصية محلَّلة")
        lines.append("")
        lines.append("اكتب /portfolio_builder متبوعًا برمز القناة لعرض توصياتها وإضافة ما تختاره إلى محفظتك.")
        await update.message.reply_text("\n".join(lines))
        return
    catalog = svc.get_channel(db_session, args[0])
    if catalog is None:
        await update.message.reply_text("⚠️ قناة غير معروفة. اكتب /portfolio_builder لعرض الرموز.")
        return
    signals = svc.list_signals(db_session, catalog)
    if not signals:
        await update.message.reply_text(f"📭 لا توصيات محلَّلة في {catalog.title or args[0]} بعد.")
        return
    await update.message.reply_text(
        f"🏗️ {catalog.title or args[0]} — أحدث {len(signals)} توصية محلَّلة. اضغط «أضف إلى محفظتي» لما تختاره:"
    )
    for item in signals:
        state_ar = _STATE_AR.get(item["state"], item["state"])
        tp = f" — أهداف محققة {item['hit_targets']}/{item['total_targets']}" if item["total_targets"] else ""
        text = (
            f"#{item['signal_id']} {item['asset']} {item['side']} @ {item['entry']}\n"
            f"{state_ar}{tp}"
        )
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("➕ أضف إلى محفظتي", callback_data=f"{CALLBACK_PREFIX}:add:{item['signal_id']}")
        ]])
        await update.message.reply_text(text, reply_markup=keyboard)


@uow_transaction
@require_active_user
async def portfolio_builder_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    query = update.callback_query
    if not query or not db_user or not query.data:
        return
    try:
        _, action, signal_text = query.data.split(":", 2)
        signal_id = int(signal_text)
    except (ValueError, AttributeError):
        await query.answer("تعذر تطبيق القرار", show_alert=True)
        return
    if action != "add":
        await query.answer("تعذر تطبيق القرار", show_alert=True)
        return
    from capitalguard.application.services.trade_service import TradeService
    from capitalguard.interfaces.telegram.helpers import get_service
    svc = _service()
    signal = db_session.get(HistoricalSignal, signal_id)
    if signal is None:
        await query.answer("التوصية غير موجودة.", show_alert=True)
        return
    catalog = db_session.get(ChannelCatalog, signal.channel_catalog_id) if signal.channel_catalog_id else None
    reading = svc.reading_from_signal(signal)
    channel_info = svc.channel_info_from_signal(signal, catalog)
    trade_service = get_service(context, "trade_service", TradeService)
    result = await trade_service.create_watch_from_review_async(
        user_id=str(db_user.telegram_user_id),
        trade_data=reading,
        original_text=f"portfolio-builder:{signal.public_ref or signal.id}",
        original_published_at=signal.decision_timestamp,
        channel_info=channel_info,
        db_session=db_session,
    )
    if result.get("success") and result.get("trade_id"):
        await query.answer(f"✅ أُضيفت إلى محفظتك للمراقبة. رقم العنصر: {result['trade_id']}", show_alert=True)
        await query.edit_message_reply_markup(reply_markup=None)
        return
    code = str(result.get("code") or "")
    text = _REFUSAL_AR.get(code) or (f"تعذرت الإضافة ({code})." if code else "تعذرت الإضافة.")
    await query.answer(f"⚠️ {text}", show_alert=True)


def register_portfolio_builder_handlers(application) -> None:
    application.add_handler(CommandHandler("portfolio_builder", portfolio_builder_cmd), group=0)
    application.add_handler(CallbackQueryHandler(portfolio_builder_callback, pattern=rf"^{CALLBACK_PREFIX}:"), group=0)
