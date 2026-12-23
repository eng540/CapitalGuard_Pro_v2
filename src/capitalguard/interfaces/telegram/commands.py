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
from .handler_flow import EventsRouteStage, set_events_route_stage
from .keyboards import VISUAL_CREATOR_ENTRY_TEXT
from .owner_web_app_menu import configured_web_app_origin
from .auth import require_active_user, require_analyst_user
from .privacy_notice import before_start_storage, privacy_cmd, send_privacy_notice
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
        keyboard.append([KeyboardButton("📂 My Portfolio"), KeyboardButton("/channels")])
    else:
        keyboard.append([KeyboardButton("📂 My Portfolio"), KeyboardButton("📱 Web Portfolio")])
        if test_layout:
            keyboard.append([KeyboardButton("/mytrades"), KeyboardButton("/log")])
        keyboard.append([KeyboardButton("💎 ترقية لمحلل (Upgrade)")])
    keyboard.append([KeyboardButton("📚 /commands"), KeyboardButton("/help")])
    if is_admin and not test_layout:
        keyboard.append([KeyboardButton("🛠️ /admin")])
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
    if not role_menu.is_test_menu_actor(user.id):
        # Every user's authenticated private reply can show their role menu.
        # Keep provider-side command writes limited to existing legacy scope.
        menu = role_menu.menu_for(update, account)
        await dispatch(menu, keyboard_for_menu(menu))
        return
    await role_menu.refresh_display(context.bot, user.id, language=getattr(user, 'language_code', None), dispatch=dispatch)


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
        "📱 Open Web Portfolio", web_app=WebAppInfo(url=f"{base_url}/portfolio"),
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
                        # Snapshot only when this exact card is proven.
                        quote = (_stored_card_snapshot(session, rec.id, -int(card_channel),
                                                       int(card_message))
                                 if card_channel and card_message else None)
                        text = build_channel_analysis_text(rec, observed_quote=quote)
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
                            # Record depth never reads a price at open: it
                            # shows the dated snapshot stored at card edit
                            # time, or declares Price: Unavailable.
                            text = build_channel_analysis_text(
                                rec, observed_quote=_stored_card_snapshot(
                                session, rec.id, grant.source.channel_id,
                                grant.source.message_id))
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
        invite_link = settings.TELEGRAM_CHANNEL_INVITE_LINK or "https://t.me/YourChannel"
        msg = (
            f"👋 Welcome, <b>{_h(user.first_name)}</b>!\n\n"
            "🔒 <b>Access Restricted</b>\n"
            "To use CapitalGuard, you must subscribe to our updates channel.\n"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📢 Join Channel", url=invite_link)],
            [InlineKeyboardButton("🔄 Verify & Start", callback_data="verify_sub")]
        ])
        if (private_user := role_menu.private_user(update)) is not None and role_menu.is_test_menu_actor(private_user.id):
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
            f"✅ <b>تم تفعيل الوصول</b>\n"
            f"👤 الحساب: <b>{_h(user.first_name)}</b>\n"
            f"🔰 الدور: <b>{role_title}</b>\n\n"
            "جاهز لإدارة محفظتك."
        )
        await update.message.reply_html(welcome, reply_markup=get_main_menu_keyboard(is_analyst, is_admin))
        return

    def welcome(menu):
        role_title = 'محلل 🎓' if menu.analyst else 'متداول 💼' if menu.trader else 'غير محدد'
        return (f'✅ <b>تم تفعيل الوصول</b>\n👤 الحساب: <b>{_h(user.first_name)}</b>\n'
                f'🔰 الدور: <b>{role_title}</b>\n\nجاهز لإدارة محفظتك.')
    await _reply_with_menu(update, context, welcome, account=db_user)


@uow_transaction
@require_active_user
async def commands_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    """Discoverable role-based command directory; users do not need to memorize commands."""
    is_analyst = db_user.user_type == UserType.ANALYST
    is_admin = str(db_user.telegram_user_id) == str(getattr(settings, "TELEGRAM_ADMIN_CHAT_ID", ""))
    lines = [
        "<b>📚 دليل أوامر CapitalGuard</b>",
        "",
        "<b>الأوامر العامة</b>",
        "/start — إعادة التشغيل والتحقق",
        "/myportfolio: المحفظة وإدارة العناصر",
        "/mytrades: ملخص صفقاتي الشخصية",
        "/portfolio: فتح محفظة الويب",
        "/export — تصدير CSV",
        "/help — مساعدة مختصرة",
        "/find_analysts — اكتشاف المحللين ومقارنة المؤهلين",
        "/compare_analyst — مقارنة المحلل حسب القناة",
        "أرسل أي رسالة قناة معاد توجيهها هنا — تدقيق تاريخي تلقائي",
        "/historical_channels — عرض قنوات التدقيق التاريخي",
        "/historical_forward_status — حالة الدفعة اليدوية الحالية",
        "/historical_forward_start — مسار مراجعة تاريخية مضبوط",

    ]
    if is_analyst:
        lines.extend([
            "",
            "<b>المحلل</b>",
            "/newrec — إنشاء توصية محلل",
            "/channels — إدارة القنوات",
            "/events — أحداث توصية محددة",
            "/analyst_profile — عرض/تعديل ملف المحلل",
            "/historical_forward_one — استقبال رسالة واحدة مضبوط",
            "/historical_forward_finish — مراجعة تجريبية دون إدخال",
            "/historical_forward_cancel — إلغاء الدفعة دون إدخال بيانات",
        ])
    else:
        lines.extend([
            "",
            "<b>المتداول</b>",
            "/log — تسجيل صفقة شخصية",
            "سجل صفقاتي — صفقات الإدخال المباشر",
            "توصيات أتابعها — توصيات المحللين المتابعة",
            "/events — سجل أحداث صفقة المتداول",
        ])
    if is_admin:
        lines.extend([
            "",
            "<b>الإدارة</b>",
            "/admin — لوحة الإدارة",
            "/grantaccess &lt;user_id&gt;",
            "/revokeaccess &lt;user_id&gt;",
            "/makeanalyst &lt;user_id&gt;",
            "/backup — نسخة احتياطية",
            "إرسال ملف SQL — استرجاع بعد تأكيد مزدوج",
        ])
    from .admin_commands import _is_admin_private_user

    if _is_admin_private_user(update):
        lines.extend([
            "",
            "<b>مراجعة المالك للسجل التاريخي</b>",
            "/historical_forward_review: قرار المالك قبل الإدخال",
            "/historical_forward_ingest: إدخال الأدلة المعتمدة فقط",
        ])
    await update.message.reply_html("\n".join(lines))

@uow_transaction
async def verify_subscription_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, **kwargs):
    query = update.callback_query
    await query.answer("Checking...")
    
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
        
        await query.delete_message()
        async def dispatch(_menu, markup):
            await context.bot.send_message(chat_id=user.id, text='🎉 <b>Verified!</b> Welcome to CapitalGuard.',
                                           parse_mode='HTML', reply_markup=markup if markup is not None else
                                           get_main_menu_keyboard(db_user.user_type == UserType.ANALYST))
        await _dispatch_menu(update, context, db_user, dispatch)
    else:
        if (private_user := role_menu.private_user(update)) is not None and role_menu.is_test_menu_actor(private_user.id):
            await role_menu.clear_display(context.bot, private_user.id, language=getattr(private_user, 'language_code', None))
        await query.edit_message_text(
            text="❌ <b>Verification Failed.</b>\nPlease join the channel first.",
            reply_markup=query.message.reply_markup,
            parse_mode="HTML"
        )

UPGRADE_INFO_AR = (
    "🎓 <b>الترقية إلى محلل</b>\n"
    "حساب المحلل يتيح لك: بث التوصيات إلى قنواتك، إنشاء إشارة بصرياً، وأدوات التحليل المتقدمة.\n"
    "الترقية مجانية وتُراجَع يدوياً من الإدارة.\n\n"
    "اضغط الزر أدناه لإرسال طلبك، وسيصلك الرد هنا."
)
UPGRADE_ALREADY_AR = "🎓 حسابك محلل بالفعل. لا حاجة لطلب ترقية."
UPGRADE_SENT_AR = "📨 تم إرسال طلب الترقية إلى الإدارة. سيصلك إشعار هنا عند القرار."
UPGRADE_WAIT_AR = "⏳ طلبك قيد المراجعة بالفعل. يمكنك إعادة الطلب بعد قليل إن لم يصلك رد."
UPGRADE_NO_ADMIN_AR = "⚠️ تعذّر إرسال الطلب الآن لأن جهة المراجعة غير مهيّأة. حاول لاحقاً."
UPGRADE_APPROVED_AR = "🎉 تمت ترقية حسابك إلى محلل. أرسل /start لتحديث القائمة."
UPGRADE_REJECTED_AR = "ℹ️ لم تتم الموافقة على طلب الترقية حالياً. يمكنك التواصل مع الإدارة لمعرفة السبب."
UPGRADE_COOLDOWN_SECONDS = 600
_UPGRADE_REQUESTS: dict = {}


def _upgrade_admin_chat_id():
    raw = getattr(settings, "TELEGRAM_ADMIN_CHAT_ID", None)
    try:
        return int(str(raw).strip()) if raw not in (None, "") else None
    except ValueError:
        return None


@uow_transaction
@require_active_user
async def request_analyst_upgrade(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    if db_user.user_type == UserType.ANALYST:
        await update.message.reply_html(UPGRADE_ALREADY_AR)
        return
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("📨 إرسال طلب الترقية", callback_data="upgrade:request")]])
    await update.message.reply_html(UPGRADE_INFO_AR, reply_markup=kb)


async def upgrade_request_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """User pressed 'send request': notify the admin chat once per cooldown and tell the user what happened."""
    query = update.callback_query
    user = update.effective_user
    await query.answer()
    admin_id = _upgrade_admin_chat_id()
    if admin_id is None:
        await query.edit_message_text(UPGRADE_NO_ADMIN_AR)
        return
    now = time.monotonic()
    last = _UPGRADE_REQUESTS.get(user.id)
    if last is not None and now - last < UPGRADE_COOLDOWN_SECONDS:
        await query.edit_message_text(UPGRADE_WAIT_AR)
        return
    uname = f"@{user.username}" if getattr(user, "username", None) else "-"
    text = (
        "📥 <b>طلب ترقية إلى محلل</b>\n"
        f"الاسم: {_h(user.first_name)}\n"
        f"المعرّف: <code>{user.id}</code> · {_h(uname)}"
    )
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ موافقة", callback_data=f"upgrade:ok:{user.id}"),
        InlineKeyboardButton("❌ رفض", callback_data=f"upgrade:no:{user.id}"),
    ]])
    try:
        await context.bot.send_message(chat_id=admin_id, text=text, parse_mode="HTML", reply_markup=kb)
    except Exception as exc:
        log.warning("upgrade request not delivered: error_type=%s", type(exc).__name__)
        await query.edit_message_text(UPGRADE_NO_ADMIN_AR)
        return
    _UPGRADE_REQUESTS[user.id] = now
    await query.edit_message_text(UPGRADE_SENT_AR)


async def upgrade_decision_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin pressed approve/reject. Only the configured admin chat can decide."""
    from capitalguard.infrastructure.db.uow import session_scope
    query = update.callback_query
    admin_id = _upgrade_admin_chat_id()
    if admin_id is None or update.effective_user is None or update.effective_user.id != admin_id:
        await query.answer("غير مصرّح", show_alert=True)
        return
    await query.answer()
    try:
        _, verdict, raw_id = (query.data or "").split(":", 2)
        target = int(raw_id)
    except ValueError:
        return
    if verdict == "ok":
        with session_scope() as s:
            u = UserRepository(s).find_by_telegram_id(target)
            if u is None:
                result = "⚠️ المستخدم غير موجود."
            elif u.user_type == UserType.ANALYST:
                result = "ℹ️ المستخدم محلل بالفعل."
            else:
                u.user_type = UserType.ANALYST.value
                result = "✅ تمت الترقية."
        if result.startswith("✅"):
            async def notify_approved(_menu, markup):
                await context.bot.send_message(chat_id=target, text=UPGRADE_APPROVED_AR, reply_markup=markup)
            try:
                if role_menu.is_test_menu_actor(target):
                    await role_menu.refresh_display(context.bot, target, dispatch=notify_approved)
                else:
                    await context.bot.send_message(chat_id=target, text=UPGRADE_APPROVED_AR)
            except Exception as exc:
                log.warning("upgrade notice not delivered: error_type=%s", type(exc).__name__)
    else:
        result = "❌ تم الرفض."
        try:
            await context.bot.send_message(chat_id=target, text=UPGRADE_REJECTED_AR)
        except Exception as exc:
            log.warning("upgrade notice not delivered: error_type=%s", type(exc).__name__)
    _UPGRADE_REQUESTS.pop(target, None)
    await query.edit_message_text(f"{query.message.text}\n\n{result}")

@uow_transaction
@require_active_user
async def portfolio_webapp_handler(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    # ✅ FIX: Pass explicit boolean for analyst check
    is_analyst = (db_user.user_type == UserType.ANALYST)
    
    await update.message.reply_text(
        "👇 <b>Visual Portfolio</b>\nTap below:",
        reply_markup=get_portfolio_inline_keyboard(),
        parse_mode="HTML"
    )

HELP_TEXT = (
    "<b>المساعدة وطريقة إرسال توصية</b>\n"
    "أعد توجيه التوصية من قناتها الأصلية، نصًا أو صورة، للحصول على القراءة والتحليل.\n"
    "ألصق نص توصيتك مباشرة إذا كان حسابك مخوّلاً: تفتح معاينة قابلة للتعديل، ولا يُحفظ أو يُنشر شيء قبل اعتمادك.\n"
    "للقراءة فقط استخدم /audit_text قبل إرسال النص. وإعادة التوجيه تبقى للتدقيق؛ والصورة المباشرة للقراءة فقط.\n\n"
    "مثال نصي:\n"
    "<code>BTCUSDT LONG entry 60000 stop 59500 tp 60500 61000</code>\n"
    "اذكر الأصل والاتجاه والدخول ووقف الخسارة والأهداف.\n"
    "إذا ظهرت رسالة جارٍ المعالجة، لا تعِد الإرسال؛ ستصلك النتيجة عند الانتهاء.\n\n"
    "/start - البداية\n/portfolio - المحفظة\n/export - تصدير CSV\n"
    "للمحللين: /newrec - توصية جديدة، /channels - إدارة القنوات"
)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Static help contains no account data and needs no DB lookup or account transaction. In particular, a busy DB
    # must not make the user wait to learn how to send a signal. Protected commands retain their own authorization.
    if update.message:
        await update.message.reply_html(
            HELP_TEXT,
            reply_parameters=ReplyParameters(message_id=update.message.message_id, allow_sending_without_reply=True),
        )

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
    lines = ["<b>📡 Linked Channels:</b>"]
    for ch in channels:
        lines.append(f"• {_h(ch.title)} ({'Active' if ch.is_active else 'Inactive'})")
    await _reply_with_menu(update, context, "\n".join(lines), account=db_user, baseline_markup=get_main_menu_keyboard(True))

def _parse_profile_updates(raw: str) -> dict[str, object]:
    """Parse `key=value | key=value` profile edits without accepting unknown fields."""
    aliases = {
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
            raise ValueError("استخدم الحقول: name, bio, market, style, public")
        if normalized == "is_public":
            flag = value.strip().lower()
            if flag not in {"yes", "no", "true", "false", "نعم", "لا"}:
                raise ValueError("public يجب أن تكون yes أو no")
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
        updated_at = profile.profile_updated_at.isoformat() if profile.profile_updated_at else "غير متاح"
        lines = [
            f"<b>{prefix}</b>",
            f"الاسم: <code>{html.escape(profile.public_name or db_user.first_name or db_user.analyst_code or '')}</code>",
            f"السوق: <code>{html.escape(profile.specialty_market or 'غير محدد')}</code>",
            f"الأسلوب: <code>{html.escape(profile.strategy_style or 'غير محدد')}</code>",
            f"عام: <code>{'yes' if profile.is_public else 'no'}</code>",
            f"آخر تحديث: <code>{html.escape(updated_at)}</code>",
        ]
        if profile.bio:
            lines.append(f"الوصف: {html.escape(profile.bio)}")
        lines.append("\nالتعديل: <code>/analyst_profile name=... | bio=... | market=... | style=... | public=yes</code>")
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
    token = str(raw or "").strip().split("/")[-1].strip().translate(_ARABIC_DIGITS)
    if not token or len(token) > 40:
        return None
    is_analyst = user.user_type == UserType.ANALYST
    model, owner_col, seq_col = (Recommendation, Recommendation.analyst_id, Recommendation.analyst_sequence) if is_analyst else (UserTrade, UserTrade.user_id, UserTrade.trader_sequence)
    match = _EVENTS_REF_RE.fullmatch(token)
    if re.fullmatch(r"[0-9]{1,9}", token):
        # A bare number is the internal id; it goes through the same owner-scoped query as every other form.
        cond = model.id == int(token)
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
        await _events_reply(update.message, "الاستخدام: <code>/events R-000013</code> (المعرّف كما يظهر في البطاقة، وهو المفضّل). الرقم المجرّد هو المعرّف الداخلي.")
        return
    record_id = _resolve_events_target(db_session, db_user, context.args[0])
    if record_id is None:
        await _events_reply(update.message, "⚠️ لم أجد سجلاً بهذا المعرّف ضمن سجلاتك. استخدم المعرّف كما يظهر في البطاقة (مثل <code>R-000013</code> أو <code>REC-...</code>) أو الرقم.")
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
        if db_user.user_type == UserType.ANALYST:
            chat = getattr(update, "effective_chat", None)
            if getattr(chat, 'type', None) == 'private':
                proof = (len(context.args) == 2 and context.args[1].casefold() == 'proof'
                         and re.fullmatch(r'REC-[0-9A-F]{26}', context.args[0]) is not None
                         and getattr(chat, 'id', None) == db_user.telegram_user_id)
                events, basis_flags = audit_service.get_recommendation_events_with_basis_for_user(
                    record_id, str(db_user.telegram_user_id), session=db_session,
                    **({'paper_proof': True} if proof else {}),
                )
            else:
                events = audit_service.get_recommendation_events_for_user(record_id, str(db_user.telegram_user_id), session=db_session)
            title = f"📜 سجل أحداث التوصية · {_h(record_ref)}"
        else:
            events = audit_service.get_user_trade_events_for_user(record_id, str(db_user.telegram_user_id), session=db_session)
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
            if event.get('timestamp_basis') == 'PERSISTENCE':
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
        if separator and key.strip().lower() == "days":
            try:
                window_days = int(value)
            except ValueError:
                await update.message.reply_html("⚠️ days يجب أن تكون رقمًا صحيحًا.")
                return
        else:
            search_tokens.append(token)
    if window_days is not None and not 1 <= window_days <= 3650:
        await update.message.reply_html("⚠️ days يجب أن تكون بين 1 و3650.")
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
        await update.message.reply_html("📭 لا توجد ملفات محللين مطابقة حاليًا.")
        return

    lines = [
        "<b>🔎 Analyst Discovery</b>",
        f"<i>Window: {window_days or 'all'} days · العينة الصغيرة تظهر كغير مؤهلة.</i>",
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
            f"<b>{_h(record['public_name'])}</b> · <code>{_h(record['analyst_code'])}</code>",
            f"مغلقة مقاسة: {measurable['count']} من {measurable['closed_records']} مغلقة (رابحة {measurable['win']} · خاسرة {measurable['loss']} · متعادلة {measurable['breakeven']})",
            ratio_line,
            f"نشطة: {contract['inputs']['breakdown'].get('active', 0)} · تنتظر: {contract['inputs']['breakdown'].get('pending', 0)}",
            f"Market: {html.escape(str(record.get('specialty_market') or 'غير محدد'))} | Style: {html.escape(str(record.get('strategy_style') or 'غير محدد'))}",
            f"Freshness: {record['freshness_days']:.2f} days" if record.get('freshness_days') is not None else "Freshness: no closed outcome yet",
            *([unknown_line] if unknown_line else []),
            "",
        ])
    await update.message.reply_html("\n".join(lines))

@uow_transaction
@require_active_user
async def compare_analyst_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    """Compare an analyst's outcomes by channel with optional market/time filters."""
    args = context.args or []
    identity = args[0].strip() if args else ""
    if not identity:
        await update.message.reply_html(
            "الاستخدام: <code>/compare_analyst AN-000001 days=30 market=Futures asset=BTCUSDT</code>"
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
    try:
        window_days = int(filters["days"]) if filters.get("days") else None
        if window_days is not None and not 1 <= window_days <= 3650:
            raise ValueError("days range")
    except ValueError:
        # Static text only: int() errors echo the user's raw token.
        await update.message.reply_html("⚠️ days يجب أن تكون رقمًا بين 1 و3650")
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
        await update.message.reply_html("📭 لا توجد قنوات مرتبطة بسجلات هذا المحلل بعد.")
        return

    lines = [
        f"<b>📊 مقارنة قنوات {_h(analyst.analyst_code)}</b>",
        f"<i>النطاق: days={_h(filters.get('days', 'all'))} · market={_h(filters.get('market', 'all'))} · asset={_h(filters.get('asset', 'all'))}</i>",
        "<i>المقارنة وصفية وليست توصية استثمارية؛ لا تُؤهل العينة الصغيرة للترتيب.</i>",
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
            f"<b>{_h(row['channel_code'])}</b> · {_h(row['channel_title'] or 'بدون عنوان')}",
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
    from .private_ledger_csv import ledger_csv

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
                    f"المقام: {snapshot['outcome']['denominator']} صفًا مغلقًا مقاسًا. "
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


def register_commands(app: Application):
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
    app.add_handler(CallbackQueryHandler(upgrade_request_callback, pattern="^upgrade:request$"))
    app.add_handler(CallbackQueryHandler(upgrade_decision_callback, pattern=r"^upgrade:(ok|no):\d+$"))

    app.add_handler(MessageHandler(filters.Regex(r"^📚 /commands$"), commands_cmd))
    app.add_handler(MessageHandler(filters.Regex(r"^📂 My Portfolio$"), portfolio_command_entry))
    app.add_handler(MessageHandler(filters.Regex(r"^📱 Web Portfolio$"), portfolio_webapp_handler))
    app.add_handler(MessageHandler(filters.Regex(r"^💎 ترقية لمحلل \(Upgrade\)$"), request_analyst_upgrade))
#--- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/interfaces/telegram/commands.py ---