# --- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/interfaces/telegram/commands.py ---
# File: src/capitalguard/interfaces/telegram/commands.py
# Version: v33.0.0-PRODUCTION-POLISHED
# ✅ FIXES APPLIED BASED ON AUDIT REPORT:
#    1. Fixed 'portfolio_webapp_handler' missing argument causing keyboard error.
#    2. Enhanced '_check_channel_membership' to handle private channels & caching (Rate Limit Protection).
#    3. Restored '/events' command for Analysts.
#    4. Implemented real CSV Export in 'export_cmd'.
#    5. Added friendly error messages for permission denial.

import logging
import asyncio
import html
import re
import time
from functools import wraps
from urllib.parse import urlparse

from telegram import ReplyParameters, Update, WebAppInfo, KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove, InlineKeyboardMarkup, InlineKeyboardButton, InputFile
from telegram.ext import Application, ContextTypes, CommandHandler, MessageHandler, filters, CallbackQueryHandler

from capitalguard.infrastructure.db.uow import independent_read_session, uow_transaction
from .helpers import get_service
from .handler_flow import EventsRouteStage, end_dialogues_for_inline_nav, set_events_route_stage
from .keyboards import VISUAL_CREATOR_ENTRY_TEXT
from .owner_web_app_menu import configured_web_app_origin
from .auth import require_active_user, require_analyst_user
from .privacy_notice import before_start_storage, privacy_cmd, send_privacy_notice
from . import private_face as pf
from . import role_menu
from capitalguard.application.services.trade_service import TradeService
from capitalguard.application.services.plan_source_access import authorize_plan_source, carries_plan
from capitalguard.domain.native_spot_paper import is_native_spot_paper_revision
from capitalguard.application.services.scalar_source_access import authorize_scalar_source
from capitalguard.application.display_presentation import (
    arabic_event_label, arabic_mode_label, arabic_status_label,
    display_ref_or_unavailable, qualified_display_ref, qualified_owner_code,
)
from capitalguard.application.services.audit_service import AuditService
from capitalguard.application.services.analyst_discovery_service import AnalystDiscoveryService
from capitalguard.application.services.analyst_profile_service import AnalystProfileService
from capitalguard.application.services.analyst_comparison_service import AnalystComparisonService
from capitalguard.infrastructure.db.repository import ChannelRepository, RecommendationRepository, UserRepository
from capitalguard.infrastructure.db.models import UserType
from capitalguard.config import settings
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

# ✅ IMPORT CLASSIC HANDLER
from .management_handlers import portfolio_command_entry, my_trades_command_entry

log = logging.getLogger(__name__)

# --- Keyboards Helper ---
def get_main_menu_keyboard(is_analyst: bool = False, is_admin: bool = False, *, test_layout: bool = False, private: bool = False) -> ReplyKeyboardMarkup:
    """Preserve the existing keyboard except in the explicitly opted-in display scope."""
    keyboard = [[KeyboardButton("/admin")]] if is_admin and test_layout else []
    if is_analyst:
        # A reply-keyboard WebApp launch does not provide the signed user identity.
        # Send the existing private bot entry text; /newrec's menu then offers the
        # existing signed inline Web App and all other methods.
        keyboard.append([KeyboardButton(VISUAL_CREATOR_ENTRY_TEXT)])
        keyboard.append([KeyboardButton("📂 محفظتي"), KeyboardButton("/channels")])
    else:
        keyboard.append([KeyboardButton("📂 محفظتي"), KeyboardButton("📱 محفظة الويب")])
        if test_layout:
            keyboard.append([KeyboardButton("/mytrades"), KeyboardButton("/log")])
        keyboard.append([KeyboardButton("🎓 طلب الترقية إلى محلل")])
    keyboard.append([KeyboardButton("📚 دليل الأوامر"), KeyboardButton("/help")])
    if is_admin and not test_layout:
        keyboard.append([KeyboardButton("🛠️ لوحة الإدارة")])
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)

def keyboard_for_menu(menu):
    if not menu.active or not (menu.analyst or menu.trader):
        return ReplyKeyboardRemove()
    return get_main_menu_keyboard(menu.analyst, menu.owner, test_layout=True, private=True)


async def _dispatch_menu(update, context, account, dispatch):
    user = role_menu.private_user(update)
    if user is None:
        await dispatch(role_menu.Menu(), None)
        return
    bot = getattr(context, 'bot', None)
    if bot is None:
        # No provider handle on this context: the reply itself must still
        # go out with the actor's own role keyboard (from the account the
        # caller already authenticated) instead of crashing on
        # context.bot and losing the message. Native-menu sync resumes
        # on the next dispatch that carries a bot.
        if account is None:
            await dispatch(role_menu.Menu(), None)
            return
        menu = role_menu.menu_for(update, account)
        await dispatch(menu, keyboard_for_menu(menu))
        return
    await role_menu.refresh_display(bot, user.id, language=getattr(user, 'language_code', None), dispatch=dispatch)


async def _reply_with_menu(update, context, text, *, account=None, baseline_markup=None):
    async def dispatch(menu, markup):
        await update.message.reply_html(text(menu) if callable(text) else text, reply_markup=markup if markup is not None else baseline_markup)
    await _dispatch_menu(update, context, account, dispatch)


def get_portfolio_inline_keyboard() -> InlineKeyboardMarkup | None:
    base_url = configured_web_app_origin(settings.TELEGRAM_WEB_APP_URL)
    if not settings.TELEGRAM_WEB_APP_URL:
        raw_url = settings.TELEGRAM_WEBHOOK_URL
        base_url = f"https://{urlparse(raw_url).netloc}" if raw_url else "https://127.0.0.1:8000"
    if base_url is None:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        "📱 فتح محفظة الويب", web_app=WebAppInfo(url=f"{base_url}/portfolio"),
    )]])

# --- Helper: Check Channel Membership (Enhanced) ---
async def _check_channel_membership(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int, channel_id: str) -> bool:
    """
    Verifies membership with Caching to prevent Rate Limits.
    Handles Private Channels correctly.
    """
    if not channel_id: return True 

    # 1. Check Cache (5 Minutes TTL)
    last_check = context.user_data.get("last_membership_check", 0)
    is_verified = context.user_data.get("is_verified_member", False)
    
    if is_verified and (time.time() - last_check < 300):
        return True

    try:
        member = await context.bot.get_chat_member(chat_id=channel_id, user_id=user_id)
        # ✅ Fix: Private channels often return 'restricted' for normal members without posting rights
        if member.status in ['creator', 'administrator', 'member', 'restricted']:
            context.user_data["is_verified_member"] = True
            context.user_data["last_membership_check"] = time.time()
            return True
        else:
            context.user_data["is_verified_member"] = False
            return False
    except Exception as e:
        log.warning("Membership check failed (User %s): error_type=%s", user_id, type(e).__name__)
        # If bot is not admin or channel is private/hidden, we might fail.
        # Fail safe: If verified once before, assume yes to avoid UX block, else block.
        return context.user_data.get("is_verified_member", False)

def _utf16_len(text: str) -> int:
    """Length in UTF-16 code units, the unit Telegram uses for message size."""
    return len(text.encode("utf-16-le")) // 2


_GENERIC_VALUE_ERROR = "تعذر تنفيذ الطلب. تحقق من المدخلات وحاول مرة أخرى."

# Exact message shapes the callee services raise on purpose (provenance: AnalystProfileService, AuditService, the local
# profile parser). Anything else, or a ValueError subclass, never reaches the user: int()/Decimal errors echo raw input.
_PROFILE_ERROR_PATTERNS = (
    re.compile(r"^(public_name|bio|specialty_market|strategy_style) exceeds the \d{1,4}-character limit$"),
    re.compile(r"^Only analysts can have an analyst profile$"),
    re.compile(r"^استخدم الحقول: name, bio, market, style, public$"),
    re.compile(r"^public يجب أن تكون yes أو no$"),
)
_EVENTS_ERROR_PATTERNS = (
    re.compile(r"^User not found\.$"),
    re.compile(r"^Recommendation #\d{1,18} not found\.$"),
    re.compile(r"^UserTrade #\d{1,18} not found\.$"),
    re.compile(r"^Access denied\. You do not own this recommendation\.$"),
)


def _safe_value_error_text(exc: BaseException, patterns) -> str:
    """Show a ValueError message only when it is an exact known service message; otherwise a fixed generic text."""
    if type(exc) is ValueError and exc.args and len(exc.args) == 1 and isinstance(exc.args[0], str):
        msg = exc.args[0]
        if any(p.fullmatch(msg) for p in patterns):
            return msg
    return _GENERIC_VALUE_ERROR


def _h(value) -> str:
    """HTML-escape any interpolated text (analyst/Telegram-controlled) for parse_mode=HTML replies."""
    return html.escape(str(value if value is not None else ""))


_BASIS_ACTIVATION_TEXT = {
    "NONE": "غير مخزن", "ZERO_OR_INVALID": "صفر أو غير صالح", "STORED": "مخزن",
    "WRITTEN_ENTRY": "أساسه سعر الدخول المكتوب (لا سعر عبور منفصل لهذا النوع)",
    "NOT_ACTIVATED": "لم تُفعَّل بعد",
    "STORED_EVENT": "محفوظ في سجل التفعيل بالسعر المكتوب",
}
_BASIS_PATH_TEXT = {
    "LEGACY": "قياسي",
    "NATIVE_WEIGHTED": "دليل عائد أصيل موزون صالح",
    "NATIVE_INCOMPLETE_ACCOUNTING": "دليل العائد الأصيل غير كافٍ",
}


_PAPER_HORIZON_TEXT = {
    'PROVED': 'مثبت',
    'NOT_PROVED': 'لم يثبت',
    'UNAVAILABLE': 'الدليل غير متاح',
}


def _basis_flags_line(flags: dict) -> str:
    """One line of non-sensitive basis flags (prospective diagnostic, not a PnL statement)."""
    activation = _BASIS_ACTIVATION_TEXT.get(flags.get("activation_price_flag"), "غير معروف")
    path = _BASIS_PATH_TEXT.get(flags.get("result_path"), "غير معروف")
    line = f"🧭 تشخيص أساس النتيجة: {path} · سعر التفعيل: {activation}"
    horizon = _PAPER_HORIZON_TEXT.get(flags.get("paper_horizon"))
    proof = flags.get('paper_proof')
    if proof and proof['stage'] != 'ACTIVATION_PROVED' and flags.get("paper_horizon") == 'PROVED':
        # The proof stage is the stronger same-revision structural check; the legacy horizon
        # heading must never claim proof beside its failure.
        horizon = None
    if horizon is not None:
        line += f"\nأفق قبول Spot الورقي: {horizon}"
    if proof:
        stage = proof['stage']
        labels = {
            'NO_FENCE': 'لا حد قبول محفوظ في هذا السجل',
            'FENCE_ONLY': 'حد قبول محفوظ؛ لم يُحفظ حد أول تسلسل مؤهل',
            'CUT_BOUND': 'حُفظ نطاق لاحق للحد؛ لا تفعيل مثبت ولا حكم على معالجة نقاط لاحقة',
            'ACTIVATION_PROVED': 'تفعيل أصيل محفوظ متسق مع حد القبول والنطاق المربوط لهذه المراجعة',
            'UNAVAILABLE': 'الدليل المحفوظ غير كافٍ أو غير متسق',
        }
        line += "\nدليل الحالة الورقية: " + labels.get(stage, labels['UNAVAILABLE'])
        if stage in ('FENCE_ONLY', 'CUT_BOUND', 'ACTIVATION_PROVED'):
            line += f"\nالحد المستبعد: {_h(proof['fence'])}"
        if stage in ('CUT_BOUND', 'ACTIVATION_PROVED'):
            line += f" · أول تسلسل مؤهل: {_h(proof['first'])} · نهاية النطاق المربوط: {_h(proof['bound'])}"
        if stage == 'ACTIVATION_PROVED':
            line += (f"\nالتفعيل: التسلسل {_h(proof['activation_sequence'])} · أفق التحقق {_h(proof['through'])}"
                     f" · وقت الوسيط UTC ms: {_h(proof['venue_ms'])}\n"
                     f"سعر الدخول المكتوب: {_h(proof['contract_price'])} · سعر الملاحظة: {_h(proof['observed_price'])}\n"
                     "نطاق الإثبات: تطابق الحقول المحفوظة للكاتب لهذه المراجعة فقط؛ لا شهادة على استمرارية مصدر الوسيط أو حالة السوق")
    return line


# --- Commands ---

_SCALAR_TRACK_LINK = re.compile(r"track_(post_)?([1-9][0-9]{0,17})")
_SCALAR_TRACK_UNAVAILABLE = "⚠️ تعذر التحقق من المنشور المصدر. افتح رابط المتابعة من المنشور الأصلي أو حدّث بطاقته."


async def _start_linked_scalar_monitor(update, context, db_session, token, account):
    match = _SCALAR_TRACK_LINK.fullmatch(token)
    actor_id = getattr(getattr(update, "effective_user", None), "id", None)
    chat = getattr(update, "effective_chat", None)
    if (type(actor_id) is not int or getattr(chat, "type", None) != "private"
            or getattr(chat, "id", None) != actor_id or account.telegram_user_id != actor_id or not account.is_active):
        await update.effective_message.reply_text(_SCALAR_TRACK_UNAVAILABLE)
        return
    if match is None:
        reply = "❌ رابط غير صالح. افتح رابط المتابعة من المنشور الأصلي."
    else:
        identifier = int(match.group(2))
        grant = await authorize_scalar_source(db_session, context.bot, actor_telegram_id=actor_id,
                                               delivery_id=identifier if match.group(1) else None,
                                               rec_id=None if match.group(1) else identifier)
        if grant is None:
            reply = _SCALAR_TRACK_UNAVAILABLE
        else:
            trade = get_service(context, "trade_service", TradeService)
            rid = grant.source.recommendation_id
            result = await trade.create_trade_from_recommendation(str(actor_id), rid, db_session=db_session, scalar_source_grant=grant)
            if result.get("success"):
                source_ref = display_ref_or_unavailable(result.get("source_public_ref"))
                source_label = qualified_owner_code(result.get("source_analyst_code"), "AN") or "إشارة محلل"
                channel_label = qualified_owner_code(result.get("channel_code"), "CH") or "القناة غير متاحة"
                trade_ref = display_ref_or_unavailable(
                    qualified_display_ref(result.get("display_ref"))
                    or qualified_display_ref(result.get("public_ref"))
                )
                reply = (
                    "✅ <b>بدأت المتابعة</b>\n"
                    f"📡 <b>المصدر:</b> {_h(source_label)} · {_h(channel_label)}\n"
                    f"🆔 <b>مرجع الصفقة:</b> <code>{_h(trade_ref)}</code>\n"
                    f"🔗 <b>مرجع التوصية المصدر:</b> <code>{_h(source_ref)}</code>\n"
                    f"📌 <b>الأصل:</b> #{_h(result['asset'])} · <b>الحالة:</b> {_h(arabic_status_label(result.get('status') or 'WATCHLIST'))}"
                )
            else:
                error = str(result.get("error") or "")
                # No backslash inside an f-string expression: Python 3.11.
                error_text = error if any(0x0600 <= ord(ch) <= 0x06FF for ch in error) else _SCALAR_TRACK_UNAVAILABLE
                reply = _h(error_text) if error_text.startswith("⚠️") else f"⚠️ {_h(error_text)}"
    await _reply_with_menu(update, context, reply, account=account,
                           baseline_markup=get_main_menu_keyboard(account.user_type == UserType.ANALYST))


_PLAN_TRACK_LINK = re.compile(r"track_plan_([1-9][0-9]{0,9})")
_PLAN_TRACK_UNAVAILABLE = "⚠️ رابط متابعة الخطة غير متاح."


async def _start_linked_plan_monitor(update, context, db_session, token):
    match = _PLAN_TRACK_LINK.fullmatch(token)
    actor = getattr(update, "effective_user", None)
    chat = getattr(update, "effective_chat", None)
    actor_id = getattr(actor, "id", None)
    if (not match or type(actor_id) is not int or getattr(chat, "type", None) != "private"
            or getattr(chat, "id", None) != actor_id):
        await update.effective_message.reply_text(_PLAN_TRACK_UNAVAILABLE)
        return
    account = UserRepository(db_session).find_by_telegram_id(actor_id)
    if account is None or not account.is_active:
        await update.effective_message.reply_text(_PLAN_TRACK_UNAVAILABLE)
        return
    grant = await authorize_plan_source(db_session, context.bot, actor_telegram_id=actor_id,
                                        delivery_id=int(match.group(1)))
    if grant is None:
        await update.effective_message.reply_text(_PLAN_TRACK_UNAVAILABLE)
        return
    trade = get_service(context, "trade_service", TradeService)
    outcome = await trade.create_trade_from_recommendation(str(actor_id), grant.source.recommendation_id,
                                                           db_session=db_session, plan_source_grant=grant)
    await update.effective_message.reply_text("✅ أضيفت الخطة للمتابعة فقط." if outcome.get("success")
                                              else _PLAN_TRACK_UNAVAILABLE)


_CHANNEL_ANALYSIS = re.compile(r"analysis_(post|plan|rec)_([1-9][0-9]{0,17})(?:_c([1-9][0-9]{0,17})(?:_([1-9][0-9]{0,17}))?)?")
_CHANNEL_ANALYSIS_DENIED = "لا يمكن فتح تحليل التوصية. افتح الرابط من محادثتك الخاصة بحساب تيليجرام موثّق ومخوّل لهذه القناة."


def _stored_card_snapshot(session, recommendation_id, channel_id=None, message_id=None):
    """Snapshot of the latest CONFIRMED edit of this exact card, or None.

    Only a SENT CREATE/UPDATE for the same channel (and post, when known)
    counts; if that latest confirmed edit carries no snapshot the record
    declares Price: Unavailable instead of falling back to an older one.
    """
    from datetime import datetime
    from decimal import Decimal
    from capitalguard.infrastructure.db.models import PublicationDelivery
    from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
    query = (session.query(PublicationDelivery)
             .filter(PublicationDelivery.recommendation_id == recommendation_id,
                     PublicationDelivery.operation.in_(("CREATE", "UPDATE")),
                     PublicationDelivery.status == "SENT"))
    if channel_id is not None:
        query = query.filter(PublicationDelivery.telegram_channel_id == channel_id)
    if message_id is not None:
        query = query.filter(PublicationDelivery.telegram_message_id == message_id)
    row = query.order_by(PublicationDelivery.sent_at.desc(),
                         PublicationDelivery.id.desc()).first()
    snap = (row.payload_json or {}).get('card_snapshot') if row is not None else None
    if not isinstance(snap, dict):
        return None
    try:
        return CardObservedQuote(
            symbol=snap['symbol'], market=snap['market'],
            price=Decimal(str(snap['price'])), source=snap['source'],
            observed_at=datetime.fromisoformat(snap['observed_at']))
    except Exception:
        return None


async def _analysis_observed_quote(context, rec, stored_quote):
    """One price story across surfaces (2026-12-31 ETH report).

    The stored edit-time snapshot stands when it exists. When the latest
    confirmed edit stored none (degraded feed at edit time cleared the
    stream quote), fall back to the same timed venue quote the private
    card's price refresh uses, instead of declaring the price unavailable
    while the private card shows a dated observed price. The quote is
    validated fresh/proven exactly as the private card validates it; a
    closed record reads no price."""
    if stored_quote is not None:
        return stored_quote
    status = getattr(getattr(rec, 'status', None), 'value', getattr(rec, 'status', None))
    if str(status or '').upper() == 'CLOSED':
        return None
    try:
        from capitalguard.application.services.price_service import PriceService
        price_svc = get_service(context, "price_service", PriceService)
        asset = getattr(rec, 'asset', None)
        symbol = str(getattr(asset, 'value', asset) or '')
        market = str(getattr(rec, 'market', '') or '').lower()
        quote = await (price_svc.get_timed_spot_quote(symbol) if 'spot' in market
                       else price_svc.get_timed_futures_quote(symbol))
    except Exception as exc:
        _log_swallowed(log, "commands:analysis_quote", exc, level=logging.WARNING)
        return None
    from .ui_texts import _available_card_quote
    return _available_card_quote(rec, symbol, quote)


async def _open_channel_analysis(update, context, token):
    from .ui_texts import build_channel_analysis_text
    from capitalguard.infrastructure.notify.telegram import TelegramNotifier

    message = getattr(update, 'effective_message', None)
    if message is None:
        return
    actor = role_menu.private_user(update)
    match = _CHANNEL_ANALYSIS.fullmatch(token)
    if not match or actor is None or type(actor.id) is not int or actor.id <= 0:
        await message.reply_text(_CHANNEL_ANALYSIS_DENIED)
        return

    family, delivery, card_channel, card_message = match.groups()
    authorize = authorize_plan_source if family == 'plan' else authorize_scalar_source
    text = None
    try:
        # This branch precedes regular /start registration and never commits.
        with independent_read_session() as session:
            account = UserRepository(session).find_by_telegram_id(actor.id)
            if family == 'rec':
                # Unlinked legacy card: owning analyst, or a member of the
                # card's channel (the audience that saw the close price).
                repo = RecommendationRepository()
                row = repo.get(session, int(delivery)) if account and account.is_active else None
                allowed = bool(row is not None and account.telegram_user_id == actor.id
                               and row.analyst_id == account.id and not row.is_shadow)
                if not allowed and row is not None and not row.is_shadow and card_channel and card_message:
                    # Prove from the publication record that this channel
                    # and post belong to this recommendation first.
                    from capitalguard.infrastructure.db.models import PublishedMessage
                    proven = (session.query(PublishedMessage)
                              .filter_by(recommendation_id=row.id,
                                         telegram_channel_id=-int(card_channel),
                                         telegram_message_id=int(card_message))
                              .first() is not None)
                    if proven:
                        try:
                            member = await context.bot.get_chat_member(
                                chat_id=-int(card_channel), user_id=actor.id)
                            status = getattr(member, 'status', None)
                            allowed = (getattr(getattr(member, 'user', None), 'id', None) == actor.id
                                       and (status in {'creator', 'administrator', 'member'}
                                            or (status == 'restricted'
                                                and getattr(member, 'is_member', None) is True)))
                        except Exception:
                            allowed = False
                if allowed:
                    rec = repo._to_entity(row)
                    if rec is not None:
                        # Snapshot only when this exact card is proven;
                        # no stored snapshot falls back to the timed
                        # venue quote, labelled as the dated snapshot
                        # it is, never as an edit-time one.
                        stored = (_stored_card_snapshot(session, rec.id, -int(card_channel),
                                                        int(card_message))
                                  if card_channel and card_message else None)
                        quote = await _analysis_observed_quote(context, rec, stored)
                        text = build_channel_analysis_text(
                            rec, observed_quote=quote,
                            observed_quote_label=('لقطة سعر عند التحرير' if stored is not None
                                                  else 'لقطة سعر مرصودة'))
            elif account and account.is_active and account.telegram_user_id == actor.id:
                grant = await authorize(session, context.bot, actor_telegram_id=actor.id, delivery_id=int(delivery))
                if grant and grant.actor_telegram_id == actor.id and grant.source.delivery_id == int(delivery):
                    session.refresh(account, attribute_names=['is_active', 'telegram_user_id'])
                    repo = RecommendationRepository()
                    row = (repo.get(session, grant.source.recommendation_id)
                           if account.is_active and account.telegram_user_id == actor.id else None)
                    if (row is not None and row.id == grant.source.recommendation_id and not row.is_shadow
                            and carries_plan(row) == (family == 'plan')
                            and not is_native_spot_paper_revision(row.native_acceptance_revision)):
                        rec = repo._to_entity(row)
                        if rec is not None:
                            # Record depth shows the dated snapshot stored
                            # at card edit time; when that edit stored none
                            # (degraded feed), the timed venue quote the
                            # private card uses stands instead of a bare
                            # Price: Unavailable (2026-12-31 ETH report).
                            stored = _stored_card_snapshot(
                                session, rec.id, grant.source.channel_id,
                                grant.source.message_id)
                            quote = await _analysis_observed_quote(context, rec, stored)
                            text = build_channel_analysis_text(
                                rec, observed_quote=quote,
                                observed_quote_label=('لقطة سعر عند التحرير' if stored is not None
                                                      else 'لقطة سعر مرصودة'))
    except Exception as exc:
        log.warning("Channel recommendation analysis unavailable: %s", type(exc).__name__)
    if text is None:
        await message.reply_text(_CHANNEL_ANALYSIS_DENIED)
    else:
        await message.reply_html(text)


@before_start_storage
@uow_transaction
async def _standard_start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, **kwargs):
    """
    The Gatekeeper:
    1. Registers after the outer privacy notice when the release flag is on.
    2. Checks Channel Subscription.
    3. Activates Trader immediately if subscribed.
    """
    if context.args and context.args[0].startswith("track_plan_"):
        return await _start_linked_plan_monitor(update, context, db_session, context.args[0])
    user = update.effective_user
    log.info(f"User {user.id} initiated /start.")
    
    # 1. Register User
    repo = UserRepository(db_session)
    db_user = repo.find_or_create(telegram_id=user.id, first_name=user.first_name, username=user.username)

    # 2. Check Subscription
    is_subscribed = await _check_channel_membership(update, context, user.id, settings.TELEGRAM_CHAT_ID)

    if not is_subscribed:
        title = await pf.updates_channel_title(context.bot, settings.TELEGRAM_CHAT_ID)
        msg, kb = pf.subscription_refusal(
            title, pf.real_invite_link(settings.TELEGRAM_CHANNEL_INVITE_LINK))
        if (private_user := role_menu.private_user(update)) is not None:
            await role_menu.clear_display(context.bot, private_user.id, language=getattr(private_user, 'language_code', None))
        await update.message.reply_html(msg, reply_markup=kb)
        return

    # 3. Auto-Activate
    if not db_user.is_active:
        db_user.is_active = True
        db_session.commit()

    # Scalar follows retain the normal updates subscription and activation
    # gates above; the publication-source check is a separate, additional gate.
    if context.args and context.args[0].startswith("track_"):
        return await _start_linked_scalar_monitor(update, context, db_session, context.args[0], db_user)

    # Welcome Message
    if role_menu.private_user(update) is None:
        is_analyst = (db_user.user_type == UserType.ANALYST)
        is_admin = str(user.id) == str(getattr(settings, "TELEGRAM_ADMIN_CHAT_ID", ""))
        role_title = "محلل 🎓" if is_analyst else "متداول 💼"
        welcome = (
            f"✅ <b>أهلاً بك في CapitalGuard، {_h(user.first_name)}</b> — تم تفعيل الوصول.\n"
            f"🔰 دورك: <b>{role_title}</b>\n\n"
            + ("خطوتك التالية: ألصق نص توصية هنا لإنشائها الآن، أو افتح /newrec."
               if is_analyst else "خطوتك التالية: محفظتك ومتابعاتك في /myportfolio.")
        )
        await update.message.reply_html(welcome, reply_markup=get_main_menu_keyboard(is_analyst, is_admin))
        return

    def welcome(menu):
        if menu.owner:
            role_title, nxt = 'مالك النظام 🛠️', 'خطوتك التالية: لوحة الإدارة من /admin، أو إنشاء توصية من القائمة.'
        elif menu.analyst:
            role_title, nxt = 'محلل 🎓', 'خطوتك التالية: ألصق نص توصية هنا لإنشائها الآن، أو افتح /newrec لطرق الإنشاء، ومنشوراتك في /myportfolio.'
        else:
            role_title, nxt = 'متداول 💼', 'خطوتك التالية: محفظتك ومتابعاتك في /myportfolio، وصفقاتك في /mytrades.'
        return (f'✅ <b>أهلاً بك في CapitalGuard، {_h(user.first_name)}</b> — تم تفعيل الوصول.\n'
                f'🔰 دورك: <b>{role_title}</b>\n\n{nxt}')
    await _reply_with_menu(update, context, welcome, account=db_user)


@uow_transaction
@require_active_user
async def commands_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    """Role directory from the one inventory behind the native Telegram menu:
    available commands only, restricted ones hidden, operations separated."""
    menu = role_menu.menu_for(update, db_user)
    if not menu.private:
        await update.message.reply_html(role_menu.GROUP_GUIDE)
        return
    rows = [[InlineKeyboardButton("📂 محفظتي", callback_data="mgmt:hub"),
             InlineKeyboardButton("❓ المساعدة", callback_data="pf:help")]]
    if menu.analyst:
        rows.insert(0, [InlineKeyboardButton("🚀 إنشاء توصية", callback_data="pf:newrec")])
    elif menu.trader:
        rows.append([InlineKeyboardButton("🎓 طلب الترقية إلى محلل", callback_data="upgrade:request")])
    await update.message.reply_html(role_menu.directory(menu),
                                    reply_markup=InlineKeyboardMarkup(rows))


@uow_transaction
async def verify_subscription_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, **kwargs):
    query = update.callback_query
    await query.answer("جارٍ التحقق من الاشتراك…")
    
    user = query.from_user
    repo = UserRepository(db_session)
    if settings.TELEGRAM_PRIVACY_NOTICE_ENABLED:
        if role_menu.private_user(update) is None:
            await send_privacy_notice(update)
            return
        db_user = repo.find_by_telegram_id(user.id)
        if db_user is None:
            await send_privacy_notice(update, next_step="\nلبدء الاستخدام أرسل /start.")
            return
        if not await send_privacy_notice(update):
            return

    is_subscribed = await _check_channel_membership(update, context, user.id, settings.TELEGRAM_CHAT_ID)

    if is_subscribed:
        if not settings.TELEGRAM_PRIVACY_NOTICE_ENABLED:
            db_user = repo.find_or_create(telegram_id=user.id, first_name=user.first_name)
        db_user.is_active = True
        db_session.commit()
        
        title = await pf.updates_channel_title(context.bot, settings.TELEGRAM_CHAT_ID)
        await query.delete_message()
        async def dispatch(_menu, markup):
            await context.bot.send_message(chat_id=user.id, text=pf.subscription_verified(title),
                                           parse_mode='HTML', reply_markup=markup if markup is not None else
                                           get_main_menu_keyboard(db_user.user_type == UserType.ANALYST))
        await _dispatch_menu(update, context, db_user, dispatch)
    else:
        if (private_user := role_menu.private_user(update)) is not None:
            await role_menu.clear_display(context.bot, private_user.id, language=getattr(private_user, 'language_code', None))
        title = await pf.updates_channel_title(context.bot, settings.TELEGRAM_CHAT_ID)
        text, kb = pf.subscription_failed(title)
        await query.edit_message_text(text=text, reply_markup=kb, parse_mode="HTML")

UPGRADE_INFO_AR = (
    "🎓 <b>الترقية إلى محلل</b>\n"
    "حساب المحلل يتيح لك: نشر التوصيات إلى قنواتك، والإنشاء البصري، وأدوات التحليل.\n"
    "طلبك يُحفظ ويبقى حتى يقرر المالك، ويصلك القرار هنا، وإن رُفض وصلك سببه المسجل.\n\n"
    "اضغط الزر أدناه لإرسال طلبك."
)
UPGRADE_ALREADY_AR = "🎓 حسابك محلل بالفعل. لا حاجة لطلب ترقية."
UPGRADE_SENT_AR = "📨 حُفظ طلب الترقية وأُرسل إلى المالك. يبقى طلبك قائماً حتى القرار، وسيصلك هنا."
UPGRADE_WAIT_AR = "⏳ طلبك السابق ما يزال قائماً بانتظار قرار المالك. لا حاجة لطلب جديد؛ سيصلك القرار هنا."
UPGRADE_NO_ADMIN_AR = pf.refusal(
    "لم يُرسل طلب الترقية", "جهة مراجعة الطلبات غير مهيأة في إعدادات النظام الآن.",
    "حاول لاحقاً؛ لم يُحفظ طلب ناقص.")
UPGRADE_APPROVED_AR = "🎉 تمت ترقية حسابك إلى محلل. أرسل /start لتحديث قائمتك، أو ألصق نص توصية لإنشائها الآن."


def _upgrade_admin_chat_id():
    raw = getattr(settings, "TELEGRAM_ADMIN_CHAT_ID", None)
    try:
        return int(str(raw).strip()) if raw not in (None, "") else None
    except ValueError:
        return None


def _pending_upgrade(session, telegram_user_id):
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    return (session.query(AnalystUpgradeRequest)
            .filter(AnalystUpgradeRequest.telegram_user_id == telegram_user_id,
                    AnalystUpgradeRequest.status == "pending")
            .order_by(AnalystUpgradeRequest.id.desc()).first())


def _upgrade_decision_keyboard(request_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ موافقة", callback_data=f"upgrade:ok:{request_id}"),
        InlineKeyboardButton("❌ رفض بسبب", callback_data=f"upgrade:no:{request_id}"),
    ]])


def _upgrade_notice_text(row):
    uname = f"@{row.requester_username}" if getattr(row, "requester_username", None) else "بلا اسم مستخدم"
    return (
        "📥 <b>طلب ترقية إلى محلل</b>\n"
        f"الاسم: {_h(row.requester_name or 'غير مذكور')} · {_h(uname)}\n"
        "الطلب محفوظ ويبقى حتى قرارك. الرفض يتطلب سبباً مسجلاً يصل صاحبه.\n"
        "كل الطلبات المعلقة في /upgrade_requests."
    )


UPGRADE_NOTICE_CLAIM_LEASE_SECONDS = 120


async def _deliver_upgrade_notice(bot, request_id, *, due_only=False) -> bool:
    """One durable owner-notice attempt under an atomic row claim.

    Every entry point (due sweep, owner entry, requester resubmission)
    funnels here.  The claim is a single conditional UPDATE committed
    *before* the Telegram await: it wins only while the request is pending,
    unnotified and unclaimed (or its claim lease has expired), never
    inside a provider RetryAfter cooldown, and — for the due sweep
    (``due_only``) — only while the retry time is still due at claim time,
    so an id selected before a backoff was recorded is never sent early.
    The cooldown is destination-wide, not per-request: every notice goes
    to the same admin chat, so a RetryAfter recorded on any request row
    (the durable store this design already keeps it in, surviving
    restarts) blocks every other request's claim until it expires —
    including ids a sweep selected before the cooldown was recorded and
    manual resubmissions of a different request.  Sends to that one
    destination are also serialized through the claim (no second claim
    while another notice is in flight), so a different request cannot be
    claimed just before a RetryAfter is recorded and then sent inside
    the provider's explicit ban.
    A manual resubmission may bypass our own ordinary backoff (the
    requester's explicit retry) but never Telegram's explicit RetryAfter
    cooldown and never an in-flight claim.  Exactly one sender therefore
    holds the request across the await; the others return without sending.

    Outcomes are recorded against the claim token alone — never against
    the request's status — so a sender whose lease expired mid-send cannot
    clobber a newer claim, and a request decided (approved/rejected)
    between claim and Telegram's reply still gets its outcome recorded:
    in particular a RetryAfter cooldown is preserved destination-wide even
    when the request that drew it is no longer pending (and even if its
    claim was superseded after lease expiry), because the ban binds the
    admin chat, not that request.  No database lock is held across the
    Telegram await: the claim transaction (and its destination advisory
    lock) commits before the send, and outcome accounting is a fresh
    short token-fenced update afterwards.
    - proven success: ``owner_notified_at`` set, claim and retry cleared;
    - proven rejection (BadRequest/Forbidden/RetryAfter) and any other
      failure: claim released, backoff recorded; a RetryAfter also records
      its own cooldown separately, which no send path may bypass, while
      an ordinary backoff alone still lets an explicit resubmission
      retry at once;
    - unconfirmed outcome (TimedOut/NetworkError — the same classification
      the existing notifier uses — or cancellation): Telegram may already
      hold the message, so the claim is *kept* until its lease expires and
      the retry is due then — recoverable, bounded at-least-once, never an
      immediate second send racing the first.
    """
    import uuid
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import exists, func, or_, select, text
    from sqlalchemy.orm import aliased
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    from capitalguard.infrastructure.db.uow import session_scope
    admin_id = _upgrade_admin_chat_id()
    if admin_id is None:
        return False
    token = uuid.uuid4().hex
    with session_scope() as session:
        # Serialize claim transactions for this destination: under
        # READ COMMITTED two simultaneous claims on *different* rows
        # would otherwise each miss the other's uncommitted claim in
        # the busy/cooldown subqueries below and both send.  The
        # transaction-scoped advisory lock (Postgres, production) is
        # held only for this short claim transaction — never across
        # the Telegram await — and the claim UPDATE that follows it
        # reads a fresh snapshot, so the loser sees the winner's
        # committed claim (or a recorded cooldown) and refuses.
        # SQLite serializes writers itself, so no lock is taken there.
        bind = session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:scope_key))"),
                {"scope_key": f"capitalguard:upgrade-notice:{admin_id}"})
        now = datetime.now(timezone.utc)
        lease_until = now + timedelta(
            seconds=UPGRADE_NOTICE_CLAIM_LEASE_SECONDS)
        # Destination-wide gates, checked inside the same atomic claim:
        # any row's unexpired provider cooldown (all notices share the
        # one admin chat, whatever that row's status now is) and any
        # other row's in-flight claim both refuse this claim, so no path
        # — sweep, owner entry, manual resubmission of another request —
        # sends to the admin chat inside Telegram's explicit ban.
        other = aliased(AnalystUpgradeRequest)
        destination_cooldown = exists(select(other.id).where(
            other.owner_notice_retry_after_until > now))
        destination_busy = exists(select(other.id).where(
            other.id != request_id,
            other.owner_notice_claim_expires_at > now))
        claim = (session.query(AnalystUpgradeRequest)
                 .filter(AnalystUpgradeRequest.id == request_id,
                         AnalystUpgradeRequest.status == "pending",
                         AnalystUpgradeRequest.owner_notified_at.is_(None),
                         or_(AnalystUpgradeRequest.owner_notice_claim_expires_at.is_(None),
                             AnalystUpgradeRequest.owner_notice_claim_expires_at <= now),
                         ~destination_cooldown,
                         ~destination_busy))
        if due_only:
            claim = claim.filter(
                or_(AnalystUpgradeRequest.owner_notice_next_at.is_(None),
                    AnalystUpgradeRequest.owner_notice_next_at <= now))
        won = claim.update(
            {AnalystUpgradeRequest.owner_notice_claim_token: token,
             AnalystUpgradeRequest.owner_notice_claim_expires_at: lease_until,
             AnalystUpgradeRequest.owner_notice_attempts:
                 func.coalesce(AnalystUpgradeRequest.owner_notice_attempts, 0) + 1},
            synchronize_session=False)
        if not won:
            row = session.get(AnalystUpgradeRequest, request_id)
            # Already delivered by the sender who held the claim: proven.
            # Anything else (in-flight claim, not due, decided, gone) is
            # not this sender's to send.
            return bool(row is not None and row.status == "pending"
                        and row.owner_notified_at is not None)
        session.expire_all()
        row = session.get(AnalystUpgradeRequest, request_id)
        attempts = row.owner_notice_attempts or 1
        text, kb = _upgrade_notice_text(row), _upgrade_decision_keyboard(row.id)
    # Claim committed above (session_scope exit) before any await.
    try:
        await bot.send_message(chat_id=admin_id, text=text, parse_mode="HTML", reply_markup=kb)
    except Exception as exc:
        from telegram.error import (BadRequest, Forbidden, NetworkError,
                                    RetryAfter, TimedOut)
        # BadRequest subclasses NetworkError in PTB but is a proven
        # rejection; only a bare timeout/network failure is unconfirmed.
        unconfirmed = (isinstance(exc, (TimedOut, NetworkError))
                       and not isinstance(exc, (BadRequest, Forbidden, RetryAfter)))
        log.warning("upgrade request notice %s: error_type=%s",
                    "outcome unconfirmed, claim held to lease expiry"
                    if unconfirmed else "not delivered",
                    type(exc).__name__)
        failed_at = datetime.now(timezone.utc)
        with session_scope() as session:
            from sqlalchemy import case
            cooldown_col = AnalystUpgradeRequest.owner_notice_retry_after_until
            # Token fence only: status may have changed (decided) while
            # Telegram answered, and that must not lose the outcome.
            own = (session.query(AnalystUpgradeRequest)
                   .filter(AnalystUpgradeRequest.id == request_id,
                           AnalystUpgradeRequest.owner_notice_claim_token == token))
            if not unconfirmed:
                delay = min(60 * (2 ** min(attempts, 6)), 3600)
                if isinstance(exc, RetryAfter):
                    retry_after = exc.retry_after
                    seconds = (retry_after.total_seconds()
                               if hasattr(retry_after, "total_seconds") else retry_after)
                    seconds = int(seconds or 0)
                    delay = max(delay, seconds)
                    # The provider's cooldown binds the destination, so it
                    # is recorded on the causing row whatever that row's
                    # status or claim now is (decided mid-send, or claim
                    # superseded after lease expiry): the claim gate reads
                    # it destination-wide.  Keep the later of any standing
                    # cooldown and this one; never shorten a provider ban.
                    retry_after_until = failed_at + timedelta(seconds=seconds)
                    (session.query(AnalystUpgradeRequest)
                     .filter(AnalystUpgradeRequest.id == request_id)
                     .update({cooldown_col: case(
                         (cooldown_col > retry_after_until, cooldown_col),
                         else_=retry_after_until)},
                         synchronize_session=False))
                own.update({AnalystUpgradeRequest.owner_notice_claim_token: None,
                            AnalystUpgradeRequest.owner_notice_claim_expires_at: None,
                            AnalystUpgradeRequest.owner_notice_next_at:
                                failed_at + timedelta(seconds=delay),
                            # An ordinary failure never erases an unexpired
                            # provider cooldown (e.g. recorded by a stale
                            # sender after this claim); only an expired
                            # value is cleared.
                            cooldown_col: case(
                                (cooldown_col > failed_at, cooldown_col),
                                else_=None)},
                           synchronize_session=False)
            else:
                # Keep token+lease: no sender may retry until expiry, and
                # the due sweep then recovers it (next_at = lease expiry).
                own.update({AnalystUpgradeRequest.owner_notice_next_at: lease_until},
                           synchronize_session=False)
        return False
    with session_scope() as session:
        from sqlalchemy import case
        marked_at = datetime.now(timezone.utc)
        cooldown_col = AnalystUpgradeRequest.owner_notice_retry_after_until
        # Token fence only, as on the failure path: a request decided
        # during the send still releases its claim here instead of
        # blocking the destination until lease expiry.  An unexpired
        # provider cooldown (recorded by a stale sender after this claim)
        # is never erased by this success; only an expired one clears.
        marked = (session.query(AnalystUpgradeRequest)
                  .filter(AnalystUpgradeRequest.id == request_id,
                          AnalystUpgradeRequest.owner_notice_claim_token == token)
                  .update({AnalystUpgradeRequest.owner_notified_at: marked_at,
                           AnalystUpgradeRequest.owner_notice_next_at: None,
                           cooldown_col: case(
                               (cooldown_col > marked_at, cooldown_col),
                               else_=None),
                           AnalystUpgradeRequest.owner_notice_claim_token: None,
                           AnalystUpgradeRequest.owner_notice_claim_expires_at: None},
                          synchronize_session=False))
        if not marked:
            # The send itself is proven; only the bookkeeping was
            # superseded (lease expiry / decision during the await).
            log.warning("upgrade request notice sent but claim superseded before marking")
    return True


async def deliver_pending_upgrade_notices(bot, *, limit=20) -> int:
    """Redelivery sweep: every pending request whose owner notice never
    landed (and whose retry time is due) is sent again. Runs unattended on
    the job queue (register_commands) and opportunistically on owner entry
    points; a delivered notice is never resent.  Selection is only a
    candidate list: ``_deliver_upgrade_notice(due_only=True)`` rechecks
    due-ness and claims atomically, so a row whose backoff or claim was
    recorded after selection is not sent early or twice."""
    from datetime import datetime, timezone
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    from capitalguard.infrastructure.db.uow import session_scope
    now = datetime.now(timezone.utc)
    with session_scope() as session:
        # Due-ness (and no live claim) is filtered in SQL *before* the
        # limit: a page of not-yet-due or in-flight rows must never starve
        # a due notice sitting behind them.
        from sqlalchemy import exists, or_, select
        from sqlalchemy.orm import aliased
        # A destination-wide provider cooldown recorded on any row
        # empties the sweep: the claim gate in _deliver_upgrade_notice
        # rechecks it per id regardless (ids selected before a cooldown
        # was recorded are refused there), this only avoids the walk.
        any_row = aliased(AnalystUpgradeRequest)
        ids = [row.id for row in session.query(AnalystUpgradeRequest)
               .filter(AnalystUpgradeRequest.status == "pending",
                       AnalystUpgradeRequest.owner_notified_at.is_(None),
                       ~exists(select(any_row.id).where(
                           any_row.owner_notice_retry_after_until > now)),
                       or_(AnalystUpgradeRequest.owner_notice_next_at.is_(None),
                           AnalystUpgradeRequest.owner_notice_next_at <= now),
                       or_(AnalystUpgradeRequest.owner_notice_claim_expires_at.is_(None),
                           AnalystUpgradeRequest.owner_notice_claim_expires_at <= now))
               .order_by(AnalystUpgradeRequest.id.asc()).limit(limit).all()]
    delivered = 0
    for request_id in ids:
        if await _deliver_upgrade_notice(bot, request_id, due_only=True):
            delivered += 1
    return delivered


UPGRADE_NOTICE_SWEEP_INTERVAL_SECONDS = 60


async def _upgrade_notice_sweep_job(context):
    """Unattended due-retry: the automatic redelivery the requester is
    promised runs on the job queue whether or not the owner ever opens a
    panel; owner entry points only sweep opportunistically sooner."""
    try:
        await deliver_pending_upgrade_notices(context.bot)
    except Exception as exc:
        log.warning("upgrade notice sweep failed: error_type=%s", type(exc).__name__)


def register_upgrade_notice_sweeper(app) -> bool:
    """Schedule the sweep once. False (and a loud log) when the application
    has no job queue, so the automatic-retry promise is never silently
    unsupported."""
    jq = getattr(app, "job_queue", None)
    if jq is None:
        log.warning("No job queue: upgrade notice sweeper not scheduled.")
        return False
    get_jobs = getattr(jq, "get_jobs_by_name", None)
    if callable(get_jobs) and get_jobs("upgrade-notice-sweeper"):
        return True
    jq.run_repeating(_upgrade_notice_sweep_job,
                     interval=UPGRADE_NOTICE_SWEEP_INTERVAL_SECONDS, first=30,
                     name="upgrade-notice-sweeper",
                     job_kwargs={"max_instances": 1, "coalesce": True,
                                 "misfire_grace_time": 60})
    return True


async def upgrade_requests_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """The owner's pending list: every undecided request, each with its own
    decision buttons, whether or not its first notice landed."""
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    from capitalguard.infrastructure.db.uow import session_scope
    admin_id = _upgrade_admin_chat_id()
    if admin_id is None or update.effective_user is None or update.effective_user.id != admin_id:
        await update.message.reply_html(pf.admin_only_refusal())
        return
    await deliver_pending_upgrade_notices(context.bot)
    with session_scope() as session:
        rows = (session.query(AnalystUpgradeRequest)
                .filter(AnalystUpgradeRequest.status == "pending")
                .order_by(AnalystUpgradeRequest.id.asc()).all())
        snapshot = [(row.id, _upgrade_notice_text(row), row.owner_notified_at is not None)
                    for row in rows]
    if not snapshot:
        await update.message.reply_text("لا طلبات ترقية معلقة الآن.")
        return
    await update.message.reply_text(f"طلبات الترقية المعلقة: {len(snapshot)}")
    for request_id, text, notified in snapshot:
        suffix = "" if notified else "\n(لم يصل إشعار هذا الطلب قبل هذه القائمة؛ قرارك من هنا يكفي.)"
        await update.message.reply_html(text + suffix,
                                        reply_markup=_upgrade_decision_keyboard(request_id))


@uow_transaction
@require_active_user
async def request_analyst_upgrade(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    if db_user.user_type == UserType.ANALYST:
        await update.message.reply_html(UPGRADE_ALREADY_AR)
        return
    pending = _pending_upgrade(db_session, db_user.telegram_user_id)
    if pending is not None and pending.owner_notified_at is not None:
        await update.message.reply_html(UPGRADE_WAIT_AR)
        return
    if pending is not None:
        # Saved but the owner notice never landed: resubmission is the
        # redelivery trigger, never a rejection.
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(
            "📨 إعادة إرسال إشعار الطلب إلى المالك", callback_data="upgrade:request")]])
        await update.message.reply_html(
            "📨 طلبك محفوظ وقائم، وتعذّر إشعار المالك به حتى الآن. اضغط الزر لإعادة "
            "إرسال الإشعار؛ لن يُنشأ طلب ثانٍ ولن يضيع طلبك.", reply_markup=kb)
        return
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("📨 إرسال طلب الترقية", callback_data="upgrade:request")]])
    await update.message.reply_html(UPGRADE_INFO_AR, reply_markup=kb)


async def upgrade_request_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Persist the request first (durable, one pending per user by database
    constraint), then deliver the owner notice; a failed send stays on the
    row for redelivery and resubmission retries it."""
    from sqlalchemy.exc import IntegrityError
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    from capitalguard.infrastructure.db.uow import session_scope
    query = update.callback_query
    user = update.effective_user
    await query.answer()
    admin_id = _upgrade_admin_chat_id()
    if admin_id is None:
        await query.edit_message_text(UPGRADE_NO_ADMIN_AR, parse_mode="HTML")
        return
    request_id = None
    with session_scope() as session:
        account = UserRepository(session).find_by_telegram_id(user.id)
        if account is not None and account.user_type == UserType.ANALYST:
            await query.edit_message_text(UPGRADE_ALREADY_AR, parse_mode="HTML")
            return
        pending = _pending_upgrade(session, user.id)
        if pending is not None:
            if pending.owner_notified_at is not None:
                await query.edit_message_text(UPGRADE_WAIT_AR, parse_mode="HTML")
                return
            request_id = pending.id  # retry the undelivered notice below
        else:
            row = AnalystUpgradeRequest(
                telegram_user_id=user.id, status="pending",
                requester_name=(getattr(user, "first_name", None) or "")[:128] or None,
                requester_username=(getattr(user, "username", None) or "")[:64] or None)
            session.add(row)
            try:
                session.flush()
                request_id = row.id
            except IntegrityError:
                # The one-pending constraint won a race: adopt the row that
                # exists instead of creating a second pending request.
                session.rollback()
                pending = _pending_upgrade(session, user.id)
                if pending is None:
                    raise
                if pending.owner_notified_at is not None:
                    await query.edit_message_text(UPGRADE_WAIT_AR, parse_mode="HTML")
                    return
                request_id = pending.id
    if await _deliver_upgrade_notice(context.bot, request_id):
        await query.edit_message_text(UPGRADE_SENT_AR, parse_mode="HTML")
    else:
        await query.edit_message_text(
            "📨 حُفظ طلب الترقية، وتعذّر إشعار المالك لحظياً. الإشعار محفوظ وسيُعاد "
            "إرساله تلقائياً في موعده دون انتظار تفاعل، ويظهر طلبك في قائمة المالك المعلقة؛ يبقى قائماً حتى القرار، "
            "وإعادة الضغط هنا لا تنشئ طلباً ثانياً.",
            parse_mode="HTML")


UPGRADE_REJECT_REASONS = {
    "channel": "لا توجد قناة توصيات مرتبطة بحسابك بعد؛ اربط قناتك ثم أعد الطلب.",
    "activity": "لا نشاط نشر مثبتاً بعد؛ انشر في قناتك فترة ثم أعد الطلب.",
    "info": "معلومات الطلب غير مكتملة؛ حدّث ملفك ثم أعد الطلب.",
}


async def upgrade_decision_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner decision on a durable request. Rejection requires a recorded
    reason chosen here, and that reason is delivered to the requester."""
    from datetime import datetime, timezone
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    from capitalguard.infrastructure.db.uow import session_scope
    query = update.callback_query
    admin_id = _upgrade_admin_chat_id()
    if admin_id is None or update.effective_user is None or update.effective_user.id != admin_id:
        await query.answer("هذا القرار لمالك النظام وحده.", show_alert=True)
        return
    parts = (query.data or "").split(":")
    try:
        verdict, request_id = parts[1], int(parts[2])
        reason_key = parts[3] if len(parts) > 3 else None
    except (IndexError, ValueError):
        await query.answer(pf.orphan_button_text().split("\n")[0], show_alert=True)
        return
    if verdict == "no" and reason_key is None:
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton(label, callback_data=f"upgrade:no:{request_id}:{key}")]
             for key, label in (("channel", "لا قناة مرتبطة"), ("activity", "لا نشاط نشر مثبت"),
                                ("info", "معلومات غير مكتملة"))])
        await query.answer()
        await query.edit_message_text(
            "اختر سبب الرفض المسجل؛ سيصل هذا السبب إلى صاحب الطلب كما هو.",
            reply_markup=kb)
        return
    await query.answer()
    # The decision is proven by the committed row below; delivery of its
    # notice is a separate fact, verified only by a send that succeeds.
    # The receipt never claims "notified" on a failed send.
    with session_scope() as session:
        row = session.get(AnalystUpgradeRequest, request_id)
        if row is None or row.status != "pending":
            await query.edit_message_text("هذا الطلب حُسم من قبل أو لم يعد قائماً؛ لم يتغيّر شيء.")
            return
        target = row.telegram_user_id
        account = None
        if verdict == "ok":
            account = UserRepository(session).find_by_telegram_id(target)
            if account is None:
                await query.edit_message_text("⚠️ حساب صاحب الطلب غير موجود؛ بقي الطلب قائماً.")
                return
        row.decided_by_telegram_id = admin_id
        row.decided_at = datetime.now(timezone.utc)
        if verdict == "ok":
            account.user_type = UserType.ANALYST.value
            row.status = "approved"
            decision = "✅ تمت الموافقة والترقية وحُفظ القرار."
        else:
            row.status = "rejected"
            row.decision_reason = UPGRADE_REJECT_REASONS.get(reason_key, UPGRADE_REJECT_REASONS["info"])
            decision = f"❌ رُفض الطلب وحُفظ القرار بسبب مسجل: {row.decision_reason}"
        reason = row.decision_reason
    delivered = False
    if verdict == "ok":
        async def notify_approved(_menu, markup):
            nonlocal delivered
            await context.bot.send_message(chat_id=target, text=UPGRADE_APPROVED_AR, reply_markup=markup)
            delivered = True
        try:
            await role_menu.refresh_display(context.bot, target, dispatch=notify_approved)
        except Exception as exc:
            log.warning("upgrade notice not delivered: error_type=%s", type(exc).__name__)
    else:
        try:
            await context.bot.send_message(
                chat_id=target,
                text=pf.refusal("لم تتم الموافقة على طلب الترقية", reason,
                                "عالج السبب ثم أعد الطلب من /upgrade متى شئت؛ حسابك المتداول يعمل كما هو.",
                                contact="مالك النظام"),
                parse_mode="HTML")
            delivered = True
        except Exception as exc:
            log.warning("upgrade rejection notice not delivered: error_type=%s", type(exc).__name__)
    delivery = ("وأُشعر صاحب الطلب." if delivered else
                "تعذّر إشعار صاحب الطلب الآن؛ القرار محفوظ ولم يُثبت وصول الإشعار.")
    await query.edit_message_text(f"{query.message.text}\n\n{decision} {delivery}")


@uow_transaction
@require_active_user
async def portfolio_webapp_handler(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    # ✅ FIX: Pass explicit boolean for analyst check
    is_analyst = (db_user.user_type == UserType.ANALYST)
    
    kb = get_portfolio_inline_keyboard()
    if kb is None:
        await update.message.reply_html(pf.refusal(
            "لم تُفتح محفظة الويب", "رابط صفحة الويب غير مهيأ في إعدادات النظام الآن.",
            "محفظتك داخل البوت متاحة من /myportfolio."))
        return
    await update.message.reply_text(
        "📱 <b>محفظة الويب</b>\nافتحها بالزر أدناه؛ تظهر صفقاتك ومتابعاتك بعد التحقق من هويتك.",
        reply_markup=kb,
        parse_mode="HTML"
    )

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Role-aware help; the lookup is best-effort so a busy DB never blocks it.
    role = "guest"
    user = role_menu.private_user(update)
    if user is not None:
        try:
            account = role_menu.read_committed_account(user.id)
            menu = role_menu.menu_for(update, account)
            role = "owner" if menu.owner else "analyst" if menu.analyst else "trader" if menu.trader else "guest"
        except Exception as exc:
            log.warning("help role lookup failed: error_type=%s", type(exc).__name__)
    if update.message:
        await update.message.reply_html(
            pf.help_text(role),
            reply_parameters=ReplyParameters(message_id=update.message.message_id, allow_sending_without_reply=True),
        )


async def private_face_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """pf:help / pf:newrec action buttons from /commands."""
    query = update.callback_query
    # Inline navigation to the help / creation-methods screen ends any
    # armed text-input dialogue, like every other inline navigation.
    end_dialogues_for_inline_nav(update, context)
    await query.answer()
    if query.data == "pf:newrec":
        # The button does its real act: it opens the creation methods with
        # working method buttons (same entry as /newrec), never text alone.
        from capitalguard.interfaces.telegram.keyboards import main_creation_keyboard as creation_methods_keyboard
        await context.bot.send_message(chat_id=query.from_user.id, text=pf.CREATION_METHODS_TEXT,
                                       parse_mode="HTML", reply_markup=creation_methods_keyboard())
        return
    role = "guest"
    try:
        menu = role_menu.menu_for(update, role_menu.read_committed_account(query.from_user.id))
        role = "owner" if menu.owner else "analyst" if menu.analyst else "trader" if menu.trader else "guest"
    except Exception as exc:
        log.warning("help role lookup failed: error_type=%s", type(exc).__name__)
    await context.bot.send_message(chat_id=query.from_user.id, text=pf.help_text(role), parse_mode="HTML")


CHANNELS_EMPTY_TEXT = (
    "📭 <b>لا توجد قنوات مرتبطة بحسابك.</b>\n\n"
    "لربط قناة: أضف البوت مسؤولًا فيها بصلاحيتي نشر الرسائل وحذفها. "
    "في محادثتك الخاصة مع البوت، أرسل /link_channel ثم أعد توجيه رسالة من القناة دون إخفاء المصدر."
)


@uow_transaction
@require_active_user
@require_analyst_user
async def channels_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    channels = ChannelRepository(db_session).list_by_analyst(db_user.id, only_active=False)
    if not channels:
        await _reply_with_menu(update, context, CHANNELS_EMPTY_TEXT, account=db_user, baseline_markup=get_main_menu_keyboard(True))
        return
    page = 1
    if getattr(context, "args", None):
        try:
            page = max(1, int(context.args[0]))
        except (TypeError, ValueError):
            page = 1
    # Size-aware stable paging over rendered lines (Telegram 4096).
    from capitalguard.application.services.owner_operations import _pack_lines
    channel_lines = []
    for ch in channels:
        state = "مفعّلة للنشر" if ch.is_active else "غير مفعّلة للنشر — فعّلها من إدارة القنوات أو أعد الربط"
        title = str(ch.title or "")
        channel_lines.append(f"• <b>{_h(title[:100] + ('…' if len(title) > 100 else ''))}</b> — {state}")
    packed = _pack_lines(channel_lines, budget=2600)
    link_pages = len(packed)
    # One shared page model: delivery may need more pages than links.
    try:
        from capitalguard.application.services.owner_operations import analyst_delivery_pages
        delivery_pages = analyst_delivery_pages(db_session, analyst_id=db_user.id)
    except Exception:
        delivery_pages = 1
    pages = max(link_pages, delivery_pages)
    page = min(page, pages)
    link_page = min(page, link_pages)
    lines = [f"<b>📡 قنواتك المرتبطة</b> — صفحة {link_page} من {link_pages}"] + packed[link_page - 1]
    # G: analyst-owner delivery face for his own channels only.
    analyst_text = None
    try:
        from capitalguard.application.services.owner_operations import analyst_delivery_text
        analyst_text = analyst_delivery_text(db_session, analyst_id=db_user.id, page=page)
    except Exception:
        log.warning("analyst delivery face unavailable")
        lines.append("\nتعذّرت قراءة حالة تسليم قنواتك الآن؛ قائمتها أعلاه كما هي.")
    if page < pages:
        lines.append(f"الصفحة التالية: /channels {page + 1}")
    lines.append("\n" + pf.channel_link_word_text())
    combined = "\n".join(lines) + (("\n\n" + analyst_text) if analyst_text else "")
    if len(combined) <= 3900:
        await _reply_with_menu(update, context, combined, account=db_user, baseline_markup=get_main_menu_keyboard(True))
    else:
        await _reply_with_menu(update, context, "\n".join(lines), account=db_user, baseline_markup=get_main_menu_keyboard(True))
        if analyst_text:
            await update.message.reply_html(analyst_text)

def _parse_profile_updates(raw: str) -> dict[str, object]:
    """Parse `key=value | key=value` profile edits without accepting unknown fields."""
    aliases = {
        "الاسم": "public_name", "الوصف": "bio", "السوق": "specialty_market",
        "الأسلوب": "strategy_style", "الظهور": "is_public",
        "name": "public_name",
        "public_name": "public_name",
        "bio": "bio",
        "market": "specialty_market",
        "specialty_market": "specialty_market",
        "style": "strategy_style",
        "strategy_style": "strategy_style",
        "public": "is_public",
        "is_public": "is_public",
    }
    updates: dict[str, object] = {}
    for part in re.split(r"\s*[|;]\s*", raw.strip()):
        if not part:
            continue
        key, separator, value = part.partition("=")
        if not separator:
            key, separator, value = part.partition(":")
        normalized = aliases.get(key.strip().lower())
        if not normalized or not value.strip():
            raise ValueError("استخدم الحقول العربية: الاسم، الوصف، السوق، الأسلوب، الظهور")
        if normalized == "is_public":
            flag = value.strip().lower()
            if flag not in {"yes", "no", "true", "false", "نعم", "لا"}:
                raise ValueError("الظهور يجب أن يكون: نعم أو لا")
            updates[normalized] = flag in {"yes", "true", "نعم"}
        else:
            updates[normalized] = value.strip()
    return updates


@uow_transaction
@require_active_user
@require_analyst_user
async def analyst_profile_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    """View or edit the authenticated analyst's public profile."""
    service = AnalystProfileService()
    try:
        raw = " ".join(context.args or []).strip()
        if raw:
            updates = _parse_profile_updates(raw)
            profile = service.update_profile(db_session, db_user, **updates)
            db_session.commit()
            prefix = "✅ تم تحديث ملف المحلل."
        else:
            profile = service.get_or_create(db_session, db_user)
            db_session.commit()
            prefix = "📋 ملف المحلل الحالي"
        lines = [f"<b>{prefix}</b>"]
        name = profile.public_name or db_user.first_name
        if name:
            lines.append(f"الاسم المعروض: <b>{html.escape(name)}</b>")
        if profile.specialty_market:
            lines.append(f"السوق: {html.escape(profile.specialty_market)}")
        if profile.strategy_style:
            lines.append(f"الأسلوب: {html.escape(profile.strategy_style)}")
        lines.append("الملف ظاهر في اكتشاف المحللين." if profile.is_public
                     else "الملف غير ظاهر في اكتشاف المحللين.")
        if profile.profile_updated_at:
            lines.append(f"آخر تحديث: {pf.aden_time(profile.profile_updated_at)}")
        if profile.bio:
            lines.append(f"الوصف: {html.escape(profile.bio)}")
        lines.append("\nللتعديل افتح صفحة ملفك في الويب من محفظة الويب، أو أرسل الحقول العربية: "
                     "<code>/analyst_profile الاسم: … | الوصف: … | السوق: … | الأسلوب: … | الظهور: نعم</code>")
        await update.message.reply_html("\n".join(lines))
    except ValueError as exc:
        await update.message.reply_html(f"⚠️ {html.escape(_safe_value_error_text(exc, _PROFILE_ERROR_PATTERNS))}")



_EVENTS_REF_RE = re.compile(r"([RT])-([0-9]{1,9})", re.IGNORECASE)
_ARABIC_DIGITS = {ord(c): str(i) for i, c in enumerate("٠١٢٣٤٥٦٧٨٩")}
_ARABIC_DIGITS.update({ord(c): str(i) for i, c in enumerate("۰۱۲۳۴۵۶۷۸۹")})


def _resolve_events_target(session, user, raw):
    """Map what the bot displays (OWNER/R-000013, R-000013, REC-..., TRD-...) or a bare number to the numeric id.
    Lookups are scoped to the caller's own records, so another user's reference resolves to None."""
    from sqlalchemy import select
    from capitalguard.infrastructure.db.models import Recommendation, UserTrade
    token = str(raw or "").strip().lstrip("#").split("/")[-1].translate(_ARABIC_DIGITS)
    if not token or len(token) > 40:
        return None
    is_analyst = user.user_type == UserType.ANALYST
    model, owner_col, seq_col = (Recommendation, Recommendation.analyst_id, Recommendation.analyst_sequence) if is_analyst else (UserTrade, UserTrade.user_id, UserTrade.trader_sequence)
    match = _EVENTS_REF_RE.fullmatch(token)
    if re.fullmatch(r"[0-9]{1,9}", token):
        # A bare number is the public channel sequence printed on the card
        # (#توصية #123), never the internal row id. Scoped to the caller's
        # own records; the same sequence in two of the analyst's channels
        # is ambiguous and refuses rather than guessing.
        if is_analyst:
            from capitalguard.infrastructure.db.models import RecommendationChannelRef
            ids = session.execute(
                select(Recommendation.id).join(
                    RecommendationChannelRef,
                    RecommendationChannelRef.recommendation_id == Recommendation.id)
                .where(Recommendation.analyst_id == user.id,
                       RecommendationChannelRef.channel_sequence == int(token))
                .distinct()).scalars().all()
            return ids[0] if len(ids) == 1 else ("AMBIGUOUS" if ids else None)
        cond = model.id == int(token)  # trader: existing bare row-id form preserved
    elif match:
        if match.group(1).upper() != ("R" if is_analyst else "T"):
            return None
        cond = seq_col == int(match.group(2))
    else:
        cond = model.public_ref == token
    return session.execute(select(model.id).where(owner_col == user.id, cond).order_by(model.id).limit(1)).scalar_one_or_none()

# ✅ RESTORED: Events Command
async def _events_reply(message, text, *, result=False):
    try:
        await message.reply_html(text)
    except Exception:
        set_events_route_stage(EventsRouteStage.REPLY_FAILED)
        raise
    set_events_route_stage(EventsRouteStage.RESULT_ACCEPTED_BY_TELEGRAM if result
                           else EventsRouteStage.STATUS_ACCEPTED_BY_TELEGRAM)


@uow_transaction
@require_active_user
async def events_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    set_events_route_stage(EventsRouteStage.AUTHORIZED_HANDLER_ENTERED)
    if not context.args:
        await _events_reply(update.message, "أرسل رقم التوصية كما يظهر على بطاقتها، مثال: <code>/events 1234</code>، وسأعرض سجل أحداثها.")
        return
    record_id = _resolve_events_target(db_session, db_user, context.args[0])
    if record_id == "AMBIGUOUS":
        await _events_reply(update.message, pf.refusal(
            "لم يُعرض سجل أحداث", "هذا الرقم موجود في أكثر من قناة من قنواتك، فلا أخمّن أيّها تقصد.",
            "افتح التوصية من محفظتك /myportfolio، أو أرسل مرجعها الكامل كما يظهر في سجلها."))
        return
    if record_id is None:
        await _events_reply(update.message, pf.refusal(
            "لم يُعرض سجل أحداث", "لا يوجد سجل بهذا الرقم ضمن سجلاتك أنت.",
            "استخدم رقم التوصية كما يظهر على بطاقتها، أو افتحها من محفظتك /myportfolio."))
        return
    audit_service = get_service(context, "audit_service", AuditService)
    # Display only: the stored qualified public ref, never the row id.
    from capitalguard.infrastructure.db.models import Recommendation, UserTrade
    _ref_model = Recommendation if db_user.user_type == UserType.ANALYST else UserTrade
    try:
        _stored_ref = db_session.query(_ref_model.public_ref).filter(_ref_model.id == record_id).scalar()
    except Exception:
        _stored_ref = None
        try:
            db_session.rollback()  # read-only command: never leave an aborted txn for the audit read
        except Exception as _exc:
            _log_swallowed(log, "commands:events_ref_rollback", _exc, level=logging.DEBUG)
    record_ref = display_ref_or_unavailable(_stored_ref)
    try:
        basis_flags = None
        # Owner-only system events reach only the owner (admin), as in
        # the Web record; an analyst/trader log drops them server-side.
        is_admin = str(db_user.telegram_user_id) == str(
            getattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "") or "")
        if db_user.user_type == UserType.ANALYST:
            chat = getattr(update, "effective_chat", None)
            if getattr(chat, 'type', None) == 'private':
                proof = (len(context.args) == 2 and context.args[1].casefold() == 'proof'
                         and re.fullmatch(r'REC-[0-9A-F]{26}', context.args[0]) is not None
                         and getattr(chat, 'id', None) == db_user.telegram_user_id)
                events, basis_flags = audit_service.get_recommendation_events_with_basis_for_user(
                    record_id, str(db_user.telegram_user_id), session=db_session,
                    is_admin=is_admin,
                    **({'paper_proof': True} if proof else {}),
                )
            else:
                events = audit_service.get_recommendation_events_for_user(record_id, str(db_user.telegram_user_id), session=db_session, is_admin=is_admin)
            title = f"📜 سجل أحداث التوصية · {_h(record_ref)}"
        else:
            events = audit_service.get_user_trade_events_for_user(record_id, str(db_user.telegram_user_id), session=db_session, is_admin=is_admin)
            title = f"📜 سجل أحداث الصفقة · {_h(record_ref)}"
        basis_line = _basis_flags_line(basis_flags) if basis_flags else None
        if not events:
            await _events_reply(update.message, f"{title}\nلا توجد أحداث مسجلة بعد." + (f"\n{basis_line}" if basis_line else ""), result=True)
            return
        lines = [f"<b>{title}</b>"]
        if basis_line:
            lines.append(basis_line)
        for event in events:
            mode = arabic_mode_label((event.get("data") or {}).get("mode") or "SYSTEM")
            clock = _h(event['timestamp'])
            if event.get('event_time_basis'):
                recorded = _h(event.get('recorded_at_utc') or 'غير متاح بدقة UTC')
                if event.get('event_at_utc'):
                    clock = (f"وقت الحدث {_h(event['event_at_utc'])} "
                             f"({_h(event.get('event_time_basis_ar') or '')}) · وقت الحفظ {recorded}")
                else:
                    clock = f"وقت الحدث غير مثبت · وقت الحفظ {recorded}"
            elif event.get('timestamp_basis') == 'PERSISTENCE':
                crossing = event.get('venue_crossing') or {}
                recorded = _h(event.get('recorded_at_utc') or 'غير متاح بدقة UTC')
                if crossing.get('status') == 'OBSERVED':
                    replay = ' (إعادة مرتبة)' if crossing.get('source') == 'ORDERED_REPLAY_AGGTRADE' else ''
                    clock = f"وقت المكان {_h(crossing['observed_at_utc'])}{replay} · وقت الحفظ {recorded}"
                else:
                    clock = f"وقت العبور غير مثبت · وقت الحفظ {recorded}"
            lines.append(f"• <b>{_h(arabic_event_label(event['type']))}</b> · {_h(mode)} · {clock}")
        # Cut on whole lines: slicing the joined string can split a tag or entity and Telegram rejects it.
        # Telegram bounds message text in UTF-16 code units (non-BMP emoji count 2), so measure that,
        # never code points; leave room for the truncation marker.
        marker = "\n… (القائمة مقتطعة)"
        budget = 4000 - _utf16_len(marker)
        # lines[0] is the static title. An event that does not fit (even one huge event) is omitted whole;
        # later shorter events may still fit. Any omission is announced by the marker.
        out = lines[0]
        omitted = False
        for line in lines[1:]:
            if _utf16_len(out) + 1 + _utf16_len(line) > budget:
                omitted = True
                continue
            out += "\n" + line
        if omitted:
            out += marker
        await _events_reply(update.message, out, result=True)
    except ValueError as exc:
        await _events_reply(update.message, f"⚠️ {_h(_safe_value_error_text(exc, _EVENTS_ERROR_PATTERNS))}")
    except Exception as exc:
        log.error("Events command failed (%s)", type(exc).__name__)
        await _events_reply(update.message, "⚠️ تعذر تحميل سجل الأحداث الآن. حاول مرة أخرى بعد لحظات.")

async def _dispatch_events(update, context):
    set_events_route_stage(EventsRouteStage.DISPATCHED)
    return await events_cmd(update, context)


# ✅ IMPLEMENTED: Real CSV Export
def _c_basis_mix_note(basis_mix) -> str:
    """Pure formatter for the C basis mix; basis labels come from a fixed allowlist, anything else
    is HTML-escaped, never raw."""
    labels = {"MEASURED": "قياس", "WEIGHTED_EXITS": "مخارج موزونة", "LEGACY_LAST_EXIT": "سجل قديم",
              "DECLARED": "معلن", "UNKNOWN": "غير معروف"}
    return " · ".join(
        f"{labels.get(str(k), html.escape(str(k)))} {v}" for k, v in sorted((basis_mix or {}).items())
    )


@uow_transaction
@require_active_user
async def find_analysts_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    """Discover public analysts using sample-size-aware, window-aware performance data."""
    args = context.args or []
    window_days = None
    search_tokens = []
    for token in args:
        key, separator, value = token.partition("=")
        if separator and key.strip().lower() in ("days", "أيام", "ايام"):
            try:
                window_days = int(value)
            except ValueError:
                await update.message.reply_html("⚠️ مدة النطاق يجب أن تكون رقم أيام صحيحاً، مثال: <code>/find_analysts أيام=30</code>")
                return
        else:
            search_tokens.append(token)
    if window_days is not None and not 1 <= window_days <= 3650:
        await update.message.reply_html("⚠️ مدة النطاق يجب أن تكون بين يوم واحد و3650 يوماً.")
        return
    search = " ".join(search_tokens).strip() or None
    service = AnalystDiscoveryService(minimum_sample_size=5)
    # Fetch the uncapped candidate set: the C contract ranks every candidate, then the display
    # slices - no legacy cap or legacy order decides who enters the contract ranking.
    records = service.find_analysts(
        db_session,
        search=search,
        include_ineligible=True,
        limit=None,
        window_days=window_days,
    )
    if not records:
        await update.message.reply_html(
            "📭 لا محللين مطابقين حالياً.\n"
            "جرّب بلا بحث، أو بنطاق أوسع، مثال: <code>/find_analysts أيام=90</code>")
        return

    lines = [
        "<b>🔎 اكتشاف المحللين</b>",
        f"<i>النطاق: {f'آخر {window_days} يوماً' if window_days else 'كل السجل'} · العينة الصغيرة لا تُرتَّب بنسبة.</i>",
        "",
    ]
    from capitalguard.application.services.summary_contract import summarize_analyst

    contracts = []
    for record in records:
        contract = summarize_analyst(db_session, record["analyst_id"], window_days=window_days)
        contracts.append((record, contract))
    # Selection and ranking follow the same C contract population, never a legacy engine's:
    # records with a shown ratio first by its value, then by the measured denominator.
    contracts.sort(
        key=lambda pair: (
            pair[1]["outcome"]["measurable"].get("win_rate_pct") is not None,
            pair[1]["outcome"]["measurable"].get("win_rate_pct") or -1,
            pair[1]["outcome"]["measurable"]["count"],
        ),
        reverse=True,
    )
    contracts = contracts[:10]
    for record, contract in contracts:
        measurable = contract["outcome"]["measurable"]
        c_eligibility = contract["eligibility"]
        basis_note = ""  # basis stays in the record/analysis, never on the main card
        if c_eligibility["ratios_shown"] and measurable["win_rate_pct"] is not None:
            ratio_line = f"نسبة الفوز: {measurable['win_rate_pct']}% من {measurable['count']} مغلقة مقاسة{basis_note}"
        else:
            ratio_line = f"لا تُعرض نسبة فوز: المقاسة {measurable['count']} دون الحد المعتمد {c_eligibility['min_sample']}"
        unknown = contract["inputs"]["breakdown"].get("other_unclassified", 0)
        unknown_line = f"⚠️ سجلات غير مصنفة: {unknown}" if unknown else None
        lines.extend([
            f"<b>{_h(record['public_name'])}</b>",
            f"مغلقة مقاسة: {measurable['count']} من {measurable['closed_records']} مغلقة (رابحة {measurable['win']} · خاسرة {measurable['loss']} · متعادلة {measurable['breakeven']})",
            ratio_line,
            f"نشطة: {contract['inputs']['breakdown'].get('active', 0)} · تنتظر التفعيل: {contract['inputs']['breakdown'].get('pending', 0)}",
        ])
        if record.get('specialty_market') or record.get('strategy_style'):
            lines.append(" · ".join(x for x in (
                f"السوق: {html.escape(str(record['specialty_market']))}" if record.get('specialty_market') else "",
                f"الأسلوب: {html.escape(str(record['strategy_style']))}" if record.get('strategy_style') else "") if x))
        if record.get('freshness_days') is not None:
            lines.append(f"آخر نتيجة مغلقة قبل {pf.duration_ar(record['freshness_days'] * 86400)}.")
        lines.extend([*([unknown_line] if unknown_line else []), ""])
    await update.message.reply_html("\n".join(lines))

@uow_transaction
@require_active_user
async def compare_analyst_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    """Compare an analyst's outcomes by channel with optional market/time filters."""
    args = context.args or []
    identity = args[0].strip() if args else ""
    if not identity:
        await update.message.reply_html(
            "أرسل اسم المحلل كما يظهر في الاكتشاف، مثال: <code>/compare_analyst اسم المحلل</code>، "
            "ويمكن تضييق النطاق: <code>أيام=30</code>."
        )
        return
    analyst = UserRepository(db_session).find_analyst_by_identity(identity)
    if analyst is None:
        await update.message.reply_html("❌ لم يتم العثور على محلل بهذا الكود أو المرجع العام.")
        return

    filters: dict[str, str] = {}
    for token in args[1:]:
        key, separator, value = token.partition("=")
        if not separator:
            key, separator, value = token.partition(":")
        if separator and value.strip():
            filters[key.strip().lower()] = value.strip()
    if "أيام" in filters:
        filters["days"] = filters.pop("أيام")
    try:
        window_days = int(filters["days"]) if filters.get("days") else None
        if window_days is not None and not 1 <= window_days <= 3650:
            raise ValueError("days range")
    except ValueError:
        # Static text only: int() errors echo the user's raw token.
        await update.message.reply_html("⚠️ مدة النطاق يجب أن تكون رقم أيام بين 1 و3650.")
        return
    channel_codes = {filters["channel"].strip().upper()} if filters.get("channel") else None
    # Channel selection consumes the ONE Core population definition with the same normalized
    # filters the per-channel summary applies - the interface never redefines the population.
    # One cutoff for the whole comparison: selection and every per-channel summary share it.
    from datetime import datetime, timezone

    from capitalguard.application.services.summary_contract import list_population_channels

    as_of = datetime.now(timezone.utc)
    rows = [
        {"channel_id": c.id, "channel_code": c.channel_code, "channel_title": c.title}
        for c in list_population_channels(
            db_session, analyst.id,
            asset=filters.get("asset"), market=filters.get("market"), window_days=window_days,
            as_of=as_of,
        )
        if channel_codes is None or str(c.channel_code or "").strip().upper() in channel_codes
    ]
    if not rows:
        await update.message.reply_html(
            "📭 لا قنوات مرتبطة بسجلات هذا المحلل بعد.\n"
            "جرّب محللاً آخر من /find_analysts.")
        return

    scope = f"آخر {window_days} يوماً" if window_days else "كل السجل"
    if filters.get('market'):
        scope += f" · السوق {filters['market']}"
    if filters.get('asset'):
        scope += f" · الأصل {filters['asset']}"
    lines = [
        f"<b>📊 مقارنة قنوات {_h(analyst.first_name or 'المحلل')}</b>",
        f"<i>النطاق: {_h(scope)}</i>",
        "<i>المقارنة وصفية وليست توصية استثمارية؛ العينة الصغيرة لا تُرتَّب بنسبة.</i>",
        "",
    ]
    from capitalguard.application.services.summary_contract import summarize_channel

    for row in rows:
        contract = summarize_channel(
            db_session,
            row["channel_id"],
            analyst_id=analyst.id,
            asset=filters.get("asset"),
            market=filters.get("market"),
            window_days=window_days,
            as_of=as_of,
        )
        measurable = contract["outcome"]["measurable"]
        c_eligibility = contract["eligibility"]
        basis_note = ""  # basis stays in the record/analysis, never on the main card
        if c_eligibility["ratios_shown"] and measurable["win_rate_pct"] is not None:
            ratio_line = f"نسبة الفوز: {measurable['win_rate_pct']}% من {measurable['count']} مغلقة مقاسة{basis_note}"
            gate_line = "✅ مؤهلة بالحد المعتمد"
        else:
            ratio_line = f"لا تُعرض نسبة فوز: المقاسة {measurable['count']} دون الحد المعتمد {c_eligibility['min_sample']} للقناة المراقبة"
            gate_line = f"⚠️ عينة دون الحد ({measurable['count']}/{c_eligibility['min_sample']})"
        lines.extend([
            f"<b>{_h(row['channel_title'] or 'قناة بلا عنوان')}</b>",
            f"مغلقة مقاسة: {measurable['count']} من {measurable['closed_records']} مغلقة (رابحة {measurable['win']} · خاسرة {measurable['loss']} · متعادلة {measurable['breakeven']})",
            ratio_line,
            f"المدخلات المصنفة: {contract['inputs']['accounted']} من {contract['inputs']['received']}",
            gate_line,
            *( [f"⚠️ سجلات غير مصنفة: {contract['inputs']['breakdown'].get('other_unclassified', 0)}"] if contract['inputs']['breakdown'].get('other_unclassified', 0) else [] ),
            "",
        ])
    await update.message.reply_html("\n".join(lines))

async def export_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Gate before account/session access, any status message, and output. Never redirect a
    # group request into a DM or use a cached role. The chat must be the actor's own private chat.
    actor = role_menu.private_user(update)
    if actor is None or update.message is None or type(actor.id) is not int or actor.id <= 0:
        return

    from capitalguard.application.services.private_ledger_export import ExportNotAvailable, read_private_ledger_snapshot
    from .private_ledger_csv import export_denominator_caption, ledger_csv

    try:
        snapshot = await asyncio.to_thread(read_private_ledger_snapshot, actor.id)
        if not snapshot['rows']:
            await update.message.reply_text('لا سجلات ضمن نطاق هذا التصدير. المقام صفر.')
            return
        body = ledger_csv(snapshot)
        if len(body) > 8 * 1024 * 1024:
            raise ExportNotAvailable('FILE_TOO_LARGE')
        await context.bot.send_document(
            chat_id=actor.id,
            document=InputFile(body, filename=f"capitalguard-ledger-{snapshot['as_of_utc'][:10]}.csv"),
            caption=f"سجل الأداء الخاص: {snapshot['row_count']} صفًا ضمن النطاق. "
                    f"{export_denominator_caption(snapshot['outcome'])} "
                    'النطاق والمنهج والوحدة داخل الملف. ليس عائد رأس مال.',
        )
    except ExportNotAvailable as exc:
        messages = {
            'ACTOR_NOT_ACTIVE': 'التصدير متاح للحساب النشط فقط.',
            'SCOPE_TOO_LARGE': 'عدد سجلات هذا النطاق يتجاوز حد التصدير الكامل حاليًا. لم نرسل ملفًا ناقصًا.',
            'FILE_TOO_LARGE': 'حجم الملف الكامل يتجاوز حد الإرسال. لم نرسل ملفًا ناقصًا.',
            'INCONSISTENT_SNAPSHOT': 'تعذر مطابقة الأعداد مع صفوف التصدير. أعد المحاولة لاحقًا.',
            'PERFORMANCE_READ_FAILED': 'تعذرت قراءة مقام الأداء من Core. لم نرسل ملفًا ناقصًا.',
        }
        await update.message.reply_text(messages.get(exc.code, 'تعذر إعداد التصدير. أعد المحاولة لاحقًا.'))
    except Exception as exc:
        log.error('Private ledger export failed: error_type=%s', type(exc).__name__)
        await update.message.reply_text('تعذر إعداد التصدير. أعد المحاولة لاحقًا.')


@wraps(_standard_start_cmd)
async def start_cmd(update, context, *args, **kwargs):
    tokens = getattr(context, 'args', None) or ()
    if tokens and tokens[0].startswith('analysis_'):
        return await _open_channel_analysis(update, context, tokens[0] if len(tokens) == 1 else '')
    return await _standard_start_cmd(update, context, *args, **kwargs)


async def _admin_panel_entry(update, context):
    from .admin_commands import admin_panel_cmd
    # Owner entry point: redeliver any upgrade notice that never landed.
    try:
        await deliver_pending_upgrade_notices(context.bot)
    except Exception as exc:
        log.warning("upgrade notice sweep failed: error_type=%s", type(exc).__name__)
    await admin_panel_cmd(update, context)


def register_commands(app: Application):
    register_upgrade_notice_sweeper(app)
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    if settings.TELEGRAM_PRIVACY_NOTICE_ENABLED:
        app.add_handler(CommandHandler("privacy", privacy_cmd))
    app.add_handler(CommandHandler("commands", commands_cmd))
    app.add_handler(CommandHandler("myportfolio", portfolio_command_entry))
    app.add_handler(CommandHandler("mytrades", my_trades_command_entry))
    app.add_handler(CommandHandler("portfolio", portfolio_webapp_handler))
    app.add_handler(CommandHandler("channels", channels_cmd))
    app.add_handler(CommandHandler("events", _dispatch_events))
    app.add_handler(CommandHandler("analyst_profile", analyst_profile_cmd))
    app.add_handler(CommandHandler("find_analysts", find_analysts_cmd))
    app.add_handler(CommandHandler("compare_analyst", compare_analyst_cmd))
    app.add_handler(CommandHandler("export", export_cmd, filters=filters.ChatType.PRIVATE))
    
    app.add_handler(CallbackQueryHandler(verify_subscription_callback, pattern="^verify_sub$"))
    app.add_handler(CommandHandler("upgrade", request_analyst_upgrade))
    app.add_handler(CommandHandler("upgrade_requests", upgrade_requests_cmd))
    app.add_handler(CallbackQueryHandler(upgrade_request_callback, pattern="^upgrade:request$"))
    app.add_handler(CallbackQueryHandler(upgrade_decision_callback, pattern=r"^upgrade:(ok|no):\d+(:[a-z]+)?$"))
    app.add_handler(CallbackQueryHandler(private_face_callback, pattern=r"^pf:(help|newrec)$"))

    app.add_handler(MessageHandler(filters.Regex(r"^📚 دليل الأوامر$"), commands_cmd))
    app.add_handler(MessageHandler(filters.Regex(r"^📂 محفظتي$"), portfolio_command_entry))
    app.add_handler(MessageHandler(filters.Regex(r"^📱 محفظة الويب$"), portfolio_webapp_handler))
    app.add_handler(MessageHandler(filters.Regex(r"^🎓 طلب الترقية إلى محلل$"), request_analyst_upgrade))
    app.add_handler(MessageHandler(filters.Regex(r"^🛠️ لوحة الإدارة$"), _admin_panel_entry))
    # Reply keyboards already on clients keep their old labels until the
    # client refreshes; the old labels stay working aliases, never dead.
    app.add_handler(MessageHandler(filters.Regex(r"^📚 /commands$"), commands_cmd))
    app.add_handler(MessageHandler(filters.Regex(r"^📂 My Portfolio$"), portfolio_command_entry))
    app.add_handler(MessageHandler(filters.Regex(r"^📱 Web Portfolio$"), portfolio_webapp_handler))
    app.add_handler(MessageHandler(filters.Regex(r"^💎 ترقية لمحلل \(Upgrade\)$"), request_analyst_upgrade))
    app.add_handler(MessageHandler(filters.Regex(r"^🛠️ /admin$"), _admin_panel_entry))
#--- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/interfaces/telegram/commands.py ---