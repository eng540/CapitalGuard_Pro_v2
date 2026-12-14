"""Telegram menu presentation. Never use these predicates to authorize an action."""
import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
import logging
import re

from sqlalchemy.ext.asyncio import AsyncConnection
from telegram import BotCommand, BotCommandScopeChat

from capitalguard.config import settings

log = logging.getLogger(__name__)
GROUP_GUIDE = 'افتح المحادثة الخاصة مع البوت، ثم أرسل /commands لعرض الأوامر المتاحة لحسابك.'

# Static, app-owned command inventory; contextual commands never get a new handler.
SAFE = {'start': 'البدء والتحقق', 'help': 'المساعدة'}
PERSONAL = {'myportfolio': 'محفظتي', 'open': 'اختصار المحفظة', 'mytrades': 'صفقاتي',
            'portfolio': 'محفظة الويب', 'log': 'تسجيل صفقة شخصية',
            'events': 'أحداث سجل يخص حسابك', 'export': 'تصدير CSV',
            'portfolio_builder': 'بنّاء المحفظة من التوصيات المحلَّلة'}
COMMON = {'commands': 'دليل الأوامر', 'audit_text': 'قراءة نص خارجي دون حفظ', 'find_analysts': 'اكتشاف المحللين', 'compare_analyst': 'مقارنة المحللين',
          'historical_channels': 'القنوات التاريخية', 'historical_forward_status': 'حالة الدفعة الحالية'}
ANALYST = {'newrec': 'إنشاء توصية', 'rec': 'إدخال سريع', 'editor': 'إدخال نصي', 'pending': 'التوصيات المعلقة',
           'channels': 'قنواتي', 'link_channel': 'ربط قناة', 'unlink_channel': 'فك ربط قناة',
           'analyst_profile': 'ملف المحلل', 'tvdrafts': 'مسودات TradingView بانتظار المراجعة'}
HISTORICAL = {'historical_forward_start': 'فتح دفعة تاريخية', 'historical_forward_one': 'استقبال رسالة واحدة',
              'historical_forward_finish': 'معاينة الدفعة في سياقها', 'historical_forward_cancel': 'إلغاء الدفعة في سياقها'}
ADMIN = {'admin': 'لوحة الإدارة', 'grantaccess': 'منح الوصول', 'revokeaccess': 'سحب الوصول',
         'makeanalyst': 'ترقية إلى محلل', 'grantalpha': 'منح Alpha', 'setplan': 'تعيين خطة', 'planusage': 'استخدام الخطة',
         'backup': 'نسخة احتياطية', 'close_stale_recommendations': 'إغلاق التوصيات بالدليل التاريخي', 'ops_counters': 'عدادات التشغيل', 'active_users': 'الحسابات النشطة',
         'watch_items': 'عناصر المتابعة', 'protection_counts': 'عدادات الحماية', 'db_defaults': 'قيم قاعدة البيانات الافتراضية',
         'verify_gap': 'فحص فجوة', 'verify_sample': 'فحص عينة', 'golden_replay_audit': 'تدقيق الإعادة',
         'golden_replay_mae': 'قياس خطأ الإعادة', 'extracteval': 'تقييم استخراج النص', 'charteval': 'تقييم الرسم',
         'purge_forwarded': 'إدارة سجل التحويل وفق الضوابط القائمة', 'inspect_receipt': 'فحص إيصال'}
OWNER_ACTIVE = {'historical_forward_review': 'مراجعة الدفعة', 'historical_forward_ingest': 'إدخال الأدلة المعتمدة'}
CONTEXTUAL = {'cancel': 'إلغاء الحوار الحالي'}


@dataclass(frozen=True)
class Menu:
    private: bool = False
    active: bool = False
    analyst: bool = False
    owner: bool = False
    trader: bool = False


def private_user(update):
    chat = getattr(update, 'effective_chat', None)
    user = getattr(update, 'effective_user', None)
    if (getattr(chat, 'type', None) == 'private' and user is not None
            and getattr(chat, 'id', None) == user.id):
        return user
    return None


def is_test_menu_update(update):
    user = private_user(update)
    return user is not None and is_test_menu_actor(user.id)


def menu_for_id(telegram_id, account):
    configured = str(getattr(settings, 'TELEGRAM_ADMIN_CHAT_ID', '') or '')
    owner = type(telegram_id) is int and telegram_id > 0 and configured == str(telegram_id)
    active = bool(getattr(account, 'is_active', False))
    role = getattr(account, 'user_type', None)
    role = getattr(role, 'value', role)
    return Menu(True, active, active and role == 'ANALYST', owner, active and role == 'TRADER')


def menu_for(update, account):
    user = private_user(update)
    return menu_for_id(user.id, account) if user else Menu()


def native_commands(menu=Menu()):
    commands = dict(SAFE)
    if menu.private and menu.active:
        for key in ('commands', 'myportfolio', 'portfolio'):
            commands[key] = (COMMON | PERSONAL)[key]
        keys = ('channels', 'newrec', 'pending') if menu.analyst else (('mytrades', 'log', 'find_analysts') if menu.trader else ())
        for key in keys:
            commands[key] = (ANALYST | PERSONAL | COMMON)[key]
    if menu.private and menu.owner:
        commands['admin'] = ADMIN['admin']
    return [BotCommand(key, label) for key, label in commands.items()]


def lines(items):
    return [f'/{key} · {label}' for key, label in items.items()]


def directory(menu):
    if not menu.private:
        return GROUP_GUIDE
    result = ['<b>دليل أوامر CapitalGuard</b>', *lines(SAFE)]
    if menu.active:
        result += ['', '<b>المشترك والشخصي</b>', *lines(COMMON | PERSONAL), 'My Logs · Tracked Signals']
        if menu.analyst:
            result += ['', '<b>Analyst</b>', *lines(ANALYST)]
        elif menu.trader:
            result += ['', '<b>Trader</b>', '/mytrades · صفقاتي', '/log · تسجيل صفقة شخصية']
        if menu.analyst or menu.owner:
            result += ['', '<b>المسار التاريخي</b>', *lines(HISTORICAL)]
    if menu.owner:
        result += ['', '<b>Administration</b>', '/admin · لوحة الإدارة المستقلة']
    return '\n'.join(result)


# Fixed-size locks serialize in-process refreshes of the same target, without retaining user IDs.
_LOCKS = tuple(asyncio.Lock() for _ in range(64))
_MENU_TASKS: set[asyncio.Task] = set()


def _display_order(telegram_id):
    """Common ordering seam. Default remains local; no shared lease is installed."""
    return _LOCKS[telegram_id % len(_LOCKS)]


def is_test_menu_actor(uid):
    """Explicit display scope only, never permission to use a bot command."""
    return type(uid) is int and uid > 0 and (uid == settings.TELEGRAM_ROLE_MENU_TEST_CHAT_ID
                                             or uid in settings.TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS)


async def sync_private_menu(bot, telegram_id, *, language=None, reload_account=None):
    """Best-effort display sync. Never change account state or send a message."""
    if not is_test_menu_actor(telegram_id):
        return False
    if reload_account is None:
        reload_account = read_committed_account
    async with _display_order(telegram_id):
        menu, read_ok = persisted_menu(telegram_id, reload_account)
        return await _set_native(bot, telegram_id, menu, language) and read_ok


def persisted_menu(telegram_id, read=None):
    try:
        return menu_for_id(telegram_id, (read or read_committed_account)(telegram_id)), True
    except Exception as exc:
        log.warning('Menu account read failed: %s', type(exc).__name__)
        return Menu(), False


async def _set_native(bot, telegram_id, menu, language):
    if not is_test_menu_actor(telegram_id):
        return False
    scope = BotCommandScopeChat(telegram_id)
    language = str(language or '').split('-', 1)[0].lower()
    languages = {'ar', 'en'}
    if re.fullmatch('[a-z]{2}', language):
        languages.add(language)
    try:
        await bot.set_my_commands(native_commands(menu), scope=scope)
        for code in sorted(languages):
            if await bot.get_my_commands(scope=scope, language_code=code):
                await bot.set_my_commands(native_commands(menu), scope=scope, language_code=code)
    except Exception as exc:
        log.warning('Menu sync failed: %s', type(exc).__name__)
        return False
    return True


async def _refresh_on_lease(bot, uid, language, notify, dispatch, read_menu):
    from .commands import keyboard_for_menu

    menu, _ = await read_menu(uid)
    await _set_native(bot, uid, menu, language)
    latest, _ = await read_menu(uid)
    if latest != menu:
        await _set_native(bot, uid, latest, language)
        final, _ = await read_menu(uid)
        # Continuous churn: show only safe defaults until the next refresh.
        if final != latest:
            latest = Menu()
            await _set_native(bot, uid, latest, language)
    menu = latest
    markup = keyboard_for_menu(menu)
    if dispatch is not None:
        await dispatch(menu, markup)
    elif notify:
        try:
            await bot.send_message(chat_id=uid, text='تحديث قائمة CapitalGuard.', reply_markup=markup)
        except Exception as exc:
            log.warning('Menu keyboard refresh failed: %s', type(exc).__name__)
    return menu, markup


async def refresh_display(bot, uid, *, language=None, notify=False, dispatch=None):
    """The same committed snapshot drives slash settings and the replacement keyboard."""
    if not is_test_menu_actor(uid):
        menu = persisted_menu(uid)[0] if type(uid) is int and uid > 0 else Menu()
        if dispatch is not None:
            await dispatch(menu, None)
        return menu, None

    async def current(key):
        return persisted_menu(key)

    async with _display_order(uid) as connection:
        if isinstance(connection, AsyncConnection):
            return await refresh_display_on_connection(connection, bot, uid, language=language,
                                                       notify=notify, dispatch=dispatch)
        return await _refresh_on_lease(bot, uid, language, notify, dispatch, current)


async def refresh_display_on_connection(connection, bot, uid, *, language=None, notify=False, dispatch=None):
    """Unwired candidate: caller owns the shared lease and total deadline."""
    from sqlalchemy import select
    from capitalguard.infrastructure.db.models import User

    async def current(key):
        # Same two role/display values as read_committed_account. No checkout
        # and no ORM identity-map refresh; each statement reads on the lease.
        result = await connection.execute(select(User.is_active, User.user_type).where(User.telegram_user_id == key))
        return menu_for_id(key, result.one_or_none()), True

    if not is_test_menu_actor(uid):
        menu, _ = await current(uid)
        if dispatch is not None:
            await dispatch(menu, None)
        return menu, None
    return await _refresh_on_lease(bot, uid, language, notify, dispatch, current)


async def clear_display(bot, uid, *, language=None):
    from telegram import ReplyKeyboardRemove

    if not is_test_menu_actor(uid):
        return
    async with _display_order(uid):
        await _set_native(bot, uid, Menu(), language)
        try:
            await bot.send_message(chat_id=uid, text='تحديث قائمة CapitalGuard.', reply_markup=ReplyKeyboardRemove())
        except Exception as exc:
            log.warning('Menu keyboard removal failed: %s', type(exc).__name__)


_CANCEL_DISPLAY_TIMEOUT_SECONDS = 3.0


async def send_cancellation_reply(update, text):
    """Order the chat keyboard removal, not cancellation or slash command changes."""
    from telegram import ReplyKeyboardRemove

    recipient = private_user(update)
    if recipient is None or not is_test_menu_actor(recipient.id):
        await update.message.reply_text(text, reply_markup=ReplyKeyboardRemove())
        return

    async def reply():
        async with _display_order(recipient.id):
            await update.message.reply_text(text, reply_markup=ReplyKeyboardRemove())

    try:
        await asyncio.wait_for(reply(), timeout=_CANCEL_DISPLAY_TIMEOUT_SECONDS)
    except Exception as exc:
        # Timeout before acquiring the lock or after a submission is ambiguous.
        # The prompt was already cleaned. Never dispatch a second reply here.
        log.warning('Cancellation display not confirmed: %s', type(exc).__name__)


def read_committed_account(telegram_id):
    from capitalguard.infrastructure.db.repository import UserRepository
    from capitalguard.infrastructure.db.uow import independent_read_session

    with independent_read_session() as session:
        row = UserRepository(session).find_by_telegram_id(telegram_id)
        if row is None:
            return None
        return SimpleNamespace(is_active=row.is_active, user_type=row.user_type)


def queue_after_commit(session, bot, target):
    """Schedule a display refresh only when the existing access mutation commits."""
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    if bot is None or not is_test_menu_actor(target) or not isinstance(session, Session):
        return
    state = {'cancelled': False}

    def cancel(_session, transaction):
        if transaction.parent is None:
            state['cancelled'] = True

    def dispatch(_session):
        if not state['cancelled'] and not _session.in_nested_transaction():
            state['cancelled'] = True
            task = asyncio.get_running_loop().create_task(
                refresh_display(bot, target, notify=True)
            )
            _MENU_TASKS.add(task)
            task.add_done_callback(_MENU_TASKS.discard)

    event.listen(session, 'after_commit', dispatch)
    event.listen(session, 'after_soft_rollback', cancel)
