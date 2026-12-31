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
COMMON = {'commands': 'دليل الأوامر', 'upgrade': 'طلب الترقية إلى محلل', 'audit_text': 'قراءة نص خارجي دون حفظ', 'find_analysts': 'اكتشاف المحللين', 'compare_analyst': 'مقارنة المحللين',
          'historical_channels': 'القنوات التاريخية', 'historical_forward_status': 'حالة الدفعة الحالية'}
ANALYST = {'newrec': 'إنشاء توصية', 'rec': 'إدخال سريع', 'editor': 'إدخال نصي', 'pending': 'التوصيات المعلقة',
           'channels': 'قنواتي', 'link_channel': 'ربط قناة', 'unlink_channel': 'فك ربط قناة',
           'analyst_profile': 'ملف المحلل', 'tvdrafts': 'مسودات TradingView بانتظار المراجعة'}
HISTORICAL = {'historical_forward_start': 'فتح دفعة تاريخية', 'historical_forward_one': 'استقبال رسالة واحدة',
              'historical_forward_finish': 'معاينة الدفعة في سياقها', 'historical_forward_cancel': 'إلغاء الدفعة في سياقها'}
ADMIN = {'admin': 'لوحة الإدارة', 'upgrade_requests': 'طلبات الترقية المعلقة', 'grantaccess': 'منح الوصول', 'revokeaccess': 'سحب الوصول',
         'makeanalyst': 'ترقية إلى محلل', 'grantalpha': 'منح وصول مبكر', 'ops_status': 'حالة التشغيل والإسقاط', 'owner_record': 'السجل الداخلي الكامل', 'ops_drill': 'تمرين قبول الإنذار التشغيلي', 'setplan': 'تعيين خطة', 'planusage': 'استخدام الخطة',
         'backup': 'نسخة احتياطية', 'close_stale_recommendations': 'إغلاق التوصيات بالدليل التاريخي', 'ops_counters': 'عدادات التشغيل', 'active_users': 'الحسابات النشطة',
         'watch_items': 'عناصر المتابعة', 'protection_counts': 'عدادات الحماية', 'db_defaults': 'قيم قاعدة البيانات الافتراضية',
         'verify_gap': 'فحص فجوة', 'verify_sample': 'فحص عينة', 'golden_replay_audit': 'تدقيق الإعادة',
         'golden_replay_mae': 'قياس خطأ الإعادة', 'extracteval': 'تقييم استخراج النص', 'charteval': 'تقييم الرسم',
         'purge_forwarded': 'إدارة سجل التحويل وفق الضوابط القائمة', 'inspect_receipt': 'فحص إيصال',
         'outbox_uncertain': 'الإرسالات غير المؤكدة المختومة', 'outbox_reconcile': 'مطابقة الإرسالات غير المؤكدة من القناة',
         'outbox_settle': 'تسوية الإرسالات غير المؤكدة يدوياً بقرار المالك'}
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


def _role_items(menu):
    """The one inventory behind both the native Telegram menu and /commands.

    Returns ordered (heading, items) sections available to this role only:
    restricted commands are hidden from those they do not serve, and owner
    operations live in their own separated section."""
    if not menu.private:
        return []
    sections = [("البدء والمساعدة", dict(SAFE))]
    if menu.active and (menu.analyst or menu.trader):
        # Approved contract (same as the per-role help and the reply
        # keyboard): /log records a personal trade, so it is advertised
        # to a trader or to the owner (owner-analyst included), never to
        # a non-owner analyst. The rest of PERSONAL stays common.
        personal = dict(PERSONAL)
        if not (menu.trader or menu.owner):
            personal.pop('log', None)
        sections.append(("المشترك والشخصي", dict(COMMON | personal)))
        if menu.analyst:
            sections.append(("المحلل", dict(ANALYST)))
        elif menu.trader:
            sections.append(("المتداول", {k: (PERSONAL | COMMON)[k]
                                           for k in ("mytrades", "log", "find_analysts", "compare_analyst")}))
        if menu.analyst or menu.owner:
            sections.append(("المسار التاريخي", dict(HISTORICAL)))
    if menu.owner:
        sections.append(("إدارة المالك", {"admin": ADMIN["admin"]}))
        if menu.active:
            sections.append(("أوامر تشغيل المالك (منفصلة عن أوامر المستخدم)",
                             {k: v for k, v in ADMIN.items() if k != "admin"} | dict(OWNER_ACTIVE)))
    return sections


def native_commands(menu=Menu()):
    """Telegram's native command list for this role, Arabic descriptions."""
    commands = {}
    for _heading, items in _role_items(menu):
        commands.update(items)
    if not commands:
        commands = dict(SAFE)
    return [BotCommand(key, label) for key, label in commands.items()]


def lines(items):
    return [f'/{key} · {label}' for key, label in items.items()]


def directory(menu):
    if not menu.private:
        return GROUP_GUIDE
    result = ['<b>دليل أوامر CapitalGuard</b>',
              'الأوامر المتاحة لحسابك فعلاً، وهي نفسها قائمة أوامر تيليجرام لديك.']
    for heading, items in _role_items(menu):
        # Owner evidence-ingest stays in the native owner list only; the
        # user directory never advertises it.
        shown = {k: v for k, v in items.items() if k != 'historical_forward_ingest'}
        if shown:
            result += ['', f'<b>{heading}</b>', *lines(shown)]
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
    """Best-effort display sync for every private user, by role.

    Never change account state or send a message."""
    if type(telegram_id) is not int or telegram_id <= 0:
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


def _bot_id(bot):
    bot_id = bot.id  # PTB resolves this from the initialized bot, not from config or a token string.
    if type(bot_id) is not int or bot_id <= 0:
        raise ValueError('Missing initialized bot identity')
    return bot_id


def _record_scope(bot_id, chat_id, language):
    from capitalguard.infrastructure.db.models import RoleMenuScope
    from capitalguard.infrastructure.db.uow import independent_write_session

    with independent_write_session() as session:
        dialect = session.get_bind().dialect.name
        if dialect == 'sqlite':
            from sqlalchemy.dialects.sqlite import insert
        elif dialect == 'postgresql':
            from sqlalchemy.dialects.postgresql import insert
        else:
            raise RuntimeError('Unsupported role-menu scope store')
        session.execute(insert(RoleMenuScope).values(bot_id=bot_id, chat_id=chat_id, language=language)
                        .on_conflict_do_nothing(index_elements=['bot_id', 'chat_id', 'language']))


def _stored_scopes(bot_id):
    from sqlalchemy import select
    from capitalguard.infrastructure.db.models import RoleMenuScope
    from capitalguard.infrastructure.db.uow import independent_read_session

    with independent_read_session() as session:
        return session.execute(select(RoleMenuScope.chat_id, RoleMenuScope.language)
                               .where(RoleMenuScope.bot_id == bot_id)
                               .order_by(RoleMenuScope.chat_id, RoleMenuScope.language)).all()


def _forget_scope(bot_id, chat_id, language):
    from sqlalchemy import delete
    from capitalguard.infrastructure.db.models import RoleMenuScope
    from capitalguard.infrastructure.db.uow import independent_write_session

    with independent_write_session() as session:
        session.execute(delete(RoleMenuScope).where(RoleMenuScope.bot_id == bot_id,
                                                     RoleMenuScope.chat_id == chat_id,
                                                     RoleMenuScope.language == language))


async def _write_scope(bot, chat_id, scope, commands, language=''):
    # Every written scope is journaled durably BEFORE the provider write can
    # land, so a later cleanup/reconcile never loses track of it.
    # The original single test ID keeps its legacy lifecycle; every other
    # (now generalized) scope is journaled durably BEFORE the provider
    # write can land, and a journal failure prevents the write.
    additional = chat_id != settings.TELEGRAM_ROLE_MENU_TEST_CHAT_ID
    if additional:
        await asyncio.to_thread(_record_scope, _bot_id(bot), chat_id, language)
    ack = await bot.set_my_commands(commands, scope=scope, **({'language_code': language} if language else {}))
    return ack is True if additional else True


async def reconcile_removed_test_scopes(bot):
    """Restore fallback commands for removed IDs, using only this bot's write journal."""
    try:
        bot_id = _bot_id(bot)
        scopes = await asyncio.to_thread(_stored_scopes, bot_id)
    except Exception as exc:
        log.warning('Role menu scope journal unavailable: error_type=%s', type(exc).__name__)
        return

    # Role menus are generalized to every private user (package D): a
    # journaled scope is a live role menu, not a removed test scope, so it
    # is never deleted here. The journal remains the durable record of
    # written scopes; the test-cohort predicate is retained for legacy
    # callers only.
    restored = failed = 0
    for chat_id, language in scopes:
        continue
        async with _display_order(chat_id):
            try:
                ack = await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id),
                                                    **({'language_code': language} if language else {}))
                if ack is not True:
                    failed += 1
                    continue
                await asyncio.to_thread(_forget_scope, bot_id, chat_id, language)
                restored += 1
            except Exception as exc:
                # Provider may have done the work despite an ambiguous reply. Retrying
                # scoped deletion is safe; don't lose the durable obligation.
                log.warning('Role menu scope cleanup failed: error_type=%s', type(exc).__name__)
                failed += 1
    if failed:
        log.warning('Role menu scope cleanup incomplete: restored=%d pending=%d', restored, failed)
    elif restored:
        log.info('Role menu scope cleanup: restored=%d', restored)


async def _reconcile_test_menu_job(context):
    await reconcile_removed_test_scopes(context.bot)


def register_test_menu_cleanup(application):
    """Use the existing PTB lifecycle, even with an empty configured list."""
    jq = application.job_queue
    if jq is None:
        raise RuntimeError('Role menu scope cleanup requires the Telegram job queue')
    jq.run_repeating(_reconcile_test_menu_job, interval=60, first=1,
                     name='role-menu-test-scope-cleanup',
                     job_kwargs={'max_instances': 1, 'coalesce': True, 'misfire_grace_time': 60})


async def _set_native(bot, telegram_id, menu, language):
    if type(telegram_id) is not int or telegram_id <= 0:
        return False
    scope = BotCommandScopeChat(telegram_id)
    language = str(language or '').split('-', 1)[0].lower()
    languages = {'ar', 'en'}
    if re.fullmatch('[a-z]{2}', language):
        languages.add(language)
    try:
        commands = native_commands(menu)
        if not await _write_scope(bot, telegram_id, scope, commands):
            return False
        for code in sorted(languages):
            if await bot.get_my_commands(scope=scope, language_code=code):
                if not await _write_scope(bot, telegram_id, scope, commands, code):
                    return False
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
    """The same committed snapshot drives slash settings and the replacement keyboard,
    for every private user by role."""
    if type(uid) is not int or uid <= 0:
        if dispatch is not None:
            await dispatch(Menu(), None)
        return Menu(), None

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

    if type(uid) is not int or uid <= 0:
        if dispatch is not None:
            await dispatch(Menu(), None)
        return Menu(), None
    return await _refresh_on_lease(bot, uid, language, notify, dispatch, current)


async def clear_display(bot, uid, *, language=None):
    from telegram import ReplyKeyboardRemove

    if type(uid) is not int or uid <= 0:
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
    if recipient is None:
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

    if bot is None or type(target) is not int or target <= 0 or not isinstance(session, Session):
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
