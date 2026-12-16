# --- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/interfaces/telegram/management_handlers.py ---
# File: src/capitalguard/interfaces/telegram/management_handlers.py
# Version: v106.3.1-PRODUCTION-MERGED
# ✅ MERGED FIXES:
#    1. Tuple Crash Fix: Changed 'kb_rows = ()' to 'kb_rows = []' to support append.
#    2. Channel Silence: Restricted text input to PRIVATE chats only.
#    3. PUBLIC ACCESS: 'Refresh' button redirects guests to bot for subscription.
#    4. GROWTH FUNNEL: Converts passive channel viewers into registered users.
#    5. SMART GATING: Only registered active users can refresh prices in channels.
#    6. DEEP LINK TRACKING: Tracks subscription source for analytics.

import html
import logging
import math
import re
import time
from decimal import Decimal
from enum import Enum
from typing import Optional

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, Bot
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    MessageHandler,
    filters,
    ContextTypes,
    CommandHandler,
)

# --- INFRASTRUCTURE ---
from capitalguard.infrastructure.db.uow import uow_transaction
from capitalguard.infrastructure.db.repository import RecommendationRepository
from capitalguard.infrastructure.core_engine import core_cache
from capitalguard.interfaces.telegram import role_menu
from capitalguard.interfaces.telegram.schemas import TypedCallback, ManagementAction
from capitalguard.interfaces.telegram.session import SessionContext
from capitalguard.interfaces.telegram.helpers import get_service
from capitalguard.interfaces.telegram.keyboards import (
    CallbackNamespace, CallbackAction, CallbackBuilder,
    analyst_control_panel_keyboard, build_open_recs_keyboard,
    build_user_trade_control_keyboard, build_channels_list_keyboard,
    build_trade_data_edit_keyboard, build_close_options_keyboard,
    build_partial_close_keyboard, build_exit_management_keyboard,
    public_channel_keyboard
)
from capitalguard.interfaces.telegram.ui_texts import build_trade_card_text, PortfolioViews
from capitalguard.infrastructure.notify.telegram import TelegramNotifier
from capitalguard.interfaces.telegram.auth import require_active_user, get_db_user
from capitalguard.infrastructure.db.models import User, UserTradeStatusEnum
from capitalguard.domain.protection_policy import ProtectionPolicyError
from capitalguard.domain.entities import UserType as UserTypeEntity
from capitalguard.application.services.trade_service import TradeService
from capitalguard.application.services.plan_source_access import authorize_plan_source, carries_plan
from capitalguard.application.services.price_service import PriceService
from capitalguard.application.services.performance_service import PerformanceService
from capitalguard.application.services.lifecycle_service import LifecycleService, CARD_UPDATE_FAILED_KEY
# ✅ CENTRAL PARSERS INTEGRATION
from capitalguard.interfaces.telegram.parsers import parse_number, parse_targets_list, normalize_edit_targets_text, parse_trailing_distance
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

log = logging.getLogger(__name__)

async def _render_observed_card(context, rec, *, channel_refresh=False):
    notifier = getattr(context, 'bot_data', {}).get('services', {}).get('notifier')
    if isinstance(notifier, TelegramNotifier):
        if channel_refresh:
            return await notifier.render_trade_card(rec, context.bot.username, channel_refresh=True)
        return await notifier.render_trade_card(rec, context.bot.username)
    return await build_trade_card_text(rec, context.bot.username)


class _MessageEditOutcome(Enum):
    EDITED = "edited"
    UNCHANGED = "unchanged"
    MISSING = "missing"
    FAILED = "failed"


async def _edit_message_outcome(
    bot: Bot, chat_id: int, message_id: int, text: str = None, reply_markup=None, parse_mode: str = ParseMode.HTML,
) -> _MessageEditOutcome:
    if not chat_id or not message_id:
        return _MessageEditOutcome.FAILED
    try:
        if text is not None:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup,
                parse_mode=parse_mode, disable_web_page_preview=True
            )
        elif reply_markup is not None:
            await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=reply_markup)
        else:
            return _MessageEditOutcome.UNCHANGED
        return _MessageEditOutcome.EDITED
    except BadRequest as e:
        detail = str(e).lower()
        if "message is not modified" in detail:
            return _MessageEditOutcome.UNCHANGED
        if "not found" in detail:
            return _MessageEditOutcome.MISSING
        return _MessageEditOutcome.FAILED
    except Exception as e:
        _log_swallowed(log, "management_handlers:safe_edit_message", e, level=logging.WARNING)
        return _MessageEditOutcome.FAILED


async def safe_edit_message(
    bot: Bot, chat_id: int, message_id: int, text: str = None, reply_markup=None, parse_mode: str = ParseMode.HTML,
) -> bool:
    """Keep the existing idempotent contract for private panel callers."""
    outcome = await _edit_message_outcome(bot, chat_id, message_id, text, reply_markup, parse_mode)
    return outcome is not _MessageEditOutcome.FAILED


_LIST_HEADER_TITLES = {
    "activated": "🚀 All active items",
    "watchlist": "👁️ All watchlist items",
    "history": "📜 Closed History",
    "direct": "📝 My Trader Logs",
    "tracked": "📡 Tracked Analyst Signals",
}


# Static validation messages the lifecycle raises as plain ValueError (hand-written constants). Only these
# exact strings, and the fixed-shape patterns below, are shown to the user.
_SAFE_VALIDATION_MESSAGES = frozenset({
    'Cannot move to BE: live price unavailable, try again.',
    'Cannot move to BE: price is already beyond the breakeven level.',
    'Cannot move to BE: this entry cannot be matched at the supported price precision. No change was made.',
    'BREAK_EVEN requires a positive profit threshold',
    'FIXED requires a positive profit stop price',
    'LONG stop_loss must be below entry',
    'SHORT stop_loss must be above entry',
    'TRAILING requires a positive trailing value',
    'break_even_buffer cannot be negative',
    'entry must be positive for active protection',
    'side must be LONG or SHORT',
    'stop_loss must be positive for active protection',
    'Access Denied',
    'Activation price must be a positive finite Decimal',
    'Closed',
    'Entry and SL must be positive finite Decimals.',
    'Entry condition has not been reached',
    'Entry must be positive',
    'Entry only editable PENDING.',
    'Exit price invalid.',
    'Invalid targets',
    'LONG SL must be < Entry.',
    'LONG entry must remain above stop loss and below all targets',
    'LONG targets must be > Entry.',
    'No valid target prices found.',
    'Not found',
    'Only ACTIVE trades.',
    'Only a non-activated UserTrade entry can be amended',
    'Only a pending UserTrade can be cancelled',
    'Only a pending UserTrade can be explicitly activated',
    'Only an activated UserTrade can be closed at a market price',
    'Only an activated UserTrade can be partially closed at a market price',
    'Only an activated UserTrade can move its stop to breakeven',
    'Partial close percentage must be less than the remaining open size; use full close',
    'Partial close percentage must be positive',
    'Rec not found',
    'SHORT SL must be > Entry.',
    'SHORT entry must remain below stop loss and above all targets',
    'SHORT targets must be < Entry.',
    'Targets must be a non-empty list.',
    'Targets close percentages must total at most 100.',
    'Trusted market price is unavailable',
    'User not found.',
    'UserTrade entry and stop loss must be positive',
    'UserTrade entry is already set to this value',
    'UserTrade has no remaining open size',
    'UserTrade side is invalid',
    'UserTrade stop loss is already at or beyond breakeven',
    'UserTrade targets must be positive',
})
_SAFE_VALIDATION_PATTERNS = (
    re.compile(r"Trade #\d{1,18} not found"),
    re.compile(r"Cannot close\. Status is [A-Z_]{1,20}"),
    re.compile(r"Target \d{1,3} price invalid\."),
    re.compile(r"(LONG|SHORT) breakeven SL cannot be more than [0-9.]{1,12}% (above|below) entry\."),
)
# Wrapped validator errors: the inner text is dropped, a fixed line is shown instead.
_WRAPPED_VALIDATION_PREFIXES = (
    ("Invalid SL:", "❌ Error: Invalid stop loss."),
    ("Invalid Targets:", "❌ Error: Invalid targets."),
    ("Cannot move to BE:", "❌ Error: Cannot move stop to breakeven."),
)
_GENERIC_ERROR_TEXT = "❌ Unexpected error. Please try again."


INPUT_PROMPT_TTL_SECONDS = 1800  # same window as MANAGEMENT_TIMEOUT; a pending edit prompt older than this is not applied


def _prompt_is_fresh(ts, now: float) -> bool:
    """A prompt stamp is valid only if it is a real finite number (bool excluded), not in the future, and at most
    INPUT_PROMPT_TTL_SECONDS old (the boundary itself is still valid). Anything else fails closed."""
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
        return False
    return 0 <= now - ts <= INPUT_PROMPT_TTL_SECONDS


_INPUT_EXPIRED_TEXT = "⏰ انتهت مهلة هذا التعديل. افتح لوحة التوصية واضغط الزر من جديد."
_CARD_FAILED_SAVED = "✅ Saved. ⚠️ The channel card could not be updated."


def _take_card_update_failed(db_session) -> bool:
    """True once when the stop edit committed but the channel card update failed (fixed text only, never the error)."""
    info = getattr(db_session, "info", None)
    return bool(isinstance(info, dict) and info.pop(CARD_UPDATE_FAILED_KEY, False))


def _user_error_text(exc: BaseException) -> str:
    """User-facing text for a failed management action, built only from static text.

    A plain ValueError or ProtectionPolicyError whose message is a known static validation message (or matches a fixed pattern) is
    shown as is. Wrapped validator errors map to a fixed line without the inner text. Everything else
    (other ValueErrors, subclasses, DB or driver errors) gets a generic line. Operator diagnostics keep
    the exception type only, via the swallow log.
    """
    if type(exc) not in (ValueError, ProtectionPolicyError):
        return _GENERIC_ERROR_TEXT
    msg = str(exc)
    if msg in _SAFE_VALIDATION_MESSAGES or any(p.fullmatch(msg) for p in _SAFE_VALIDATION_PATTERNS):
        return f"❌ Error: {msg}"
    for prefix, fixed in _WRAPPED_VALIDATION_PREFIXES:
        if msg.startswith(prefix):
            return fixed
    return _GENERIC_ERROR_TEXT


def _list_header(list_type: str) -> str:
    """HTML header for a list view. An unknown list_type (callback data) is escaped, never raw HTML."""
    title = _LIST_HEADER_TITLES.get(list_type) or html.escape(str(list_type).title(), quote=True)
    return f"📋 <b>{title}</b>"


_CONFIRM_MARKET_REFUSALS = {
    "not_watching": "لم يعد العنصر قيد المراقبة.",
    "watch_flip_pending": "تأكيد السوق الفوري لعناصر المتابعة غير متاح بعد.",     # only when no Spot walk was supplied (never from the button flow)
}


class PortfolioController:
    
    # --- HUB & LISTS ---
    @staticmethod
    async def show_hub(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, *args):
        session = SessionContext(context)
        session.touch()
        
        # ✅ FIX: Check for private chat only (from v200)
        if update.effective_chat.type != "private":
            await update.effective_message.reply_text("⚠️ Please use /open in private chat.", quote=True)
            return
            
        user_id = str(db_user.id)
        tg_id = str(db_user.telegram_user_id)
        cache_key = f"portfolio_view:{user_id}"
        test_layout = role_menu.is_test_menu_update(update)
        if test_layout:
            cache_key += ':role-menu-test'
        try:
            cached_view = await core_cache.get(cache_key)
            if cached_view:
                if test_layout:
                    cached_view = {**cached_view, "is_analyst": db_user.user_type == UserTypeEntity.ANALYST}
                await PortfolioViews.render_hub(update, **cached_view)
                return
        except Exception as _exc: _log_swallowed(log, "management_handlers:96", _exc, level=logging.WARNING)
        perf = get_service(context, "performance_service", PerformanceService)
        trade = get_service(context, "trade_service", TradeService)
        try:
            report = perf.get_trader_performance_report(db_session, db_user.id)
            items = trade.get_open_positions_for_user(db_session, tg_id) or []
            personal_counts = TradeService.count_open_trades(
                trade.repo.get_open_trades_for_trader(db_session, db_user.id))
            active_count = sum(1 for i in items if getattr(i, 'unified_status', None) == "ACTIVE")
            watchlist_count = sum(1 for i in items if getattr(i, 'unified_status', None) == "WATCHLIST")
            direct_items = [i for i in items if getattr(i, 'source_type', '') == 'DIRECT_INPUT']
            tracked_items = [i for i in items if getattr(i, 'source_type', '') == 'TRACKED_RECOMMENDATION']
            data = {
                "user_name": db_user.first_name or db_user.username,
                "report": report,
                "active_count": active_count,
                "watchlist_count": watchlist_count,
                "personal_pending_count": personal_counts["pending"],
                "personal_active_count": personal_counts["active"],
                "direct_active_count": sum(1 for i in direct_items if getattr(i, 'unified_status', None) == 'ACTIVE'),
                "direct_watchlist_count": sum(1 for i in direct_items if getattr(i, 'unified_status', None) == 'WATCHLIST'),
                "tracked_active_count": sum(1 for i in tracked_items if getattr(i, 'unified_status', None) == 'ACTIVE'),
                "tracked_watchlist_count": sum(1 for i in tracked_items if getattr(i, 'unified_status', None) == 'WATCHLIST'),
            }
            if test_layout:
                await PortfolioViews.render_hub(update, **data, is_analyst=db_user.user_type == UserTypeEntity.ANALYST)
            else:
                data['is_analyst'] = db_user.user_type == UserTypeEntity.ANALYST
                await PortfolioViews.render_hub(update, **data)
            await core_cache.set(cache_key, data, ttl=30)
        except Exception as e:
            _log_swallowed(log, "management_handlers:hub", e, level=logging.ERROR)
            await update.effective_message.reply_text("⚠️ Error loading portfolio.")

    @staticmethod
    async def handle_list_navigation(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, callback: TypedCallback):
        list_type = callback.get_str(0) or "activated"
        page = callback.get_int(1) or 1
        if list_type == "channels":
            trade = get_service(context, "trade_service", TradeService)
            summary = trade.get_watched_channels_summary(db_session, db_user.id)
            kb = build_channels_list_keyboard(summary, page, "channels")
            await safe_edit_message(context.bot, update.callback_query.message.chat_id, update.callback_query.message.message_id, "📡 *Channels*", kb, ParseMode.MARKDOWN)
            return
        if list_type == "analyst":
            trade = get_service(context, "trade_service", TradeService)
            uid = str(db_user.telegram_user_id)
            active = trade.get_open_positions_for_user(db_session, uid)
            hist = trade.get_analyst_history_for_user(db_session, uid)
            ac = sum(1 for i in active if getattr(i, 'unified_status', '') == "ACTIVE")
            pc = sum(1 for i in active if getattr(i, 'unified_status', '') == "WATCHLIST")
            txt = f"📈 <b>Analyst Panel</b>\nActive: {ac} | Pending: {pc} | History: {len(hist)}"
            ns = CallbackNamespace.MGMT
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"🚀 Active ({ac})", callback_data=CallbackBuilder.create(ns, "show_list", "activated", 1))],[InlineKeyboardButton(f"🟡 Pending ({pc})", callback_data=CallbackBuilder.create(ns, "show_list", "watchlist", 1))],[InlineKeyboardButton(f"📜 History ({len(hist)})", callback_data=CallbackBuilder.create(ns, "show_list", "history", 1))],[InlineKeyboardButton("🏠 Hub", callback_data=CallbackBuilder.create(ns, "hub"))]])
            await safe_edit_message(context.bot, update.callback_query.message.chat_id, update.callback_query.message.message_id, txt, kb)
            return
        trade = get_service(context, "trade_service", TradeService)
        price_svc = get_service(context, "price_service", PriceService)
        if list_type == "history":
            items = trade.get_history_for_user(db_session, str(db_user.telegram_user_id))
            target = "CLOSED"
            filtered = [i for i in items if getattr(i, 'unified_status', None) == target]
        else:
            private = getattr(getattr(update, 'effective_chat', None), 'type', None) == 'private'
            items = (trade.get_open_positions_for_user(db_session, str(db_user.telegram_user_id), plan_monitor_links=True)
                     if private else trade.get_open_positions_for_user(db_session, str(db_user.telegram_user_id)))
            target = {"activated": "ACTIVE", "watchlist": "WATCHLIST"}.get(list_type)
            filtered = [i for i in items if getattr(i, 'unified_status', None) == target]
            if list_type in {"direct", "tracked"}:
                filtered = [
                    i for i in items
                    if getattr(i, 'source_type', '') == (
                        'DIRECT_INPUT' if list_type == 'direct' else 'TRACKED_RECOMMENDATION'
                    )
                ]
        kb = await build_open_recs_keyboard(filtered, page, price_svc, list_type)
        header = _list_header(list_type)
        await safe_edit_message(context.bot, update.callback_query.message.chat_id, update.callback_query.message.message_id, header, kb)

    @staticmethod
    async def confirm_market(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, callback: TypedCallback):
        """One-tap market confirm (M2). pos:mkt:<F|S>:<trade id>. The service owns the rules (owner, assumed, flip drops and
        recaptures the arrival); this commits, then refreshes the price index for the OLD and the NEW market key."""
        from capitalguard.application.services.creation_service import confirm_user_trade_market
        choice, trade_id, batch_id = callback.get_str(0), callback.get_int(1), callback.get_int(2)
        market = {"F": "Futures", "S": "Spot"}.get(choice or "")
        if market is None or trade_id is None:
            await update.callback_query.answer("⚠️ Invalid.")
            return
        # A followed (WATCH) item: the button carries its batch id (option c). It is never trusted: the batch must be this user's and its
        # watch_deferred must name this trade, else the WATCH row is refused as not found (nothing is written).
        allow_watch = False
        if batch_id is not None:
            from capitalguard.interfaces.telegram.historical_forwarding_handler import verify_deferred_follow
            allow_watch = verify_deferred_follow(db_session, db_user, trade_id, batch_id)
        spot_flip = None
        if allow_watch and market == "Spot":   # item 1c: the Spot walk (publish time -> now) is read BEFORE anything is written; no full walk, no write
            from capitalguard.domain.unconfirmed_watch import is_unconfirmed_watch
            from capitalguard.infrastructure.db.models import UserTrade as _UT
            from capitalguard.interfaces.telegram.historical_forwarding_handler import spot_flip_verdict
            item = db_session.get(_UT, trade_id)
            if item is not None and is_unconfirmed_watch(item) and str(item.market or "").lower() != "spot":
                await update.callback_query.message.reply_text("⏳ جارٍ فحص بيانات السوق الفوري منذ النشر…")   # at once: the walk can take seconds, never more than the FRESH budget
                spot_flip = await spot_flip_verdict(db_session, db_user, trade_id, batch_id)
                if spot_flip is None:
                    await update.callback_query.answer("تعذر فحص بيانات السوق الفوري كاملة منذ النشر؛ لم يُغيَّر شيء. حاول لاحقًا.", show_alert=True)
                    return
        res = confirm_user_trade_market(db_session, db_user.id, trade_id, market, allow_watch=allow_watch, allow_watch_flip=spot_flip is not None)
        if not res.get("ok"):
            await update.callback_query.answer(_CONFIRM_MARKET_REFUSALS.get(res.get("reason"), "⚠️ Not found."), show_alert=bool(res.get("watch")))
            return
        follow = None
        if res.get("watch") and res.get("confirmed"):
            from capitalguard.interfaces.telegram.historical_forwarding_handler import confirm_deferred_follow
            trade_service = get_service(context, "trade_service", TradeService)
            follow = await confirm_deferred_follow(db_session, db_user, trade_id, batch_id, getattr(trade_service, "lifecycle_service", None), spot_flip=spot_flip)
        db_session.commit()
        if res.get("changed") or res.get("confirmed"):    # the ONE index refresh after a confirm (also when a WATCH item keeps its market)
            alerts = (context.bot_data.get("services") or {}).get("alert_service")
            if alerts is not None:
                try:
                    alerts.note_committed_mutation(res["asset"], res["old_market"])
                    alerts.note_committed_mutation(res["asset"], market)
                    alerts.schedule_rebuild_index()
                except Exception as _exc: _log_swallowed(log, "management_handlers:confirm_market", _exc, level=logging.WARNING)
        await update.callback_query.answer("✅ تم تأكيد السوق")
        if res.get("watch"):     # a followed item is not a portfolio position: no position card
            if follow is not None:
                from capitalguard.interfaces.telegram.historical_forwarding_handler import _follow_confirmation_text
                await update.callback_query.message.reply_text(_follow_confirmation_text(trade_id, follow[0], follow[1]))
            return
        return await PortfolioController.show_position(update, context, db_session, db_user, TypedCallback("pos", "sh", ["trade", str(trade_id)]))

    @staticmethod
    async def show_position(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, callback: TypedCallback):
        p_type, p_id = callback.get_str(0), callback.get_int(1)
        source, page = callback.get_str(2) or "activated", callback.get_int(3) or 1
        trade = get_service(context, "trade_service", TradeService)
        chat = getattr(update, 'effective_chat', None)
        actor_id = getattr(getattr(update, 'effective_user', None), 'id', None)
        if (p_type == 'trade' and type(actor_id) is int and getattr(chat, 'type', None) == 'private'
                and getattr(chat, 'id', None) == actor_id == db_user.telegram_user_id):
            pos = await trade.get_position_details_for_telegram(db_session, str(actor_id), p_type, p_id, bot=context.bot)
        else:
            pos = trade.get_position_details_for_user(db_session, str(db_user.telegram_user_id), p_type, p_id)
        if not pos:
            await update.callback_query.answer("⚠️ Not found.")
            return
        text = await _render_observed_card(context, pos)
        status = getattr(pos, "unified_status", "CLOSED")
        is_trade = getattr(pos, "is_user_trade", False)
        kb = None
        if (status in ["ACTIVE", "WATCHLIST"] and getattr(pos, 'native_order_kind', None) != 'PLAN'):
            kb = build_user_trade_control_keyboard(p_id, getattr(pos, "orm_status_value", None), getattr(pos, "market_assumed", None) is True) if is_trade else analyst_control_panel_keyboard(pos)
        back = [InlineKeyboardButton("⬅️ Back", callback_data=CallbackBuilder.create(CallbackNamespace.MGMT, "show_list", source, page))]
        if kb:
            new_kb = list(kb.inline_keyboard)
            new_kb.append(back)
            kb = InlineKeyboardMarkup(new_kb)
        else: kb = InlineKeyboardMarkup([back])
        await safe_edit_message(context.bot, update.callback_query.message.chat_id, update.callback_query.message.message_id, text, kb)

    @staticmethod
    async def show_submenu(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, callback: TypedCallback):
        rec_id = callback.get_int(0)
        trade_service = get_service(context, "trade_service", TradeService)
        pos = trade_service.get_position_details_for_user(db_session, str(db_user.telegram_user_id), "rec", rec_id)
        if not pos:
            await update.callback_query.answer("⚠️ Not found.")
            return
        text = await _render_observed_card(context, pos)
        
        # ✅ FIX: Changed from 'kb_rows = ()' to 'kb_rows = []' (from v200)
        kb_rows = []
        
        act = callback.action
        if act in [ManagementAction.EDIT_MENU.value, "edit_menu"]: kb_rows = build_trade_data_edit_keyboard(rec_id).inline_keyboard
        elif act in [ManagementAction.CLOSE_MENU.value, "close_menu"]: kb_rows = build_close_options_keyboard(rec_id).inline_keyboard
        elif act in [ManagementAction.PARTIAL_CLOSE_MENU.value, "partial_close_menu"]: kb_rows = build_partial_close_keyboard(rec_id).inline_keyboard
        elif act in [ManagementAction.SHOW_MENU.value, "show_menu"]: kb_rows = build_exit_management_keyboard(pos).inline_keyboard
        
        # ✅ FIX: Properly convert to list for appending
        kb_rows = list(kb_rows) if isinstance(kb_rows, tuple) else kb_rows
        
        back = [InlineKeyboardButton("⬅️ Back", callback_data=CallbackBuilder.create(CallbackNamespace.POSITION, CallbackAction.SHOW, 'rec', rec_id))]
        kb_rows.append(back)
        await safe_edit_message(context.bot, update.callback_query.message.chat_id, update.callback_query.message.message_id, text, InlineKeyboardMarkup(kb_rows))

    @staticmethod
    async def handle_edit_selection(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, callback: TypedCallback):
        query = update.callback_query
        
        # ✅ FIX: Check for private chat only (from v200)
        if query.message.chat.type != "private":
            await query.answer("⚠️ Use Private Chat to edit.", show_alert=True)
            return
            
        await query.answer()
        rec_id, action = callback.get_int(0), callback.action
        session = SessionContext(context)
        state = {"action": action, "rec_id": rec_id, "chat_id": query.message.chat_id, "message_id": query.message.message_id, "ts": time.time()}
        session.set_input_state(state)
        context.user_data["last_input_state"] = state
        prompt = {
            ManagementAction.EDIT_SL.value: "🔢 Enter new <b>Stop Loss</b>:",
            ManagementAction.SET_FIXED.value: "🎯 Enter <b>Profit Stop</b> price:",
            ManagementAction.SET_TRAILING.value: "📉 Enter <b>Trailing Distance</b>: up to 10 is a percent (0.5 = 0.5%) of the best price reached, above 10 is a price distance. End with % to force a percent at any size (e.g. 12%).",
            ManagementAction.EDIT_TP.value: "🎯 Enter Targets as price and share to close, e.g. <code>91k@50 93k@50</code> (50 = 50% of the position). Shares must total at most 100.",
            ManagementAction.EDIT_NOTES.value: "📝 Enter <b>Notes</b>:",
            ManagementAction.CLOSE_MANUAL.value: "💸 Enter <b>Exit Price</b>:",
            ManagementAction.EDIT_ENTRY.value: "🚪 Enter <b>Entry Price</b>:",
            "add_notes": "📝 Enter <b>Notes</b>:"
        }.get(action, "Enter value:")
        await safe_edit_message(context.bot, query.message.chat_id, query.message.message_id, f"{prompt}\n\n<i>Reply here.</i>", None)

    @staticmethod
    async def handle_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user):
        session = SessionContext(context)
        state = session.get_input_state() or context.user_data.get("last_input_state")
        if not state: return
        if not _prompt_is_fresh(state.get("ts"), time.time()):
            # Expired, or a prompt stored before timestamps existed (fail closed): never apply it to the old record.
            session.clear_input_state()
            context.user_data.pop("last_input_state", None)
            await update.message.reply_text(_INPUT_EXPIRED_TEXT)
            return
        text_val = update.message.text.strip()
        action, rec_id = state.get("action"), state.get("rec_id")
        if action == "add_notes": action = ManagementAction.EDIT_NOTES.value
        lifecycle = get_service(context, "lifecycle_service", LifecycleService)
        uid = str(db_user.telegram_user_id)
        try:
            reply = "✅ Done"
            if action in [ManagementAction.EDIT_SL.value, ManagementAction.SET_FIXED.value, ManagementAction.SET_TRAILING.value, ManagementAction.CLOSE_MANUAL.value, ManagementAction.EDIT_ENTRY.value]:
                trailing_unit = None
                if action == ManagementAction.SET_TRAILING.value and text_val.endswith("%"):
                    # F-50: an explicit % suffix stores the percentage unit at any size (parse_number rejects it).
                    parsed_trailing = parse_trailing_distance(text_val)
                    val = parsed_trailing["value"] if parsed_trailing else None
                    trailing_unit = "percentage"
                else:
                    val = parse_number(text_val)
                if not val or val <= 0: 
                    await update.message.reply_text("❌ Invalid number.")
                    return
                if action == ManagementAction.EDIT_SL.value: await lifecycle.update_sl_for_user_async(rec_id, uid, val, db_session)
                elif action == ManagementAction.SET_FIXED.value: await lifecycle.set_exit_strategy_async(rec_id, uid, "FIXED", price=val, active=True, session=db_session)
                elif action == ManagementAction.SET_TRAILING.value:
                    # A bare number stores the legacy unit marker, so the <=10 heuristic still applies to it.
                    await lifecycle.set_exit_strategy_async(rec_id, uid, "TRAILING", trailing_value=val, trailing_unit=trailing_unit, active=True, session=db_session)
                elif action == ManagementAction.CLOSE_MANUAL.value: await lifecycle.close_recommendation_async(rec_id, uid, exit_price=val, db_session=db_session, reason="MANUAL_PRICE")
                elif action == ManagementAction.EDIT_ENTRY.value: await lifecycle.update_entry_and_notes_async(rec_id, uid, new_entry=val, new_notes=None, db_session=db_session)
            elif action == ManagementAction.EDIT_TP.value:
                tokens = normalize_edit_targets_text(text_val)
                targets = parse_targets_list(tokens)
                if not targets: raise ValueError("Invalid targets")
                await lifecycle.update_targets_for_user_async(rec_id, uid, targets, db_session)
            elif action == ManagementAction.EDIT_NOTES.value:
                await lifecycle.update_entry_and_notes_async(rec_id, uid, new_entry=None, new_notes=text_val, db_session=db_session)
            if action == ManagementAction.EDIT_SL.value and _take_card_update_failed(db_session):
                reply = _CARD_FAILED_SAVED
            await update.message.reply_text(reply)
            session.clear_input_state()
            context.user_data.pop("last_input_state", None)
            try:
                rec = lifecycle.repo.get(db_session, rec_id)
                ent = lifecycle.repo._to_entity(rec)
                txt = await _render_observed_card(context, ent)
                kb = analyst_control_panel_keyboard(ent)
                await context.bot.edit_message_text(chat_id=state['chat_id'], message_id=state['message_id'], text=txt, reply_markup=kb, parse_mode=ParseMode.HTML)
            except Exception as _exc: _log_swallowed(log, "management_handlers:293", _exc, level=logging.WARNING)
        except Exception as e:
            _log_swallowed(log, "management_handlers:text_input", e, level=logging.WARNING)
            await update.message.reply_text(_user_error_text(e))

    @staticmethod
    async def _deliver_outcome(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> bool:
        """Send the action outcome ONCE as a normal bot message (static text only, no parse mode).

        The immediate "Processing..." callback answer stays as the acknowledgement. The outcome does NOT depend on a
        second answer of the same callback query (whether Telegram honours one is not established). A failed send is logged
        by exception type only and never turns a committed action into a reported failure."""
        try:
            await context.bot.send_message(chat_id=update.callback_query.message.chat_id, text=text)
            return True
        except Exception as _exc:
            _log_swallowed(log, "management_handlers:outcome_send", _exc, level=logging.WARNING)
            return False

    @staticmethod
    async def _refresh_panel_after_action(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, rec_id: int) -> None:
        """Best-effort panel refresh after a committed action. A failure is logged by type and never reported as a failed action."""
        try:
            await PortfolioController.show_position(update, context, db_session, db_user, TypedCallback("pos", "sh", ["rec", str(rec_id)]))
        except Exception as _exc:
            _log_swallowed(log, "management_handlers:panel_refresh", _exc, level=logging.WARNING)

    @staticmethod
    async def handle_immediate_action(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, callback: TypedCallback):
        query = update.callback_query
        await query.answer("Processing...")
        rec_id = callback.get_int(0)
        lifecycle = get_service(context, "lifecycle_service", LifecycleService)
        price_svc = get_service(context, "price_service", PriceService)
        try:
            msg = None
            if callback.action == ManagementAction.MOVE_TO_BE.value:
                await lifecycle.move_sl_to_breakeven_async(rec_id, db_session, user_id=str(db_user.telegram_user_id))
                msg = "🛡️ SL at Breakeven"
                if _take_card_update_failed(db_session):
                    msg = "🛡️ SL at Breakeven (saved). ⚠️ The channel card could not be updated."
            elif callback.action == ManagementAction.CANCEL_STRATEGY.value:
                await lifecycle.set_exit_strategy_async(rec_id, str(db_user.telegram_user_id), "NONE", active=False, session=db_session)
                msg = "❌ Strategy Cancelled"
            elif callback.action == ManagementAction.CLOSE_MARKET.value:
                rec = lifecycle.repo.get(db_session, rec_id)
                lp = await price_svc.get_cached_price(rec.asset, rec.market, True, allow_coingecko=False)
                if not lp or Decimal(str(lp)) <= 0:
                    raise ValueError("Trusted market price is unavailable")
                await lifecycle.close_recommendation_async(rec_id, str(db_user.telegram_user_id), Decimal(str(lp)), db_session, "MANUAL")
                msg = "💰 Closed Market"
        except Exception as e:
            _log_swallowed(log, "management_handlers:action", e, level=logging.WARNING)
            await PortfolioController._deliver_outcome(update, context, _user_error_text(e))
            return
        # The action committed (or there was nothing to do): report it once, then refresh the panel. Neither step can
        # turn a committed action into a reported failure.
        if msg:
            await PortfolioController._deliver_outcome(update, context, msg)
        await PortfolioController._refresh_panel_after_action(update, context, db_session, db_user, rec_id)

    @staticmethod
    async def handle_partial_close_fixed(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, callback: TypedCallback):
        query = update.callback_query
        await query.answer("Processing...")
        rec_id, pct = callback.get_int(0), callback.get_str(1)
        lifecycle = get_service(context, "lifecycle_service", LifecycleService)
        price_svc = get_service(context, "price_service", PriceService)
        try:
            rec = lifecycle.repo.get(db_session, rec_id)
            lp = await price_svc.get_cached_price(rec.asset, rec.market, True, allow_coingecko=False)
            if not lp or Decimal(str(lp)) <= 0:
                raise ValueError("Trusted market price is unavailable")
            await lifecycle.partial_close_async(rec_id, str(db_user.telegram_user_id), Decimal(pct), Decimal(str(lp)), db_session, "MANUAL")
        except Exception as e:
            _log_swallowed(log, "management_handlers:action", e, level=logging.WARNING)
            await PortfolioController._deliver_outcome(update, context, _user_error_text(e))
            return
        await PortfolioController._deliver_outcome(update, context, f"✅ Closed {format(Decimal(pct).normalize(), 'f')}%")
        await PortfolioController._refresh_panel_after_action(update, context, db_session, db_user, rec_id)

    # --- ✅ MODIFIED: REFRESH HANDLER (SUBSCRIPTION GATE) ---
    @staticmethod
    async def handle_refresh(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user: Optional[User], callback: TypedCallback):
        """
        ✅ FIXED: Accepts optional db_user.
        Smartly routes based on context (Private vs Public).
        """
        query = update.callback_query
        rec_id = callback.get_int(0)
        
        # 1. Private Chat (Analyst/Trader Management)
        if update.effective_chat.type == "private":
            if not db_user or not db_user.is_active:
                await query.answer("🚫 Access Denied: Account not active.", show_alert=True)
                return
                
            await PortfolioController.show_position(
                update, context, db_session, db_user, 
                TypedCallback("pos", "sh", ["rec", str(rec_id)])
            )
            await query.answer("Refreshed (Panel View)")
            return

        # 2. Public Channel (View-Only Refresh)
        #    Does NOT check for user authentication.
        try:
            lifecycle = get_service(context, "lifecycle_service", LifecycleService)
            # Get Recommendation (Read-Only)
            rec_orm = lifecycle.repo.get(db_session, rec_id)
            if not rec_orm:
                await query.answer("⚠️ Signal Not Found")
                return
            
            grant = None
            if carries_plan(rec_orm):
                chat = update.effective_chat
                message = getattr(query, 'message', None)
                actor_id = getattr(getattr(update, 'effective_user', None), 'id', None)
                if (getattr(chat, 'type', None) != 'channel' or not db_user or not db_user.is_active
                        or type(actor_id) is not int or actor_id != db_user.telegram_user_id
                        or getattr(message, 'chat_id', None) != chat.id):
                    await query.answer("⚠️ Signal Not Found")
                    return
                grant = await authorize_plan_source(db_session, context.bot, actor_telegram_id=actor_id,
                                                    message_scope=(rec_id, chat.id, message.message_id))
                if grant is None:
                    await query.answer("⚠️ Signal Not Found")
                    return
            rec_entity = lifecycle.repo._to_entity(rec_orm)
            text = await _render_observed_card(context, rec_entity, channel_refresh=True)

            # Refresh uses only the existing, verified destination.
            kb = (public_channel_keyboard(rec_id, context.bot.username, plan_delivery_id=grant.source.delivery_id)
                  if grant else public_channel_keyboard(rec_id, context.bot.username))
            
            outcome = await _edit_message_outcome(context.bot, query.message.chat_id, query.message.message_id, text, kb)
            has_price = getattr(rec_entity, "live_price", None) is not None
            status = getattr(rec_entity, "status", None)
            closed = getattr(status, "value", status) == "CLOSED"
            if outcome in {_MessageEditOutcome.MISSING, _MessageEditOutcome.FAILED}:
                await query.answer("⚠️ Update Failed")
            elif outcome is _MessageEditOutcome.UNCHANGED:
                if has_price or closed:
                    await query.answer("البطاقة محدثة بالفعل. لم يطرأ تغيير.")
                else:
                    await query.answer("لم تتغير البطاقة. سعر المنصة الموثّق غير متاح الآن.")
            elif has_price:
                await query.answer("✅ Prices Updated")
            elif closed:
                await query.answer("✅ تم تحديث البطاقة")
            else:
                await query.answer("تم تحديث البطاقة. سعر المنصة الموثّق غير متاح الآن.")
            
        except Exception as e:
            _log_swallowed(log, "management_handlers:public_refresh", e, level=logging.ERROR)
            await query.answer("⚠️ Update Failed")

ORPHAN_CREATION_NOTICE = "⚠️ هذه المعاينة لم تعد صالحة. أرسل /newrec للبدء من جديد."


async def _answer_orphan_creation_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, owner_state=None) -> None:
    """A creation-flow button (review card, channel picker, wizard step) is owned by the creation conversation (group 0).
    Its state lives in memory and is cleared at startup, while the draft is restored from persisted user_data, so after a
    restart nothing answered the button at all. Answer it unless the conversation is live or the handler already answered
    (it records the callback id first; this group runs after it for the same update, even when the conversation ended)."""
    from capitalguard.interfaces.telegram.conversation_handlers import REVIEW_ANSWERED_KEY, _creation_conversation_active
    query = update.callback_query
    if query is None:
        return
    if context.user_data.get(REVIEW_ANSWERED_KEY) == getattr(query, "id", None):
        context.user_data.pop(REVIEW_ANSWERED_KEY, None)
        return
    if _creation_conversation_active(update, context):
        # A live conversation owns the button only in its owner state (review card: AWAITING_REVIEW, channel picker:
        # AWAITING_CHANNELS). In any other state (an old card, a different step) the click is stale and must be answered.
        from capitalguard.interfaces.telegram.conversation_handlers import _creation_conversation_state
        state = _creation_conversation_state(update, context)
        if owner_state is None or state is None or state == owner_state:
            return
    try:
        await query.answer(ORPHAN_CREATION_NOTICE, show_alert=True)
    except Exception as _e:
        log.warning("orphan creation callback: could not answer error_type=%s", type(_e).__name__)


async def on_orphan_wizard_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _answer_orphan_creation_callback(update, context)


class ActionRouter:
    @classmethod
    async def dispatch(cls, update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user):
        query = update.callback_query
        data = TypedCallback.parse(query.data)
        
        # Refresh logic is handled separately via on_public_refresh_callback
        if data.action == ManagementAction.REFRESH.value:
             return # Should be caught by specific handler

        # F-32 (B14): recommendation management is analyst-only at the router, not only at the
        # service's owner check. Trader-owned positions (POSITION) and the hub (MGMT) stay
        # active-user paths; require_analyst_user has no admin override, and this gate matches it.
        if data.namespace in (CallbackNamespace.RECOMMENDATION.value, CallbackNamespace.EXIT_STRATEGY.value):
            if not db_user or db_user.user_type != UserTypeEntity.ANALYST:
                log.warning("Blocked non-analyst on %s:%s (user %s).", data.namespace, data.action,
                            getattr(db_user, "telegram_user_id", None))
                await query.answer("🚫 Permission Denied: Analysts only.", show_alert=True)
                return

        # Channel-picker buttons belong to the creation conversation; the router has no branch for them.
        if data.namespace == CallbackNamespace.PUBLICATION.value:
            from capitalguard.interfaces.telegram.conversation_handlers import AWAITING_CHANNELS
            return await _answer_orphan_creation_callback(update, context, owner_state=AWAITING_CHANNELS)

        # Normal Private Chat Handling
        if data.namespace == CallbackNamespace.MGMT.value:
            if data.action == ManagementAction.HUB.value: return await PortfolioController.show_hub(update, context, db_session, db_user)
            if data.action == ManagementAction.SHOW_LIST.value: return await PortfolioController.handle_list_navigation(update, context, db_session, db_user, data)
        if data.namespace == CallbackNamespace.POSITION.value:
            if data.action == CallbackAction.CONFIRM_MARKET.value:
                return await PortfolioController.confirm_market(update, context, db_session, db_user, data)
            return await PortfolioController.show_position(update, context, db_session, db_user, data)
        
        if data.namespace == CallbackNamespace.RECOMMENDATION.value or data.namespace == CallbackNamespace.EXIT_STRATEGY.value:
            INPUT_ACTIONS = [
                ManagementAction.EDIT_SL.value, ManagementAction.EDIT_TP.value, 
                ManagementAction.EDIT_ENTRY.value, ManagementAction.EDIT_NOTES.value,
                ManagementAction.SET_FIXED.value, ManagementAction.SET_TRAILING.value,
                ManagementAction.CLOSE_MANUAL.value, "add_notes"
            ]
            if data.namespace == CallbackNamespace.RECOMMENDATION.value and data.action in ("add_notes", "publish", "choose_channels", ManagementAction.CANCEL_STRATEGY.value) and data.get_int(0) is None:
                # Review-card buttons (Add Notes, Publish Now, Cancel Creation) carry a creation draft token, not a recommendation id.
                # The creation conversation (group 0) owns them; taking Add Notes here stored a management input state with no rec id,
                # so the notes reply was read as a management edit and failed with "Not found".
                # Only the live conversation owns these buttons: see _answer_orphan_creation_callback.
                from capitalguard.interfaces.telegram.conversation_handlers import AWAITING_REVIEW
                await _answer_orphan_creation_callback(update, context, owner_state=AWAITING_REVIEW)
                return
            if data.action in INPUT_ACTIONS:
                return await PortfolioController.handle_edit_selection(update, context, db_session, db_user, data)
            if data.action in [ManagementAction.CLOSE_MARKET.value, ManagementAction.MOVE_TO_BE.value, ManagementAction.CANCEL_STRATEGY.value]:
                return await PortfolioController.handle_immediate_action(update, context, db_session, db_user, data)
            if data.action == ManagementAction.PARTIAL.value:
                return await PortfolioController.handle_partial_close_fixed(update, context, db_session, db_user, data)
            if data.action in ["edit_menu", "close_menu", "partial_close_menu", "show_menu", ManagementAction.EDIT_MENU.value, ManagementAction.CLOSE_MENU.value, ManagementAction.PARTIAL_CLOSE_MENU.value, ManagementAction.SHOW_MENU.value]: 
                return await PortfolioController.show_submenu(update, context, db_session, db_user, data)

@uow_transaction
@require_active_user
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    await ActionRouter.dispatch(update, context, db_session, db_user)

# --- ✅ NEW: PUBLIC REFRESH HANDLER WITH SUBSCRIPTION GATE ---
@uow_transaction
async def on_public_refresh_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user=None, **kwargs):
    """
    Special handler for the REFRESH action.
    Logic:
    1. If user is Registered -> Refresh the price inside the channel.
    2. If user is Guest -> Redirect them to the bot to subscribe (Growth Hack).
    """
    query = update.callback_query
    
    # محاولة جلب المستخدم للتحقق من حالته
    if not db_user:
        try:
            # نستخدم دالة المساعد الموجودة لجلب المستخدم أو التحقق منه
            # ملاحظة: في القنوات العامة update.effective_user قد يكون موجوداً للشخص الذي ضغط الزر
            db_user = get_db_user(update, context, db_session)
        except Exception:
            db_user = None

    # التحقق: هل هو مستخدم مسجل ونشط؟
    if not db_user or not db_user.is_active:
        # 🚀 GROWTH HACK: توجيه المستخدم للبوت للتسجيل
        bot_username = context.bot.username or "CapitalGuardBot"
        # رابط يبدأ البوت برسالة خاصة
        deep_link = f"https://t.me/{bot_username}?start=subscribe_from_channel"
        
        try:
            # هذا الأمر يظهر رسالة منبثقة (Alert) وزر ينقل المستخدم للبوت فوراً
            await query.answer(
                text="🔒 هذه الميزة حصرية للمشتركين!\nاضغط هنا لتفعيل اشتراكك مجاناً ومتابعة الأسعار لحظياً.",
                show_alert=True, # يظهر نافذة منبثقة
                url=deep_link    # ينقل المستخدم للبوت عند الضغط على "موافق" أو الزر
            )
        except Exception as e:
            _log_swallowed(log, "management_handlers:guest_redirect", e, level=logging.ERROR)
        return

    # إذا كان مسجلاً، نتابع عملية التحديث الطبيعية
    data = TypedCallback.parse(query.data)
    await PortfolioController.handle_refresh(update, context, db_session, db_user, data)

@uow_transaction
@require_active_user
async def on_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    await PortfolioController.handle_text_input(update, context, db_session, db_user)

@uow_transaction
@require_active_user
async def portfolio_command_entry(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    await PortfolioController.show_hub(update, context, db_session, db_user)

def _channel_open_counts(trades):
    """Group personal trades by their watched channel: per channel, the not-yet-closed counts only. Closed-trade
    performance (selection, wins/losses, cumulative sum, basis split) is NEVER recomputed here — PerformanceService
    is its one owner; this handler consumes get_trader_performance_report(watched_channel_id=...)."""
    counts = {}
    for t in trades:
        ch = t.watched_channel      # never None here: the read excludes channel-less (direct) trades
        c = counts.setdefault(ch.id, {"title": ch.channel_title or str(ch.telegram_channel_id), "pending": 0, "activated": 0})
        if t.status in (UserTradeStatusEnum.WATCHLIST, UserTradeStatusEnum.PENDING_ACTIVATION):
            c["pending"] += 1
        elif t.status == UserTradeStatusEnum.ACTIVATED:
            c["activated"] += 1
    return counts

def _contract_summary_lines(report: dict) -> list:
    """Stage B: summary lines rendered straight from the A1 aggregation contract — the explicit
    denominator, excluded rows (never silently dropped from the denominator) and the
    not-a-capital-return assumption. The headline itself stays the report's aggregate_score."""
    contract = report.get("result_contract") or {}
    lines = []
    denominator = contract.get("denominator")
    if isinstance(denominator, int):
        lines.append(f"🧮 المقام: {denominator} صفقة مفعلة مغلقة")
    excluded = contract.get("excluded") or {}
    excluded_total = sum(int(v) for v in excluded.values()) if excluded else 0
    if excluded_total:
        reasons = " · ".join(f"{k}: {v}" for k, v in excluded.items())
        lines.append(f"⚪ مستبعدة بلا نتيجة مقاسة: {excluded_total} ({reasons}) — لا تدخل المقام")
    if contract.get("not_capital_return"):
        lines.append("ℹ️ مجموع نسب عائد سعري — ليس عائد رأس مال")
    return lines


@uow_transaction
@require_active_user
async def channel_portfolios_command_entry(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    """«محافظ القنوات» (policy PR slice C, v4.1): one portfolio per channel. The trader opens this view and enters each
    channel's portfolio through its button. Personal trades only; channel-less (direct) trades live in «صفقاتي»."""
    trades = RecommendationRepository().get_personal_trades_for_channel_portfolios(db_session, db_user.id)
    counts = _channel_open_counts(trades)
    if not counts:
        await update.message.reply_text("🗂 محافظ القنوات\nلا محافظ قنوات بعد.")
        return
    perf = get_service(context, "performance_service", PerformanceService)
    lines = ["🗂 محافظ القنوات"]
    buttons = []
    for cid in sorted(counts, key=lambda i: counts[i]["title"] or ""):
        c = counts[cid]
        report = perf.get_trader_performance_report(db_session, db_user.id, watched_channel_id=cid)
        closed = report.get("total_trades")
        closed_txt = str(closed) if isinstance(closed, int) else "غير متاح"
        lines.append(f"• {c['title']} — مفتوحة {c['pending'] + c['activated']} / مغلقة {closed_txt}")
        buttons.append([InlineKeyboardButton(c["title"], callback_data=f"chpf:{cid}")])
    await update.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons))

@uow_transaction
async def on_channel_portfolio_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user=None, **kwargs):
    """Enters one channel's portfolio. The read is scoped to the pressing user, so a button never shows someone else's."""
    query = update.callback_query
    try:
        _, cid_txt = (query.data or "").split(":")
        cid = int(cid_txt)
    except (ValueError, AttributeError):
        await query.answer()
        return
    if db_user is None:
        await query.answer()
        return
    trades = RecommendationRepository().get_personal_trades_for_channel_portfolios(db_session, db_user.id)
    a = _channel_open_counts(trades).get(cid)
    if a is None:
        await query.answer("لا محفظة لهذه القناة.", show_alert=True)
        return
    perf = get_service(context, "performance_service", PerformanceService)
    report = perf.get_trader_performance_report(db_session, db_user.id, watched_channel_id=cid)
    await query.answer()
    if report.get("error"):
        await query.edit_message_text(
            f"🗂 محفظة قناة {a['title']}\n"
            f"🟡 بانتظار التفعيل: {a['pending']}\n"
            f"🟢 مفعّلة: {a['activated']}\n"
            "⚫ مغلقة بعد التفعيل: تعذر حساب الأداء"
        )
        return
    # D2 option A: the closed-trade sum mixes valuation bases; the mix is stated next to it, never hidden.
    legacy = int(report.get("legacy_trades") or 0) + int(report.get("incomplete_trades") or 0)
    weighted = int(report.get("weighted_trades") or 0)
    basis_note = f"\n⚖️ يشمل المجموع {legacy} صفقة مقيّمة بآخر خروج فقط و{weighted} موزونة الحجم." if legacy > 0 else ""
    await query.edit_message_text(
        f"🗂 محفظة قناة {a['title']}\n"
        f"🟡 بانتظار التفعيل: {a['pending']}\n"
        f"🟢 مفعّلة: {a['activated']}\n"
        f"⚫ مغلقة بعد التفعيل: {report['total_trades']} — رابحة {report['winning_trades']} / خاسرة {report['losing_trades']} / تعادل {report.get('breakeven_trades', 0)}\n"
        f"📈 مجموع نسب الصفقات المغلقة: {report['aggregate_score']}"
        f"{basis_note}"
        + ("\n" + "\n".join(_contract_summary_lines(report)) if _contract_summary_lines(report) else "")
    )

@uow_transaction
@require_active_user
async def my_trades_command_entry(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    """«صفقاتي» (policy PR slice B, v4.1): the trader's OWN trades as a STANDALONE view - not inside a card's text and
    not beside a channel name. Reads only: open personal trades (WATCH items are excluded
    by UserTrade.is_personal) and the closed-activated performance summary. Nothing is written."""
    open_trades = RecommendationRepository().get_open_trades_for_trader(db_session, db_user.id)
    counts = TradeService.count_open_trades(open_trades)
    pending, active = counts["pending"], counts["active"]
    report = get_service(context, "performance_service", PerformanceService).get_trader_performance_report(db_session, db_user.id)
    closed = report.get("total_trades", 0)
    if not open_trades and not closed:
        if report.get("error"):
            await update.message.reply_text("📊 صفقاتي\n⚠️ قراءة الأداء غير متاحة الآن.")
        else:
            await update.message.reply_text("📊 صفقاتي\nلا صفقات بعد.")
        return
    lines = ["📊 صفقاتي",
             f"🟡 بانتظار التفعيل: {pending}",
             f"🟢 مفعّلة: {active}"]
    if report.get("error"):
        lines.append("⚫ المغلقة: غير متاح الآن.")
    else:
        lines.append(f"⚫ مغلقة بعد التفعيل: {closed} — رابحة {report.get('winning_trades', 0)} / خاسرة {report.get('losing_trades', 0)} / تعادل {report.get('breakeven_trades', 0)}")
        lines.append(f"📈 مجموع نسب الصفقات المغلقة: {report.get('aggregate_score', '0%')}")
        lines.extend(_contract_summary_lines(report))
    await update.message.reply_text("\n".join(lines))

@uow_transaction
@require_active_user
async def pending_command_entry(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    """/pending (owner decision 2026-12-06, split out of #495): the analyst's own PENDING
    recommendations, N separate messages, one per recommendation, each with Cancel / Continue
    monitoring. Display only — acting happens through the message buttons."""
    from capitalguard.application.services.pending_reminder_service import send_pending_list
    from capitalguard.infrastructure.notify.telegram import TelegramNotifier
    notifier = get_service(context, "notifier", TelegramNotifier)
    found, sent = await send_pending_list(notifier, db_session, db_user)
    if update.message and found == 0:
        await update.message.reply_text("✅ You have no pending recommendations.")
    elif update.message and sent == 0:
        # Recs exist but every send failed (e.g. blocked chat): say so instead of staying silent.
        await update.message.reply_text("⚠️ Could not deliver your pending list right now — please try again in a moment.")

async def resolve_pending_reminder_callback(
    action: str, rec_id: int, db_user, db_session, lifecycle: LifecycleService,
) -> str:
    """A6: answer a weekly PENDING awareness notice. Returns the outcome message.

    "cancel" uses the #490 cancellation semantics through close_recommendation_async — for a
    PENDING recommendation that never activated this records a cancellation, never a market
    result. "continue" changes nothing; the notice repeats next interval.
    """
    if action == "continue":
        return "👁 Monitoring continues. The notice repeats while the recommendation stays pending."
    from capitalguard.infrastructure.db.models import RecommendationStatusEnum

    # This notice can outlive the record's pending state. Refresh under the same
    # row lock and transaction used by the existing cancellation writer.
    rec = RecommendationRepository().get_for_update(db_session, rec_id)
    if rec is None:
        raise ValueError("Recommendation not found; no cancellation was recorded by this action.")
    if db_user is None or rec.analyst_id != db_user.id:
        raise PermissionError("Only the analyst who owns this recommendation can cancel it.")
    if rec.status == RecommendationStatusEnum.CLOSED:
        raise ValueError("Recommendation is already closed; no cancellation was recorded by this action.")
    if rec.status != RecommendationStatusEnum.PENDING:
        raise ValueError("Recommendation is no longer pending; no cancellation was recorded by this action.")
    await lifecycle.close_recommendation_async(
        rec_id, str(db_user.telegram_user_id), Decimal("0"), db_session, reason="MANUAL_CLOSE"
    )
    return f"🚫 Recommendation #{rec_id} cancelled before activation. No entry or result was recorded."


@uow_transaction
async def on_pending_reminder_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user=None, **kwargs):
    query = update.callback_query
    try:
        _, action, rec_id_txt = (query.data or "").split(":")
        rec_id = int(rec_id_txt)
    except (ValueError, AttributeError):
        await query.answer()
        return
    lifecycle = get_service(context, "lifecycle_service", LifecycleService)
    try:
        outcome = await resolve_pending_reminder_callback(action, rec_id, db_user, db_session, lifecycle)
    except PermissionError as e:
        await query.answer(str(e), show_alert=True)
        return
    except ValueError as e:
        # e.g. the recommendation activated since the notice; cancelling needs a real exit price
        # and belongs in the control panel.
        await query.answer(f"Cannot cancel here: {e}", show_alert=True)
        return
    await query.answer(outcome)
    try:
        from capitalguard.interfaces.telegram.keyboards import pending_reminder_keyboard
        # Keep every other rec on the notice actionable: rebuild the keyboard without the acted
        # row instead of replacing the whole text (which would drop the keyboard entirely).
        remaining: list[int] = []
        markup = getattr(query.message, "reply_markup", None)
        for row in (getattr(markup, "inline_keyboard", None) or []):
            for btn in row:
                parts = (getattr(btn, "callback_data", "") or "").split(":")
                if len(parts) == 3 and parts[0] == "pending_reminder" and parts[2].isdigit() and int(parts[2]) != rec_id:
                    remaining.append(int(parts[2]))
        marker = "🚫" if action == "cancel" else "👁"
        lines = (getattr(query.message, "text", "") or "").split("\n")
        new_lines = [f"{marker} {line}" if line.startswith(f"#{rec_id} ") else line for line in lines]
        if not any(line.startswith(f"{marker} #{rec_id} ") for line in new_lines):
            new_lines.append(f"{marker} #{rec_id}: {outcome}")
        await query.edit_message_text(
            "\n".join(new_lines),
            reply_markup=pending_reminder_keyboard(remaining) if remaining else None,
        )
    except Exception as _e:
        # The answer already reached the analyst; a stale notice message that cannot be edited is
        # cosmetic and must not fail the handler, but it is always logged.
        log.warning("pending reminder: could not edit notice message rec_id=%s error_type=%s", rec_id, type(_e).__name__)


async def resolve_tracked_reminder_callback(
    action: str, trade_id: int, db_user, db_session, lifecycle: LifecycleService,
) -> str:
    """Weekly tracked-items notice (owner 86489571; row-owner delivery is Waffar's declared applied
    interpretation). "continue" changes nothing; the notice repeats next interval. "cancel" ends the
    tracking with no entry and no market result: a personal pending row through the existing cancel path,
    a WATCH item through the one terminal writer (CANCELLED). Nothing ever ends on its own."""
    if action == "continue":
        return "👁 Monitoring continues. The notice repeats while the item stays open."
    from capitalguard.infrastructure.db.models import UserTrade as _UT, UserTradeStatusEnum as _UTS
    row = db_session.get(_UT, trade_id)
    if row is None or row.user_id != db_user.id:
        raise PermissionError("This is not your tracked item.")
    if row.is_personal:
        if row.status not in (_UTS.WATCHLIST, _UTS.PENDING_ACTIVATION):
            raise ValueError("the item is no longer pending")
        await lifecycle.cancel_pending_user_trade_async(str(db_user.telegram_user_id), trade_id, db_session)
        return "🚫 Cancelled — no entry, no result."
    if row.status != _UTS.WATCHLIST:
        raise ValueError("the item already ended")
    await lifecycle.process_watch_terminal_event(trade_id, "CANCELLED")
    return "🚫 Tracking ended — no market result."


@uow_transaction
async def on_tracked_reminder_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user=None, **kwargs):
    """Answers to the weekly tracked-items awareness notice (Cancel / Continue monitoring)."""
    query = update.callback_query
    try:
        _, action, trade_id_txt = (query.data or "").split(":")
        trade_id = int(trade_id_txt)
    except (ValueError, AttributeError):
        await query.answer()
        return
    if db_user is None:
        await query.answer()
        return
    lifecycle = get_service(context, "lifecycle_service", LifecycleService)
    try:
        outcome = await resolve_tracked_reminder_callback(action, trade_id, db_user, db_session, lifecycle)
    except PermissionError as e:
        await query.answer(str(e), show_alert=True)
        return
    except ValueError as e:
        await query.answer(f"Cannot cancel here: {e}", show_alert=True)
        return
    await query.answer(outcome)
    try:
        from capitalguard.interfaces.telegram.keyboards import tracked_reminder_keyboard
        remaining: list[int] = []
        markup = getattr(query.message, "reply_markup", None)
        for kb_row in (getattr(markup, "inline_keyboard", None) or []):
            for btn in kb_row:
                parts = (getattr(btn, "callback_data", "") or "").split(":")
                if len(parts) == 3 and parts[0] == "tracked_reminder" and parts[2].isdigit() and int(parts[2]) != trade_id:
                    remaining.append(int(parts[2]))
        marker = "🚫" if action == "cancel" else "👁"
        lines = (getattr(query.message, "text", "") or "").split("\n")
        new_lines = [f"{marker} {line}" if line.startswith(f"#{trade_id} ") else line for line in lines]
        if not any(line.startswith(f"{marker} #{trade_id} ") for line in new_lines):
            new_lines.append(f"{marker} #{trade_id}: {outcome}")
        await query.edit_message_text(
            "\n".join(new_lines),
            reply_markup=tracked_reminder_keyboard(remaining) if remaining else None,
        )
    except Exception as _e:
        log.warning("tracked reminder: could not edit notice message trade_id=%s error_type=%s", trade_id, type(_e).__name__)


def register_management_handlers(app: Application):
    app.add_handler(CommandHandler(["myportfolio", "open"], portfolio_command_entry))
    # /pending: on-demand list of the analyst's own PENDING recommendations (N separate messages).
    app.add_handler(CommandHandler("pending", pending_command_entry))
    
    # ✅ REGISTER PUBLIC REFRESH FIRST (Bypass global auth)
    # Matches "rec:refresh:..."
    app.add_handler(CallbackQueryHandler(
        on_public_refresh_callback, 
        pattern=rf"^{CallbackNamespace.RECOMMENDATION.value}:{ManagementAction.REFRESH.value}"
    ), group=1)

    # A6: answers to the weekly PENDING awareness notice (Cancel / Continue monitoring).
    app.add_handler(CallbackQueryHandler(on_pending_reminder_callback, pattern=r"^pending_reminder:(cancel|continue):\d+$"), group=1)

    # «محافظ القنوات» (policy PR slice C): entering one channel's portfolio from the /channelportfolios list.
    app.add_handler(CallbackQueryHandler(on_channel_portfolio_callback, pattern=r"^chpf:\d+$"), group=1)

    # Weekly tracked-items awareness notice (owner 86489571): answers for WATCH / personal pending rows.
    app.add_handler(CallbackQueryHandler(on_tracked_reminder_callback, pattern=r"^tracked_reminder:(cancel|continue):\d+$"), group=1)

    # Standard Protected Handlers
    app.add_handler(CallbackQueryHandler(on_callback, pattern=rf"^(?:{CallbackNamespace.MGMT.value}|{CallbackNamespace.RECOMMENDATION.value}|{CallbackNamespace.POSITION.value}|{CallbackNamespace.EXIT_STRATEGY.value}|{CallbackNamespace.PUBLICATION.value}):"), group=1)
    
    # Wizard steps of the creation conversation (method/asset/side/market/type): answered here only when no live conversation owns them.
    app.add_handler(CallbackQueryHandler(on_orphan_wizard_callback, pattern=r"^(?:method_|asset_|side_|market_|type_)"), group=1)

    # ✅ SECURITY FIX: Only listen to text in PRIVATE chats.
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, on_text_input), group=2)

# --- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE ---
