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
import secrets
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
from capitalguard.interfaces.telegram.schemas import TypedCallback, ManagementAction
from capitalguard.interfaces.telegram.session import SessionContext
from capitalguard.interfaces.telegram.helpers import get_service
from capitalguard.interfaces.telegram.keyboards import (
    CallbackNamespace, CallbackAction, CallbackBuilder,
    analyst_control_panel_keyboard, refresh_only_keyboard, build_open_recs_keyboard,
    build_user_trade_control_keyboard, build_channels_list_keyboard,
    build_trade_data_edit_keyboard, build_close_options_keyboard,
    build_partial_close_keyboard, build_exit_management_keyboard,
    public_channel_keyboard
)
from capitalguard.interfaces.telegram.ui_texts import build_trade_card_text, PortfolioViews, closed_price_basis_lines
from capitalguard.interfaces.telegram.keyboards import has_channel_analysis
from capitalguard.infrastructure.notify.telegram import TelegramNotifier
from capitalguard.interfaces.telegram.auth import require_active_user, get_db_user
from capitalguard.infrastructure.db.models import User, UserTradeStatusEnum
from capitalguard.domain.protection_policy import ProtectionPolicyError
from capitalguard.domain.value_objects import SHARE_PRECISION_REFUSAL_AR
from capitalguard.domain.entities import UserType as UserTypeEntity
from capitalguard.application.display_presentation import display_ref_or_unavailable, status_label_ar
from capitalguard.application.services.scalar_source_access import resolve_scalar_source
from capitalguard.application.services.trade_service import TradeService
from capitalguard.application.services.plan_source_access import authorize_plan_source, carries_plan
from capitalguard.application.services.price_service import PriceService
from capitalguard.application.services.performance_service import PerformanceService
from capitalguard.application.services.lifecycle_service import LifecycleService, CARD_UPDATE_FAILED_KEY
from capitalguard.application.services.scalar_target_terms import HIT_TARGET_CHANGED, HIT_TARGET_UNPROVEN
# ✅ CENTRAL PARSERS INTEGRATION
from capitalguard.interfaces.telegram.parsers import parse_number, parse_targets_list, normalize_edit_targets_text, parse_trailing_distance
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed
from capitalguard.interfaces.telegram.handler_flow import end_dialogues_for_inline_nav

log = logging.getLogger(__name__)


def _stage_pending_targets(targets):
    """Staged edit targets: an unstated share stays None, never written 0."""
    return [{"price": str(t["price"]),
             "close_percent": (None if t.get("close_percent") is None else str(t["close_percent"]))}
            for t in targets]


def _confirm_pending_targets(pending_targets):
    """Confirm-side rebuild: None survives to the writer (Decimal(None)
    must never be attempted on an unstated share)."""
    return [{"price": Decimal(t["price"]),
             "close_percent": (None if t["close_percent"] is None else Decimal(t["close_percent"]))}
            for t in pending_targets]

async def _render_observed_card(context, rec, *, channel_refresh=False, channel_decision=False,
                                include_recorded_close=False, display_number=None,
                                channel_name=None, channel_url=None, refresh_price=False):
    notifier = getattr(context, 'bot_data', {}).get('services', {}).get('notifier')
    if refresh_price and not channel_decision:
        # Item 16: «تحديث السعر» only re-rendered the card, so during a
        # degraded feed (stream quote cleared / older than 10s) it could
        # never fill the observed-price field. On this explicit press,
        # fall back to the existing timed venue quote (source + venue
        # timestamp, Binance REST, 10s cache); the card builder still
        # rejects any quote that is stale, wrong-market or unproven.
        status = getattr(getattr(rec, 'status', None), 'value', getattr(rec, 'status', None))
        if str(status or '').upper() != 'CLOSED':
            quote = None
            if isinstance(notifier, TelegramNotifier):
                quote = notifier.observed_trade_card_quote(rec)
            if quote is None:
                try:
                    price_svc = get_service(context, "price_service", PriceService)
                    symbol = str(getattr(getattr(rec, 'asset', None), 'value',
                                         getattr(rec, 'asset', '') or ''))
                    market = str(getattr(rec, 'market', '') or '').lower()
                    quote = await (price_svc.get_timed_spot_quote(symbol) if 'spot' in market
                                   else price_svc.get_timed_futures_quote(symbol))
                except Exception as _exc:
                    _log_swallowed(log, "management_handlers:refresh_price", _exc,
                                   level=logging.WARNING)
                    quote = None
            return await build_trade_card_text(
                rec, context.bot.username, raise_on_error=channel_decision,
                channel_decision=channel_decision, observed_quote=quote,
                include_recorded_close=include_recorded_close,
                display_number=display_number, channel_name=channel_name,
                channel_url=channel_url)
    if isinstance(notifier, TelegramNotifier):
        return await notifier.render_trade_card(
            rec, context.bot.username, channel_refresh=channel_refresh,
            channel_decision=channel_decision, raise_on_error=channel_decision,
            include_recorded_close=include_recorded_close, display_number=display_number,
            channel_name=channel_name, channel_url=channel_url)
    return await build_trade_card_text(
        rec, context.bot.username, raise_on_error=channel_decision, channel_decision=channel_decision,
        include_recorded_close=include_recorded_close, display_number=display_number,
        channel_name=channel_name, channel_url=channel_url)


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
    "activated": "🚀 كل العناصر المفعّلة",
    "watchlist": "👁️ كل عناصر المتابعة",
    "history": "📜 السجل المغلق",
    "direct": "📝 سجل صفقاتي",
    "tracked": "📡 التوصيات المتابَعة",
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
    SHARE_PRECISION_REFUSAL_AR,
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
    ("Invalid SL:", "❌ وقف الخسارة غير صالح؛ لم يتغيّر شيء."),
    ("Invalid Targets:", "❌ الأهداف غير صالحة؛ لم يتغيّر شيء."),
    ("Cannot move to BE:", "❌ تعذّر نقل الوقف إلى التعادل؛ لم يتغيّر شيء."),
)
_GENERIC_ERROR_TEXT = "❌ حدث خطأ غير متوقع؛ لم يُجزم بتطبيق التغيير. راجع القيمة الحالية قبل التكرار."
_VALIDATION_AR = {
    'Cannot move to BE: live price unavailable, try again.': 'السعر الحي غير متاح الآن؛ أعد المحاولة بعد قليل.',
    'Cannot move to BE: price is already beyond the breakeven level.': 'السعر تجاوز مستوى التعادل بالفعل؛ لا يُنقل الوقف إليه.',
    'Cannot move to BE: this entry cannot be matched at the supported price precision. No change was made.': 'سعر الدخول لا يُطابَق بدقة الأسعار المدعومة.',
    'Access Denied': 'هذا الإجراء لصاحب التوصية وحده؛ لم يتغيّر شيء.',
    'LONG stop_loss must be below entry': 'وقف LONG يجب أن يكون تحت سعر الدخول.',
    'SHORT stop_loss must be above entry': 'وقف SHORT يجب أن يكون فوق سعر الدخول.',
    'LONG SL must be < Entry.': 'وقف LONG يجب أن يكون تحت سعر الدخول.',
    'SHORT SL must be > Entry.': 'وقف SHORT يجب أن يكون فوق سعر الدخول.',
    'LONG targets must be > Entry.': 'كل أهداف LONG يجب أن تكون فوق سعر الدخول.',
    'SHORT targets must be < Entry.': 'كل أهداف SHORT يجب أن تكون تحت سعر الدخول.',
    'TRAILING requires a positive trailing value': 'مسافة الوقف المتحرك يجب أن تكون موجبة، واكتب وحدتها صراحة: نسبة مثل 0.5% أو مسافة سعر.',
    'Invalid targets': 'الأهداف غير صالحة؛ اكتب كل هدف بسعره وحصته مثل 99000@50.',
    'Targets must be a non-empty list.': 'أضف هدفاً واحداً على الأقل.',
    'Targets close percentages must total at most 100.': 'حصص الأهداف لا تتجاوز 100% في مجموعها.',
    SHARE_PRECISION_REFUSAL_AR: SHARE_PRECISION_REFUSAL_AR,
    'Trusted market price is unavailable': 'السعر الحي الموثّق غير متاح الآن؛ لم يُنفَّذ الإجراء.',
    'Entry only editable PENDING.': 'سعر الدخول يُعدَّل قبل التفعيل فقط.',
    'Only ACTIVE trades.': 'هذا الإجراء للتوصيات المفعّلة فقط.',
}


INPUT_PROMPT_TTL_SECONDS = 1800  # same window as MANAGEMENT_TIMEOUT; a pending edit prompt older than this is not applied


def _prompt_is_fresh(ts, now: float) -> bool:
    """A prompt stamp is valid only if it is a real finite number (bool excluded), not in the future, and at most
    INPUT_PROMPT_TTL_SECONDS old (the boundary itself is still valid). Anything else fails closed."""
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
        return False
    return 0 <= now - ts <= INPUT_PROMPT_TTL_SECONDS


_INPUT_EXPIRED_TEXT = "⏰ انتهت مهلة هذا التعديل. افتح لوحة التوصية واضغط الزر من جديد."
_CARD_FAILED_SAVED = "✅ حُفظ التغيير. ⚠️ تعذّر تحديث بطاقة القناة الآن؛ ستُحدَّث تلقائياً عند عودة التسليم."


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
    if msg in ("Not found", "Rec not found", "User not found.") or re.fullmatch(r"Trade #\d{1,18} not found", msg):
        return "❌ العنصر غير موجود أو لم يعد متاحاً لحسابك."
    if msg == "Closed":
        return "❌ العنصر مغلق؛ لم يُغيَّر شيء."
    _cannot_close = re.fullmatch(r"Cannot close\. Status is ([A-Z_]{1,20})", msg)
    if _cannot_close:
        return f"❌ لا يمكن الإغلاق الآن؛ الحالة: {status_label_ar(_cannot_close[1])}."
    if msg in (HIT_TARGET_CHANGED, HIT_TARGET_UNPROVEN):
        return f"❌ {msg}"
    if msg in _VALIDATION_AR:
        return f"❌ {_VALIDATION_AR[msg]} لم يتغيّر شيء."
    if msg in _SAFE_VALIDATION_MESSAGES or any(p.fullmatch(msg) for p in _SAFE_VALIDATION_PATTERNS):
        return "❌ القيمة غير صالحة لهذا الحقل؛ راجع القيمة الحالية والمثال ثم أعد المحاولة. لم يتغيّر شيء."
    for prefix, fixed in _WRAPPED_VALIDATION_PREFIXES:
        if msg.startswith(prefix):
            return fixed
    return _GENERIC_ERROR_TEXT


def _list_header(list_type: str) -> str:
    """Arabic HTML header for a list view; an unknown list_type is never echoed raw."""
    # An unknown list type is callback data, not display text: name it
    # generically in Arabic instead of echoing the raw value.
    title = _LIST_HEADER_TITLES.get(list_type) or "القائمة"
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
            await update.effective_message.reply_text("⚠️ استخدم /open في محادثة خاصة.", quote=True)
            return
            
        tg_id = str(db_user.telegram_user_id)
        perf = get_service(context, "performance_service", PerformanceService)
        trade = get_service(context, "trade_service", TradeService)
        try:
            report = perf.get_trader_performance_report(db_session, db_user.id)
            # ONE item list, identical to the private lists (plan-monitor
            # links included), and ONE partition of it for every counter:
            # text, buttons and list lengths agree by construction.  No
            # 30s hub cache: a cached hub beside fresh lists was itself a
            # counter conflict after any activation/close.
            items = trade.get_open_positions_for_user(
                db_session, tg_id, plan_monitor_links=True) or []
            counts = TradeService.count_open_positions(items)
            # Personal plan rows are excluded from these lists by design
            # (scalar lists cannot render them); declare their count
            # instead of silently inflating «صفقات شخصية» with rows no
            # button can open.
            plan_personal_count = sum(
                1 for t in trade.repo.get_open_trades_for_trader(db_session, db_user.id)
                if carries_plan(t))
            data = {
                "user_name": db_user.first_name or db_user.username,
                "report": report,
                "active_count": counts["active"],
                "watchlist_count": counts["watchlist"],
                "direct_active_count": counts["direct_active"],
                "direct_watchlist_count": counts["direct_watchlist"],
                "tracked_active_count": counts["tracked_active"],
                "tracked_watchlist_count": counts["tracked_watchlist"],
                "analyst_active_count": counts["analyst_active"],
                "analyst_watchlist_count": counts["analyst_watchlist"],
                "plan_personal_count": plan_personal_count,
            }
            data['is_analyst'] = db_user.user_type == UserTypeEntity.ANALYST
            await PortfolioViews.render_hub(update, **data)
        except Exception as e:
            _log_swallowed(log, "management_handlers:hub", e, level=logging.ERROR)
            await update.effective_message.reply_text("⚠️ تعذّر تحميل المحفظة.")

    @staticmethod
    async def handle_list_navigation(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, callback: TypedCallback):
        list_type = callback.get_str(0) or "activated"
        page = callback.get_int(1) or 1
        if list_type == "channels":
            trade = get_service(context, "trade_service", TradeService)
            summary = trade.get_watched_channels_summary(db_session, db_user.id)
            kb = build_channels_list_keyboard(summary, page, "channels")
            await safe_edit_message(context.bot, update.callback_query.message.chat_id, update.callback_query.message.message_id, "📡 <b>القنوات</b>", kb)
            return
        if list_type == "analyst":
            trade = get_service(context, "trade_service", TradeService)
            uid = str(db_user.telegram_user_id)
            private = getattr(getattr(update, 'effective_chat', None), 'type', None) == 'private'
            active = trade.get_open_positions_for_user(db_session, uid, plan_monitor_links=private)
            hist = trade.get_analyst_history_for_user(db_session, uid)
            counts = TradeService.count_open_positions(active)
            ac, pc = counts["active"], counts["watchlist"]
            txt = (f"📈 <b>لوحة المحلل</b>\nكل العناصر المفعّلة: {ac} | كل عناصر المتابعة: {pc} | "
                   f"توصياتك كمحلل: {counts['analyst_active']} مفعّلة، {counts['analyst_watchlist']} بانتظار التفعيل | السجل: {len(hist)}")
            ns = CallbackNamespace.MGMT
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"🚀 كل العناصر المفعّلة ({ac})", callback_data=CallbackBuilder.create(ns, "show_list", "activated", 1))],[InlineKeyboardButton(f"👁️ كل عناصر المتابعة ({pc})", callback_data=CallbackBuilder.create(ns, "show_list", "watchlist", 1))],[InlineKeyboardButton(f"📜 السجل ({len(hist)})", callback_data=CallbackBuilder.create(ns, "show_list", "history", 1))],[InlineKeyboardButton("🏠 الرئيسية", callback_data=CallbackBuilder.create(ns, "hub"))]])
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
            await update.callback_query.answer(_CONFIRM_MARKET_REFUSALS.get(res.get("reason"), "⚠️ العنصر غير موجود أو أُغلق."), show_alert=bool(res.get("watch")))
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
            await update.callback_query.answer("⚠️ لم يتم العثور على العنصر.")
            return
        text = await _render_observed_card(context, pos, refresh_price=True)
        status = getattr(pos, "unified_status", "CLOSED")
        is_trade = getattr(pos, "is_user_trade", False)
        kb = None
        if status in ["ACTIVE", "WATCHLIST"]:
            if getattr(pos, 'native_order_kind', None) == 'PLAN':
                # Item 16: a structured plan's state-changing panel stays
                # hidden (its lifecycle is the ordered plan engine's and
                # manual actions are refused without an ordered exit
                # proof), but refreshing the observed price changes no
                # state, so the refresh button alone is offered instead
                # of leaving the card with no way to update its price.
                if not is_trade:
                    kb = refresh_only_keyboard(pos)
            else:
                kb = build_user_trade_control_keyboard(p_id, getattr(pos, "orm_status_value", None), getattr(pos, "market_assumed", None) is True) if is_trade else analyst_control_panel_keyboard(pos)
        back = [InlineKeyboardButton("⬅️ رجوع", callback_data=CallbackBuilder.create(CallbackNamespace.MGMT, "show_list", source, page))]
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
            await update.callback_query.answer("⚠️ لم يتم العثور على العنصر.")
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
        
        back = [InlineKeyboardButton("⬅️ رجوع", callback_data=CallbackBuilder.create(CallbackNamespace.POSITION, CallbackAction.SHOW, 'rec', rec_id))]
        kb_rows.append(back)
        await safe_edit_message(context.bot, update.callback_query.message.chat_id, update.callback_query.message.message_id, text, InlineKeyboardMarkup(kb_rows))

    @staticmethod
    async def handle_edit_selection(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, callback: TypedCallback):
        query = update.callback_query
        
        # ✅ FIX: Check for private chat only (from v200)
        if query.message.chat.type != "private":
            await query.answer("التعديل في محادثتك الخاصة مع البوت فقط.", show_alert=True)
            return
            
        await query.answer()
        rec_id, action = callback.get_int(0), callback.action
        session = SessionContext(context)
        try:
            lifecycle = get_service(context, "lifecycle_service", LifecycleService)
            rec = lifecycle.repo.get(db_session, rec_id)
        except Exception:
            rec = None
        current = {
            ManagementAction.EDIT_SL.value: getattr(rec, "stop_loss", None),
            ManagementAction.EDIT_ENTRY.value: getattr(rec, "entry", None),
            ManagementAction.EDIT_TP.value: getattr(rec, "targets", None),
            ManagementAction.EDIT_NOTES.value: getattr(rec, "notes", None),
            "add_notes": getattr(rec, "notes", None),
        }.get(action)
        state = {"action": action, "rec_id": rec_id, "chat_id": query.message.chat_id,
                 "message_id": query.message.message_id, "ts": time.time(),
                 "current": str(current) if current is not None else None,
                 "asset": getattr(rec, "asset", None), "side": getattr(getattr(rec, "side", None), "value", getattr(rec, "side", None)),
                 "entry": str(rec.entry) if rec is not None and getattr(rec, "entry", None) is not None else None}
        session.set_input_state(state)
        context.user_data["last_input_state"] = state
        cur = f"\nالقيمة الحالية: <code>{state['current']}</code>" if state["current"] else ""
        prompt = {
            ManagementAction.EDIT_SL.value: "🛑 اكتب <b>وقف الخسارة</b> الجديد. أثره: تتغيّر مسافة المخاطرة وتُحدَّث بطاقة القناة بعد تأكيدك.",
            ManagementAction.SET_FIXED.value: "🎯 اكتب سعر <b>وقف الربح الثابت</b>. أثره: يُغلق المتبقي عند بلوغه بعد تأكيدك.",
            ManagementAction.SET_TRAILING.value: "📉 اكتب <b>مسافة الوقف المتحرك بوحدتها صراحة</b>: نسبة مثل <code>0.5%</code> من أفضل سعر، أو مسافة سعر مثل <code>1500</code>. الرقم المجرد دون % مسافة سعر، لا نسبة.",
            ManagementAction.EDIT_TP.value: "🎯 اكتب الأهداف بسعر كل هدف وحصة إغلاقه، مثال <code>99000@50 101000@50</code> (50 تعني إغلاق 50%). مجموع الحصص لا يتجاوز 100%.",
            ManagementAction.EDIT_NOTES.value: "📝 اكتب <b>الملاحظات</b> الجديدة.",
            ManagementAction.CLOSE_MANUAL.value: "💸 اكتب <b>سعر الخروج</b> للإغلاق اليدوي. أثره: تُغلق التوصية وتُحسب نتيجتها بعد تأكيدك.",
            ManagementAction.EDIT_ENTRY.value: "🚪 اكتب <b>سعر الدخول</b> الجديد (قبل التفعيل فقط).",
            "add_notes": "📝 اكتب <b>الملاحظات</b>."
        }.get(action, "اكتب القيمة الجديدة.")
        await safe_edit_message(context.bot, query.message.chat_id, query.message.message_id,
                                f"{prompt}{cur}\n\n<i>أرسل القيمة هنا، وسيظهر لك القديم ← الجديد للتأكيد قبل أي تغيير.</i>", None)

    @staticmethod
    async def handle_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user):
        """Stage the value and show old -> new for confirmation. Nothing is
        written until the analyst confirms; cancelling changes nothing."""
        session = SessionContext(context)
        state = session.get_input_state() or context.user_data.get("last_input_state")
        if not state: return
        if not _prompt_is_fresh(state.get("ts"), time.time()):
            session.clear_input_state()
            context.user_data.pop("last_input_state", None)
            await update.message.reply_text(_INPUT_EXPIRED_TEXT)
            return
        text_val = update.message.text.strip()
        action, rec_id = state.get("action"), state.get("rec_id")
        if action == "add_notes": action = ManagementAction.EDIT_NOTES.value
        try:
            if action in [ManagementAction.EDIT_SL.value, ManagementAction.SET_FIXED.value,
                          ManagementAction.SET_TRAILING.value, ManagementAction.CLOSE_MANUAL.value,
                          ManagementAction.EDIT_ENTRY.value]:
                trailing_unit = None
                if action == ManagementAction.SET_TRAILING.value and text_val.endswith("%"):
                    parsed_trailing = parse_trailing_distance(text_val)
                    val = parsed_trailing["value"] if parsed_trailing else None
                    trailing_unit = "percentage"
                else:
                    val = parse_number(text_val)
                if not val or val <= 0:
                    await update.message.reply_text(
                        "❌ رقم غير صالح؛ لم يتغيّر شيء. "
                        f"القيمة الحالية: {state.get('current') or 'غير مذكورة'}. مثال صحيح: 95500")
                    return
                pending = {"kind": "value", "value": str(val), "trailing_unit": trailing_unit}
                new_label = f"{val}%" if trailing_unit == "percentage" else str(val)
            elif action == ManagementAction.EDIT_TP.value:
                tokens = normalize_edit_targets_text(text_val)
                targets = parse_targets_list(tokens)
                if not targets: raise ValueError("Invalid targets")
                pending = {"kind": "targets", "targets": _stage_pending_targets(targets)}
                new_label = "، ".join(f"{t['price']}@" + ("-" if t["close_percent"] is None else f"{t['close_percent']}%") for t in pending["targets"])
            elif action == ManagementAction.EDIT_NOTES.value:
                pending = {"kind": "notes", "value": text_val}
                new_label = text_val[:200]
            else:
                return
        except Exception as e:
            _log_swallowed(log, "management_handlers:text_input_stage", e, level=logging.WARNING)
            await update.message.reply_text(_user_error_text(e))
            return
        # Every staged value gets its own version token; the confirm/cancel
        # buttons carry it, so an older button can never confirm or cancel
        # a newer staged edit.
        edit_token = secrets.token_hex(8)
        state = {**state, "action": action, "pending": pending, "ts": time.time(),
                 "edit_token": edit_token}
        session.set_input_state(state)
        context.user_data["last_input_state"] = state
        field_ar = {
            ManagementAction.EDIT_SL.value: "وقف الخسارة",
            ManagementAction.SET_FIXED.value: "وقف الربح الثابت",
            ManagementAction.SET_TRAILING.value: "مسافة الوقف المتحرك",
            ManagementAction.EDIT_TP.value: "الأهداف",
            ManagementAction.EDIT_NOTES.value: "الملاحظات",
            ManagementAction.CLOSE_MANUAL.value: "سعر الخروج اليدوي",
            ManagementAction.EDIT_ENTRY.value: "سعر الدخول",
        }.get(action, "القيمة")
        effect = ""
        entry_raw, current_raw = state.get("entry"), state.get("current")
        if action == ManagementAction.EDIT_SL.value and entry_raw:
            try:
                entry_d, new_d = Decimal(str(entry_raw)), Decimal(str(pending["value"]))
                dist = abs(new_d - entry_d) / entry_d * 100
                effect = f"\nأثر المخاطرة: مسافة الوقف الجديدة {dist:.2f}% من سعر الدخول."
                if current_raw:
                    old_dist = abs(Decimal(str(current_raw)) - entry_d) / entry_d * 100
                    effect += f" (الحالية {old_dist:.2f}%.)"
            except Exception:
                effect = ""
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ تأكيد التغيير", callback_data=f"mgmt:confirm_edit:{rec_id}:{edit_token}"),
            InlineKeyboardButton("❌ إلغاء بلا تغيير", callback_data=f"mgmt:cancel_edit:{rec_id}:{edit_token}"),
        ]])
        await update.message.reply_text(
            f"تأكيد تعديل {field_ar} لتوصية {state.get('asset') or ''} {state.get('side') or ''}:\n"
            f"القديم: {state.get('current') or 'غير مذكور'} ← الجديد: {new_label}{effect}\n"
            "عند التأكيد تُحدَّث بطاقة القناة تلقائياً؛ وإن تعذّر تحديثها لحظياً حُفظ التغيير "
            "وستُحدَّث البطاقة عند عودة التسليم. الإلغاء لا يغيّر شيئاً.",
            reply_markup=kb)

    @staticmethod
    async def handle_edit_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, callback: TypedCallback):
        query = update.callback_query
        session = SessionContext(context)
        state = session.get_input_state() or context.user_data.get("last_input_state")
        # Version-bound: only the exact staged edit this button was issued
        # for may be confirmed/cancelled. Old buttons (no token, or a token
        # from a superseded staging) are refused and change nothing, and a
        # staging past its prompt window is never applied.
        if (not state or not state.get("pending") or state.get("rec_id") != callback.get_int(0)
                or not state.get("edit_token")
                or callback.get_str(1) != state.get("edit_token")):
            await query.answer("هذا زر تعديل قديم أو لجلسة منتهية؛ لم يتغيّر شيء. "
                               "افتح اللوحة واضغط الزر من جديد.", show_alert=True)
            return
        if not _prompt_is_fresh(state.get("ts"), time.time()):
            session.clear_input_state()
            context.user_data.pop("last_input_state", None)
            await query.answer(_INPUT_EXPIRED_TEXT, show_alert=True)
            return
        if callback.action == "cancel_edit":
            session.clear_input_state()
            context.user_data.pop("last_input_state", None)
            await query.answer()
            await query.edit_message_text("❌ أُلغي التعديل؛ لم يتغيّر شيء.")
            return
        await query.answer("جارٍ تطبيق التغيير…")
        action, rec_id, pending = state["action"], state["rec_id"], state["pending"]
        lifecycle = get_service(context, "lifecycle_service", LifecycleService)
        uid = str(db_user.telegram_user_id)
        try:
            if pending["kind"] == "value":
                val = Decimal(str(pending["value"]))
                if action == ManagementAction.EDIT_SL.value:
                    await lifecycle.update_sl_for_user_async(rec_id, uid, val, db_session)
                elif action == ManagementAction.SET_FIXED.value:
                    await lifecycle.set_exit_strategy_async(rec_id, uid, "FIXED", price=val, active=True, session=db_session)
                elif action == ManagementAction.SET_TRAILING.value:
                    await lifecycle.set_exit_strategy_async(
                        rec_id, uid, "TRAILING", trailing_value=val,
                        trailing_unit=pending.get("trailing_unit"), active=True, session=db_session)
                elif action == ManagementAction.CLOSE_MANUAL.value:
                    await lifecycle.close_recommendation_async(rec_id, uid, exit_price=val, db_session=db_session, reason="MANUAL_PRICE")
                elif action == ManagementAction.EDIT_ENTRY.value:
                    await lifecycle.update_entry_and_notes_async(rec_id, uid, new_entry=val, new_notes=None, db_session=db_session)
            elif pending["kind"] == "targets":
                targets = _confirm_pending_targets(pending["targets"])
                await lifecycle.update_targets_for_user_async(rec_id, uid, targets, db_session)
            elif pending["kind"] == "notes":
                await lifecycle.update_entry_and_notes_async(
                    rec_id, uid, new_entry=None, new_notes=pending["value"], db_session=db_session)
        except Exception as e:
            _log_swallowed(log, "management_handlers:edit_confirm", e, level=logging.WARNING)
            await query.edit_message_text(_user_error_text(e))
            return
        reply = "✅ طُبّق التغيير وحُفظ، وبطاقة القناة تُحدَّث تلقائياً."
        if action == ManagementAction.EDIT_SL.value and _take_card_update_failed(db_session):
            reply = _CARD_FAILED_SAVED
        session.clear_input_state()
        context.user_data.pop("last_input_state", None)
        await query.edit_message_text(reply)
        try:
            rec = lifecycle.repo.get(db_session, rec_id)
            ent = lifecycle.repo._to_entity(rec)
            txt = await _render_observed_card(context, ent)
            kb = analyst_control_panel_keyboard(ent)
            await context.bot.edit_message_text(
                chat_id=state['chat_id'], message_id=state['message_id'],
                text=txt, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception as _exc:
            _log_swallowed(log, "management_handlers:edit_panel_refresh", _exc, level=logging.WARNING)

    @staticmethod
    async def _deliver_outcome(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, parse_mode=None) -> bool:
        """Send the action outcome ONCE as a normal bot message.

        Plain text by default (no parse mode); a caller passing the private
        face's HTML refusal template must say parse_mode="HTML" explicitly,
        or the user sees the literal <b> tags.

        The immediate "Processing..." callback answer stays as the acknowledgement. The outcome does NOT depend on a
        second answer of the same callback query (whether Telegram honours one is not established). A failed send is logged
        by exception type only and never turns a committed action into a reported failure."""
        try:
            kwargs = {"parse_mode": parse_mode} if parse_mode else {}
            await context.bot.send_message(chat_id=update.callback_query.message.chat_id, text=text, **kwargs)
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
        await query.answer("جارٍ التنفيذ…")
        rec_id = callback.get_int(0)
        lifecycle = get_service(context, "lifecycle_service", LifecycleService)
        price_svc = get_service(context, "price_service", PriceService)
        try:
            msg = None
            if callback.action == ManagementAction.MOVE_TO_BE.value:
                await lifecycle.move_sl_to_breakeven_async(rec_id, db_session, user_id=str(db_user.telegram_user_id))
                msg = "🛡️ نُقل الوقف إلى نقطة التعادل."
                if _take_card_update_failed(db_session):
                    msg = "🛡️ نُقل الوقف إلى التعادل وحُفظ. ⚠️ تعذّر تحديث بطاقة القناة الآن؛ ستُحدَّث تلقائياً."
            elif callback.action == ManagementAction.CANCEL_STRATEGY.value:
                await lifecycle.set_exit_strategy_async(rec_id, str(db_user.telegram_user_id), "NONE", active=False, session=db_session)
                msg = "✅ أُلغيت استراتيجية الخروج الحالية."
            elif callback.action == ManagementAction.CLOSE_MARKET.value:
                rec = lifecycle.repo.get(db_session, rec_id)
                lp = await price_svc.get_cached_price(rec.asset, rec.market, True, allow_coingecko=False)
                if not lp or Decimal(str(lp)) <= 0:
                    raise ValueError("Trusted market price is unavailable")
                await lifecycle.close_recommendation_async(rec_id, str(db_user.telegram_user_id), Decimal(str(lp)), db_session, "MANUAL")
                msg = "✅ أُغلقت التوصية بسعر السوق."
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
        await query.answer("جارٍ التنفيذ…")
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
        await PortfolioController._deliver_outcome(update, context, f"✅ أُغلق {format(Decimal(pct).normalize(), 'f')}% من المركز بسعر السوق.")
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
                await query.answer("🚫 لا يمكن الوصول: الحساب غير مفعّل.", show_alert=True)
                return
                
            await PortfolioController.show_position(
                update, context, db_session, db_user, 
                TypedCallback("pos", "sh", ["rec", str(rec_id)])
            )
            await query.answer("تم تحديث العرض")
            return

        # 2. Public Channel (View-Only Refresh)
        #    Does NOT check for user authentication.
        try:
            lifecycle = get_service(context, "lifecycle_service", LifecycleService)
            # Get Recommendation (Read-Only)
            rec_orm = lifecycle.repo.get(db_session, rec_id)
            if not rec_orm:
                await query.answer("⚠️ لم يتم العثور على التوصية")
                return
            
            grant = None
            if carries_plan(rec_orm):
                chat = update.effective_chat
                message = getattr(query, 'message', None)
                actor_id = getattr(getattr(update, 'effective_user', None), 'id', None)
                if (getattr(chat, 'type', None) != 'channel' or not db_user or not db_user.is_active
                        or type(actor_id) is not int or actor_id != db_user.telegram_user_id
                        or getattr(message, 'chat_id', None) != chat.id):
                    await query.answer("⚠️ لم يتم العثور على التوصية")
                    return
                grant = await authorize_plan_source(db_session, context.bot, actor_telegram_id=actor_id,
                                                    message_scope=(rec_id, chat.id, message.message_id))
                if grant is None:
                    await query.answer("⚠️ لم يتم العثور على التوصية")
                    return
            rec_entity = lifecycle.repo._to_entity(rec_orm)

            # Refresh uses only the existing, verified destination.
            if grant:
                kb = public_channel_keyboard(rec_id, context.bot.username, plan_delivery_id=grant.source.delivery_id, record_ref=getattr(rec_orm, 'public_ref', None),
                                             analysis_only=getattr(rec_entity, 'status', None) == 'CLOSED')
            else:
                source = resolve_scalar_source(db_session, rec_id=rec_id, channel_id=query.message.chat_id,
                                               message_id=query.message.message_id)
                delivery_id = source.delivery_id if source else None
                kb = public_channel_keyboard(rec_id, context.bot.username, scalar_delivery_id=delivery_id, record_ref=getattr(rec_orm, 'public_ref', None),
                                             analysis_only=bool(delivery_id) and getattr(rec_entity, 'status', None) == 'CLOSED',
                                             channel_id=query.message.chat_id,
                                             message_id=query.message.message_id)

            # Face 2k with this channel's number and channel link; the
            # recorded result/reason are on the face, linked or not.
            has_analysis = has_channel_analysis(kb)
            from capitalguard.application.services.identity_service import IdentityService
            try:
                identity = IdentityService.channel_face_identity(
                    db_session, rec_id, query.message.chat_id,
                    message_id=query.message.message_id, ensure=True)
                db_session.commit()
            except Exception as identity_exc:
                _log_swallowed(log, "management_handlers:face_identity", identity_exc,
                               level=logging.WARNING)
                identity = {}
            text = await _render_observed_card(context, rec_entity, channel_refresh=True, channel_decision=True,
                                               include_recorded_close=not has_analysis, **identity)
            outcome = await _edit_message_outcome(context.bot, query.message.chat_id, query.message.message_id, text, kb)
            if has_analysis:
                message = {
                    _MessageEditOutcome.EDITED: "تم تحديث بطاقة التوصية. افتح التحليل للاطّلاع على التفاصيل.",
                    _MessageEditOutcome.UNCHANGED: "البطاقة محدثة بالفعل. لم يطرأ تغيير.",
                }.get(outcome, "تعذّر تحديث بطاقة التوصية.")
                await query.answer(message)
                return
            if outcome in {_MessageEditOutcome.MISSING, _MessageEditOutcome.FAILED}:
                await query.answer("⚠️ تعذّر تحديث البطاقة")
            elif outcome is _MessageEditOutcome.UNCHANGED:
                await query.answer("البطاقة محدثة بالفعل. لم يطرأ تغيير.")
            else:
                await query.answer("✅ تم تحديث البطاقة")
            
        except Exception as e:
            _log_swallowed(log, "management_handlers:public_refresh", e, level=logging.ERROR)
            await query.answer("⚠️ تعذّر تحديث البطاقة")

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
                await query.answer("إدارة التوصيات للمحلل صاحبها؛ حسابك متداول. افتح محفظتك من /myportfolio.", show_alert=True)
                return

        # Channel-picker buttons belong to the creation conversation; the router has no branch for them.
        if data.namespace == CallbackNamespace.PUBLICATION.value:
            from capitalguard.interfaces.telegram.conversation_handlers import AWAITING_CHANNELS
            return await _answer_orphan_creation_callback(update, context, owner_state=AWAITING_CHANNELS)

        # Normal Private Chat Handling. Inline navigation/display presses
        # (hub, lists incl. «📜 السجل», back, position card, submenus)
        # end armed text-input dialogues first (creation draft spared:
        # see handler_flow.end_dialogues_for_inline_nav), like typed
        # main-menu navigation: no armed input survives behind the
        # screen the user moved to. Dialogue-owned buttons
        # (confirm/cancel edit, confirm market, review-card and
        # channel-picker buttons above, pos:cl:trade which opens the
        # user-trade close dialogue in group 0 of this same update)
        # and immediate-execution buttons below do not end anything.
        if data.namespace == CallbackNamespace.MGMT.value:
            if data.action == ManagementAction.HUB.value:
                end_dialogues_for_inline_nav(update, context)
                return await PortfolioController.show_hub(update, context, db_session, db_user)
            if data.action == ManagementAction.SHOW_LIST.value:
                end_dialogues_for_inline_nav(update, context)
                return await PortfolioController.handle_list_navigation(update, context, db_session, db_user, data)
            if data.action in ("confirm_edit", "cancel_edit"):
                return await PortfolioController.handle_edit_confirm(update, context, db_session, db_user, data)
        if data.namespace == CallbackNamespace.POSITION.value:
            if data.action == CallbackAction.CONFIRM_MARKET.value:
                return await PortfolioController.confirm_market(update, context, db_session, db_user, data)
            # Only the display action (pos:sh, the position card / back /
            # refresh) is navigation. pos:cl:trade opened the user-trade
            # close dialogue in group 0 of this same update — ending
            # dialogues here would kill the just-opened close-price
            # input (reviewer HOLD 2026-12-29 20:01 Aden); execution
            # actions (activate_trade) likewise end nothing.
            if data.action == CallbackAction.SHOW.value:
                end_dialogues_for_inline_nav(update, context)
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
                end_dialogues_for_inline_nav(update, context)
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

def _contract_summary_lines(report: dict) -> list:
    """Render A1 denominator, measured exclusions and price-return scope beside the per-basis view."""
    contract = report.get("result_contract") or {}
    lines = []
    denominator = contract.get("denominator")
    if isinstance(denominator, int):
        lines.append(f"🧮 المقام: {denominator} صفقة مفعلة مغلقة")
    excluded = contract.get("excluded") or {}
    excluded_total = sum(int(v) for v in excluded.values()) if excluded else 0
    if excluded_total:
        lines.append(f"⚪ مستبعدة بلا نتيجة مقاسة: {excluded_total} (لا تدخل المقام)")
    if contract.get("not_capital_return"):
        lines.append("ℹ️ مجموع نسب عائد سعري — ليس عائد رأس مال")
    _costs = contract.get("costs") or {}
    if _costs.get("label_ar"):
        lines.append(f"ℹ️ النتيجة {_costs['label_ar']}")
    return lines


_RETIRED_CHANNEL_PORTFOLIO = "أُوقفت شاشة محافظ القنوات القديمة. لصفقاتك الشخصية استخدم /mytrades."


async def on_channel_portfolio_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Old inline buttons receive a notice only. No account data is needed or disclosed."""
    await update.callback_query.answer(_RETIRED_CHANNEL_PORTFOLIO, show_alert=True)


@uow_transaction
@require_active_user
async def my_trades_command_entry(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    """«صفقاتي» (policy PR slice B, v4.1): the trader's OWN trades as a STANDALONE view - not inside a card's text and
    not beside a channel name. Reads only: open personal trades (WATCH items are excluded
    by UserTrade.is_personal) and the closed-activated performance summary. Nothing is written."""
    all_open = RecommendationRepository().get_open_trades_for_trader(db_session, db_user.id)
    # Same scope as /open lists: plan rows are not rendered there, so they
    # are declared separately below instead of inflating these counters.
    open_trades = [t for t in all_open if not carries_plan(t)]
    plan_personal_count = len(all_open) - len(open_trades)
    counts = TradeService.count_open_trades(open_trades)
    pending, active = counts["pending"], counts["active"]
    report = get_service(context, "performance_service", PerformanceService).get_trader_performance_report(db_session, db_user.id)
    closed = report.get("total_trades", 0)
    if not open_trades and not closed:
        # Personal zone plans are trades the user holds even though they
        # are declared outside this list: announce them by count instead
        # of denying any trades exist (reviewer HOLD 2026-12-29).
        lines = ["📊 صفقاتي"]
        if plan_personal_count:
            lines.append(f"🧭 خطط منطقة شخصية خارج هذه القائمة: {plan_personal_count}")
        if report.get("error"):
            lines.append("⚠️ قراءة الأداء غير متاحة الآن.")
        elif not plan_personal_count:
            lines.append("لا صفقات بعد.")
        await update.message.reply_text("\n".join(lines))
        return
    lines = ["📊 صفقاتي",
             f"🟡 بانتظار التفعيل: {pending}",
             f"🟢 مفعّلة: {active}"]
    if plan_personal_count:
        lines.append(f"🧭 خطط منطقة شخصية خارج هذه القائمة: {plan_personal_count}")
    if report.get("error"):
        lines.append("⚫ المغلقة: غير متاح الآن.")
    else:
        lines.append(f"⚫ مغلقة بعد التفعيل: {closed} — رابحة {report.get('winning_trades', 0)} / خاسرة {report.get('losing_trades', 0)} / تعادل {report.get('breakeven_trades', 0)}")
        lines.extend(closed_price_basis_lines(report))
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
        await update.message.reply_text("✅ لا توصيات بانتظار التفعيل لديك.")
    elif update.message and sent == 0:
        # Recs exist but every send failed (e.g. blocked chat): say so instead of staying silent.
        await update.message.reply_text("⚠️ تعذّر إيصال قائمة التوصيات المعلّقة الآن — حاول بعد قليل.")

async def resolve_pending_reminder_callback(
    action: str, rec_id: int, db_user, db_session, lifecycle: LifecycleService,
) -> str:
    """A6: answer a weekly PENDING awareness notice. Returns the outcome message.

    "cancel" uses the #490 cancellation semantics through close_recommendation_async — for a
    PENDING recommendation that never activated this records a cancellation, never a market
    result. "continue" changes nothing; the notice repeats next interval.
    """
    if action == "continue":
        return "👁 تستمر المراقبة. يتكرر التنبيه ما دامت التوصية بانتظار التفعيل."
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
    return "🚫 أُلغيت التوصية قبل التفعيل. لم يُسجَّل دخول ولا نتيجة."



def _reminder_remaining_ids(query, prefix: str, acted_id: int) -> list[int]:
    """Ids still actionable on a reminder notice, from callback data only.

    The previous message text and button labels are never re-saved: a notice
    sent before the Arabic presenter can carry a row number or a raw mode
    (``WATCH``), and re-editing it verbatim would keep that on screen.
    """
    ids: list[int] = []
    markup = getattr(query.message, "reply_markup", None)
    for row in (getattr(markup, "inline_keyboard", None) or []):
        for btn in row:
            parts = (getattr(btn, "callback_data", "") or "").split(":")
            if len(parts) == 3 and parts[0] == prefix and len(parts[2]) <= 20 and parts[2].isdecimal():
                item_id = int(parts[2])
                if item_id != acted_id and item_id not in ids:
                    ids.append(item_id)
    return ids


def _pending_reminder_refresh(db_session, db_user, query, acted_id: int, outcome: str):
    """Rebuilt (text, keyboard) for a pending notice after one action.

    Remaining rows are re-read under the analyst's own account and rendered
    by the same reminder text/keyboard builders as a fresh notice; rows no
    longer owned or pending drop out instead of keeping stale display text.
    """
    from capitalguard.application.services.pending_reminder_service import reminder_text
    from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum
    from capitalguard.interfaces.telegram.keyboards import pending_reminder_keyboard

    recs = []
    for rec_id in _reminder_remaining_ids(query, "pending_reminder", acted_id):
        rec = db_session.get(Recommendation, rec_id)
        if rec is not None and db_user is not None and rec.analyst_id == db_user.id \
                and rec.status == RecommendationStatusEnum.PENDING:
            recs.append(rec)
    if not recs:
        return outcome, None
    text = reminder_text(recs) + "\n" + outcome
    keyboard = pending_reminder_keyboard(
        [(rec.id, f"{rec.asset} · {display_ref_or_unavailable(getattr(rec, 'public_ref', None))}") for rec in recs]
    )
    return text, keyboard


def _tracked_reminder_refresh(db_session, db_user, query, acted_id: int, outcome: str):
    """Tracked-notice twin of ``_pending_reminder_refresh`` (owner-scoped)."""
    from capitalguard.application.services.pending_reminder_service import tracked_reminder_text
    from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum
    from capitalguard.interfaces.telegram.keyboards import tracked_reminder_keyboard

    trades = []
    for trade_id in _reminder_remaining_ids(query, "tracked_reminder", acted_id):
        trade = db_session.get(UserTrade, trade_id)
        if trade is not None and db_user is not None and trade.user_id == db_user.id \
                and trade.status in (UserTradeStatusEnum.WATCHLIST, UserTradeStatusEnum.PENDING_ACTIVATION):
            trades.append(trade)
    if not trades:
        return outcome, None
    text = tracked_reminder_text(trades) + "\n" + outcome
    keyboard = tracked_reminder_keyboard(
        [(t.id, f"{t.asset} · {display_ref_or_unavailable(getattr(t, 'public_ref', None))}") for t in trades]
    )
    return text, keyboard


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
    except PermissionError:
        await query.answer("لا يمكن إلغاء توصية ليست من توصياتك.", show_alert=True)
        return
    except ValueError:
        # e.g. the recommendation activated since the notice; cancelling needs a real exit price
        # and belongs in the control panel.
        await query.answer("تعذّر الإلغاء من هنا.", show_alert=True)
        return
    await query.answer(outcome)
    try:
        # Keep every other rec on the notice actionable, rebuilt from the
        # record (never the previous message text, which may predate the
        # Arabic presenter and carry a row number or raw mode).
        text, keyboard = _pending_reminder_refresh(db_session, db_user, query, rec_id, outcome)
        await query.edit_message_text(text, reply_markup=keyboard)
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
        return "👁 تستمر المراقبة. يتكرر التنبيه ما دام العنصر مفتوحاً."
    from capitalguard.infrastructure.db.models import UserTrade as _UT, UserTradeStatusEnum as _UTS
    row = db_session.get(_UT, trade_id)
    if row is None or row.user_id != db_user.id:
        raise PermissionError("This is not your tracked item.")
    if row.is_personal:
        if row.status not in (_UTS.WATCHLIST, _UTS.PENDING_ACTIVATION):
            raise ValueError("the item is no longer pending")
        await lifecycle.cancel_pending_user_trade_async(str(db_user.telegram_user_id), trade_id, db_session)
        return "🚫 أُلغي — بلا دخول وبلا نتيجة."
    if row.status != _UTS.WATCHLIST:
        raise ValueError("the item already ended")
    await lifecycle.process_watch_terminal_event(trade_id, "CANCELLED")
    return "🚫 انتهت المتابعة — بلا نتيجة سوق."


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
    except PermissionError:
        await query.answer("هذا العنصر ليس من عناصر حسابك.", show_alert=True)
        return
    except ValueError:
        await query.answer("تعذّر الإلغاء من هنا.", show_alert=True)
        return
    await query.answer(outcome)
    try:
        text, keyboard = _tracked_reminder_refresh(db_session, db_user, query, trade_id, outcome)
        await query.edit_message_text(text, reply_markup=keyboard)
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

    # Retired channel-portfolio keyboards still get a safe notice.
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
