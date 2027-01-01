#--- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/interfaces/telegram/admin_commands.py ---
# File: src/capitalguard/interfaces/telegram/admin_commands.py
# Version: v26.0.0-SECURE
#
# ✅ THE FIX (BUG-R1 — CRITICAL SECURITY):
#   handle_restore_document كان يُنفِّذ الاسترجاع فوراً بدون تأكيد.
#   الإصلاح: نظام تأكيد مزدوج بـ InlineKeyboard:
#     1. المدير يرسل ملف .sql
#     2. البوت يعرض تحذيراً مع زرَّي "تأكيد" و"إلغاء"
#     3. الاسترجاع يُنفَّذ فقط عند الضغط على "تأكيد"
#
# ✅ THE FIX (BUG-R3):
#   الاسترجاع كان يعمل بينما الخدمات نشطة → race condition خطير.
#   الإصلاح: رسالة تحذير صريحة + توثيق المخاطر.
#   (إيقاف الخدمات قبل الاسترجاع هو مسؤولية المشرف — توثيق في الرسالة)
#
# ✅ THE FIX (BUG-B6 في cmd_backup):
#   open() blocking داخل async — استُبدل بـ BackupService.send_backup_to_telegram()
#
# Reviewed-by: Guardian Protocol v1 — 2026-03-15

import html
import logging
import os
import re
import uuid

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    ContextTypes,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
)

from capitalguard.infrastructure.db.uow import uow_transaction
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.infrastructure.db.models import UserType
from capitalguard.application.services.entitlement_service import EntitlementService
from capitalguard.infrastructure.db.backup_service import BackupError, BackupService, RestoreOutcomeUnknown
from capitalguard.config import settings
from . import role_menu
from . import private_face as pf

log = logging.getLogger(__name__)

ADMIN_USERNAMES = [  # legacy, no longer used for access (usernames can change hands); kept so the env var is not an error
    u.strip()
    for u in (os.getenv("ADMIN_USERNAMES") or "").split(",")
    if u.strip()
]


class _AdminUserIdFilter(filters.MessageFilter):
    """Admin by NUMERIC user id (TELEGRAM_ADMIN_CHAT_ID), read at call time. Fails closed: an unset or
    non-matching id never passes. A stock filters.User(user_id=[]) would match everyone, so it is not used."""

    def filter(self, message) -> bool:
        user = getattr(message, "from_user", None)
        return user is not None and _is_admin(user.id)


admin_filter = _AdminUserIdFilter() & filters.ChatType.PRIVATE

# Callback data constants
_CB_CONFIRM_RESTORE = "admin:confirm_restore"
_CB_CANCEL_RESTORE  = "admin:cancel_restore"


# ─────────────────────────────────────────────────────────────────
# Discoverable administration panel
# ─────────────────────────────────────────────────────────────────

async def admin_panel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the complete administrator command surface in one place."""
    if not _is_admin(update.effective_chat.id):
        if getattr(update.effective_chat, "type", None) == "private" and update.message:
            await update.message.reply_html(pf.admin_only_refusal())
        return
    text = (
        "<b>🛠️ لوحة إدارة CapitalGuard</b>\n\n"
        "<b>المستخدمون والأدوار</b>\n"
        "<code>/grantaccess &lt;telegram_user_id&gt;</code> — منح الوصول\n"
        "<code>/revokeaccess &lt;telegram_user_id&gt;</code> — سحب الوصول\n"
        "<code>/makeanalyst &lt;telegram_user_id&gt;</code> — ترقية إلى محلل\n"
        "<code>/upgrade_requests</code> — طلبات الترقية المعلقة وقرارها\n"
        "<code>/grantalpha &lt;telegram_user_id&gt; &lt;المزايا&gt;</code> — منح وصول مبكر مجاني\n"
        "<code>/setplan &lt;telegram_user_id&gt; &lt;الخطة&gt; [الأيام]</code> — تعيين خطة (بدون دفع)\n"
        "<code>/planusage &lt;telegram_user_id&gt;</code> — عرض الخطة والاستخدام\n\n"
        "<b>الاستقبال التاريخي</b>\n"
        "أعد توجيه أي منشور قناة إلى الخاص — اكتشاف وتدقيق تلقائي\n"
        "<code>/historical_forward_start &lt;channel_code&gt;</code> — فتح دفعة إعادة توجيه\n"
        "<code>/historical_forward_one &lt;channel_code&gt;</code> — استقبال رسالة واحدة\n"
        "<code>/historical_channels</code> — عرض أكواد القنوات ومعرّفات Telegram\n"
        "<code>/historical_forward_status</code> — عرض حالة الدفعة الحالية\n"
        "<code>/historical_forward_finish</code> — معاينة الدفعة قبل الإدخال\n"
        "<code>/historical_forward_review BATCH approve|reject</code> — قرار المالك قبل الإدخال\n"
        "<code>/historical_forward_ingest BATCH</code> — إدخال الأدلة بعد الاعتماد\n"
        "<code>/historical_forward_cancel</code> — إلغاء الدفعة دون إدخال\n\n"
        "<b>التشغيل</b>\n"
        "<code>/ops_status</code> — حالة إسقاط كل قناة وعدد تعايش الإحالات وقياس المزود\n"
        "<code>/owner_record</code> — السجل الداخلي الكامل (أحداث ونصوص محذوفة ومحاولات فاشلة وعبث بسياقه)\n"
        "<code>/ops_drill</code> — تمرين قبول الإنذار التشغيلي (حقن فشل مصمم قابل للعكس)\n"
        "<code>/outbox_uncertain</code> — الإرسالات غير المؤكدة المختومة\n"
        "<code>/outbox_reconcile</code> — مطابقتها من القناة الفعلية\n"
        "<code>/outbox_settle</code> — تسويتها يدوياً بقرار المالك\n"
        "<code>/backup</code> — إنشاء وإرسال نسخة احتياطية\n"
        "إرسال ملف <code>.sql</code> أو <code>.sql.gz</code> — بدء الاسترجاع بعد تأكيد مزدوج\n\n"
        "<b>السلامة</b>\n"
        "الاسترجاع لا يبدأ قبل زر التأكيد، ويجب إيقاف الخدمات قبل استرجاع قاعدة الإنتاج.\n\n"
        "<b>التدقيق</b>\n"
        "راجع سجلات النشر والصحة والمقاييس بعد أي عملية حساسة."
    )
    # G: pending trader upgrade requests stay visible until decided;
    # rejection requires a recorded reason that reaches the requester.
    try:
        from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
        from capitalguard.infrastructure.db.uow import session_scope as _scope
        with _scope() as _s:
            _pending_count = (_s.query(AnalystUpgradeRequest)
                              .filter(AnalystUpgradeRequest.status == "pending").count())
        if _pending_count:
            text += (f"\n\n<b>طلبات ترقية معلقة: {_pending_count}</b>\n"
                     "كل طلب باسمه وزرّي قراره في /upgrade_requests — "
                     "يبقى حتى قرارك بالموافقة أو الرفض بسبب مسجل يصل صاحبه.")
        else:
            text += "\n\n<b>طلبات ترقية معلقة:</b> لا طلبات معلقة."
    except Exception as exc:
        log.warning("pending upgrade read failed: %s", type(exc).__name__)
        text += ("\n\n<b>طلبات ترقية معلقة:</b> تعذّرت قراءتها الآن — "
                 "هذا ليس إثباتاً لعدم وجودها؛ راجع /upgrade_requests.")
    if not role_menu.is_test_menu_update(update):
        await update.message.reply_html(text)
        return
    # The existing registered numeric/private guard remains the authorization boundary.
    menu = role_menu.menu_for(update, None)
    if menu.owner:
        try:
            account = role_menu.read_committed_account(update.effective_user.id)
            menu = role_menu.menu_for(update, account)
        except Exception as exc:
            log.warning('Owner menu read failed: %s', type(exc).__name__)
        if not menu.active:
            text = '\n'.join(line for line in text.splitlines() if 'historical_' not in line and 'أي Forward' not in line)
        elif menu.analyst:
            text += '\n\n<b>دور الحساب: محلل</b>\n' + '\n'.join(role_menu.lines(role_menu.ANALYST))
        elif menu.trader:
            text += '\n\n<b>دور الحساب: متداول</b>\n' + '\n'.join(role_menu.lines(role_menu.PERSONAL))
    operations = {key: text for key, text in role_menu.ADMIN.items() if key not in {
        "admin", "grantaccess", "revokeaccess", "makeanalyst", "grantalpha", "setplan", "planusage", "backup"
    }}
    text += '\n\n<b>أدوات التشغيل</b>\n' + '\n'.join(role_menu.lines(operations))
    await update.message.reply_html(text)

# ─────────────────────────────────────────────────────────────────
# Existing admin commands (unchanged)
# ─────────────────────────────────────────────────────────────────

@uow_transaction
async def grant_access_cmd(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    db_session,
    db_user=None,
    **kwargs,
):
    """Admin Command: منح مستخدم حق الوصول."""
    if not _is_admin_private_user(update):
        return
    if not context.args:
        await update.message.reply_text("الاستخدام: /grantaccess ثم معرّف المستخدم")
        return
    try:
        target_user_id = int(context.args[0])
        user_repo = UserRepository(db_session)
        target_user = user_repo.find_by_telegram_id(target_user_id)
        if not target_user:
            await update.message.reply_text("المستخدم غير موجود في قاعدة البيانات؛ لم يتغيّر شيء.")
            return
        if target_user.is_active:
            await update.message.reply_text("حساب المستخدم مفعّل أصلاً؛ لم يتغيّر شيء.")
            return
        target_user.is_active = True
        role_menu.queue_after_commit(db_session, getattr(context, "bot", None), target_user_id)
        await update.message.reply_text("✅ مُنح الوصول وفُعّل الحساب.")
        log.info(f"Admin granted access to {target_user_id}.")
    except (ValueError, IndexError):
        await update.message.reply_text("معرّف المستخدم غير صالح؛ لم يتغيّر شيء.")
    except Exception as e:
        log.error("grant_access_cmd failed (%s)", type(e).__name__)
        await update.message.reply_text("حدث خطأ؛ لم يُجزم بإتمام العملية. تحقّق من حالة الحساب قبل التكرار.")


@uow_transaction
async def make_analyst_cmd(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    db_session,
    db_user=None,
    **kwargs,
):
    """Admin Command: ترقية مستخدم إلى محلل."""
    if not _is_admin_private_user(update):
        return
    if not context.args:
        await update.message.reply_text("الاستخدام: /makeanalyst ثم معرّف المستخدم")
        return
    try:
        target_user_id = int(context.args[0])
        user_repo = UserRepository(db_session)
        target_user = user_repo.find_by_telegram_id(target_user_id)
        if not target_user:
            await update.message.reply_text("المستخدم غير موجود في قاعدة البيانات؛ لم يتغيّر شيء.")
            return
        if target_user.user_type == UserType.ANALYST:
            await update.message.reply_text("المستخدم محلل أصلاً؛ لم يتغيّر شيء.")
            return
        target_user.user_type = UserType.ANALYST.value
        role_menu.queue_after_commit(db_session, getattr(context, "bot", None), target_user_id)
        await update.message.reply_text("✅ رُقّي المستخدم إلى محلل.")
        log.info(f"Admin promoted {target_user_id} to Analyst.")
    except (ValueError, IndexError):
        await update.message.reply_text("معرّف المستخدم غير صالح؛ لم يتغيّر شيء.")
    except Exception as e:
        log.error("make_analyst_cmd failed (%s)", type(e).__name__)
        await update.message.reply_text("حدث خطأ؛ لم يُجزم بإتمام العملية. تحقّق من حالة الحساب قبل التكرار.")


@uow_transaction
async def revoke_access_cmd(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    db_session,
    db_user=None,
    **kwargs,
):
    """Admin Command: سحب حق الوصول."""
    if not _is_admin_private_user(update):
        return
    if not context.args:
        await update.message.reply_text("الاستخدام: /revokeaccess ثم معرّف المستخدم")
        return
    try:
        target_user_id = int(context.args[0])
        user_repo = UserRepository(db_session)
        target_user = user_repo.find_by_telegram_id(target_user_id)
        if not target_user:
            await update.message.reply_text("المستخدم غير موجود في قاعدة البيانات؛ لم يتغيّر شيء.")
            return
        if not target_user.is_active:
            await update.message.reply_text("حساب المستخدم غير مفعّل أصلاً؛ لم يتغيّر شيء.")
            return
        target_user.is_active = False
        role_menu.queue_after_commit(db_session, getattr(context, "bot", None), target_user_id)
        await update.message.reply_text("✅ سُحب الوصول وأُوقف تفعيل الحساب.")
        log.info(f"Admin revoked access for {target_user_id}.")
    except (ValueError, IndexError):
        await update.message.reply_text("معرّف المستخدم غير صالح؛ لم يتغيّر شيء.")
    except Exception as e:
        log.error("revoke_access_cmd failed (%s)", type(e).__name__)
        await update.message.reply_text("حدث خطأ؛ لم يُجزم بإتمام العملية. تحقّق من حالة الحساب قبل التكرار.")


@uow_transaction
async def grant_alpha_cmd(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    db_session,
    db_user=None,
    **kwargs,
):
    """Grant zero-cost Alpha features; never charges and remains idempotent."""
    if not _is_admin(update.effective_chat.id):
        return
    if len(context.args or []) < 2:
        await update.message.reply_text("الاستخدام: /grantalpha ثم معرّف المستخدم ثم المزايا مفصولة بفواصل")
        return
    try:
        target_telegram_id = int(context.args[0])
        features = [feature for feature in context.args[1].split(",") if feature.strip()]
        custom_key = next(
            (token.split("=", 1)[1].strip() for token in context.args[2:] if token.startswith("key=")),
            None,
        )
        target = UserRepository(db_session).find_by_telegram_id(target_telegram_id)
        if target is None:
            await update.message.reply_text("❌ المستخدم غير موجود في قاعدة البيانات.")
            return
        actor = UserRepository(db_session).find_by_telegram_id(update.effective_user.id)
        key = custom_key or f"alpha:{target_telegram_id}:{','.join(sorted(features)).upper()}"
        grants = EntitlementService(billing_enabled=False).grant_alpha(
            db_session,
            target.id,
            features,
            idempotency_key=key,
            actor_user_id=actor.id if actor else None,
            metadata={"channel": "telegram_admin", "target_telegram_id": target_telegram_id},
        )
        await update.message.reply_text(
            f"✅ سُجّل منح Alpha بلا تكلفة. المزايا: {', '.join(grant.feature_code for grant in grants)}"
        )
    except (ValueError, IndexError) as exc:
        log.warning("grant_alpha_cmd invalid input (%s)", type(exc).__name__)
        await update.message.reply_text("⚠️ منح Alpha غير صالح؛ راجع المعرّف والمزايا. لم يُسجّل شيء.")
    except Exception as exc:
        log.error("grant_alpha_cmd failed (%s)", type(exc).__name__)
        await update.message.reply_text("❌ تعذر تسجيل منح Alpha. لم يتم تحصيل أي مبلغ.")


@uow_transaction
async def set_plan_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user=None, **kwargs):
    """Admin: /setplan <telegram_user_id> <FREE|PRO|ANALYST> [days]. ADMIN_GRANT only, no payment, zero cost.
    Idempotent per Telegram message, so a retried update never writes twice."""
    if not _is_admin_private_user(update):
        return
    args = list(context.args or [])
    if len(args) not in (2, 3):
        await update.message.reply_text("الاستخدام: /setplan ثم معرّف المستخدم ثم الخطة ثم الأيام اختياراً")
        return
    try:
        target_tid = int(args[0])
        days = int(args[2]) if len(args) == 3 else None
        repo = UserRepository(db_session)
        target = repo.find_by_telegram_id(target_tid)
        if target is None:
            await update.message.reply_text("المستخدم غير موجود في قاعدة البيانات؛ لم يتغيّر شيء.")
            return
        actor = repo.find_by_telegram_id(update.effective_user.id)
        key = f"admin-setplan:{update.effective_chat.id}:{update.message.message_id}"
        row, created = EntitlementService(billing_enabled=False).assign_plan(
            db_session, target.id, args[1], actor_user_id=actor.id if actor else None, idempotency_key=key, days=days)
        until = pf.aden_time(row.ends_at) if row.ends_at else "بلا تاريخ انتهاء"
        verb = "عُيّنت" if created else "مسجلة من قبل"
        await update.message.reply_text(f"✅ الخطة {row.plan_code} {verb} للمستخدم (حتى {until}). بلا تحصيل.")
        log.info("Admin plan assignment: user=%s plan=%s created=%s", target_tid, row.plan_code, created)
    except ValueError as exc:
        log.warning("set_plan_cmd invalid input (%s)", type(exc).__name__)
        await update.message.reply_text("⚠️ مدخلات غير صالحة؛ راجع المعرّف واسم الخطة (FREE أو PRO أو ANALYST) والأيام. لم يُسجّل شيء.")
    except Exception as exc:
        log.error("set_plan_cmd failed (%s)", type(exc).__name__)
        await update.message.reply_text("❌ تعذّر تسجيل الخطة؛ لم يُجزم بحفظها. تحقّق قبل التكرار.")


@uow_transaction
async def plan_usage_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user=None, **kwargs):
    """Admin: /planusage <telegram_user_id>. Read-only."""
    if not _is_admin_private_user(update):
        return
    if len(context.args or []) != 1:
        await update.message.reply_text("الاستخدام: /planusage ثم معرّف المستخدم")
        return
    try:
        target_tid = int(context.args[0])
        target = UserRepository(db_session).find_by_telegram_id(target_tid)
        if target is None:
            await update.message.reply_text("المستخدم غير موجود في قاعدة البيانات؛ لم يتغيّر شيء.")
            return
        summary = EntitlementService(billing_enabled=False).usage_summary(db_session, target.id)
        lines = [f"الخطة: {summary['plan']}",
                 f"تتصفّر العدادات اليومية {pf.aden_time(summary['resets_at'])}."]
        for key, m in summary["meters"].items():
            limit = "بلا حد" if m["configured"] and m["limit"] is None else ("غير مهيأ" if not m["configured"] else m["limit"])
            used = "غير مقاس" if m["used"] is None else m["used"]
            label = {"ACTIVE_TRACKED_RECS": "التوصيات المتعقبة النشطة",
                     "CHANNELS": "القنوات",
                     "HISTORICAL_FORWARDS_PER_DAY": "إعادة التوجيه التاريخية يومياً"}.get(key, "عدّاد الخطة")
            lines.append(f"{label}: المستعمل {used} من الحد {limit}")
        lines.append("تطبيق الحدود: مفعّل، والرفض عند بلوغ الحد يعلن تصفيره بتوقيت عدن وبديله المتاح."
                     if getattr(settings, 'PLAN_LIMITS_ENFORCED', False)
                     else "تطبيق الحدود: غير مفعّل (قياس فقط، لا يُرفض شيء بسببه).")
        await update.message.reply_text("\n".join(lines))
    except ValueError:
        await update.message.reply_text("⚠️ معرّف المستخدم غير صالح.")
    except Exception as exc:
        log.error("plan_usage_cmd failed (%s)", type(exc).__name__)
        await update.message.reply_text("❌ تعذّرت قراءة استخدام الخطة الآن.")


# ─────────────────────────────────────────────────────────────────
# Backup command
# ─────────────────────────────────────────────────────────────────

_RESTORE_TMP_RE = re.compile(r"^backups/restore_[0-9a-f]{32}\.sql(\.gz)?$")


def _restore_upload_suffix(file_name) -> str | None:
    """The accepted restore-upload suffix: the exact plain format the service creates, or its
    gzip container (.sql.gz). Anything else - including a bare .gz - is not a restore upload."""
    if not isinstance(file_name, str):
        return None
    if file_name.endswith(".sql.gz"):
        return ".sql.gz"
    if file_name.endswith(".sql"):
        return ".sql"
    return None


class _RestoreDumpUploadFilter(filters.MessageFilter):
    """Restore-step-1 documents by real file name: .sql or .sql.gz only, so any other admin
    document (a forwarded one included) still falls through to the later group-0 handlers."""

    __slots__ = ()

    def filter(self, message) -> bool:
        doc = getattr(message, "document", None)
        return _restore_upload_suffix(getattr(doc, "file_name", None)) is not None



def _remove_restore_temp(path) -> None:
    """F-47 note 3: delete the uploaded restore file once it is used, cancelled, replaced or failed.
    Only a path of the exact server-generated shape is ever removed; anything else is left alone."""
    if not isinstance(path, str) or not _RESTORE_TMP_RE.match(path):
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        log.debug("restore temp file already gone")
    except OSError as exc:
        log.warning("restore temp file not removed: %s", type(exc).__name__)


def _is_admin(chat_id) -> bool:
    """تحقق مركزي من صلاحية المدير."""
    admin_id = getattr(settings, "TELEGRAM_ADMIN_CHAT_ID", None)
    if not admin_id:
        return False
    return str(chat_id) == str(admin_id)


def _is_admin_private_user(update: "Update") -> bool:
    """F-43/F-74: admin by numeric user id in a private chat. A TELEGRAM_ADMIN_CHAT_ID that is a
    group must never grant admin from inside that group; in a private chat the user id is the
    chat id."""
    chat = getattr(update, "effective_chat", None)
    user = getattr(update, "effective_user", None)
    if chat is None or user is None or getattr(chat, "type", None) != "private":
        return False
    return _is_admin(user.id)


# Arabic meaning of every fixed BackupError text backup_service can raise.
# The owner is shown the Arabic cause (and the tool exit code, named in
# Arabic, as legitimate operational detail) -- never the exception class
# name or its raw English text. An unlisted text is not echoed either.
_BACKUP_FAILURE_AR = {
    "invalid database configuration": "إعدادات قاعدة البيانات غير صالحة",
    "unsupported PostgreSQL backup version": "إصدار النسخة الاحتياطية غير مدعوم",
    "matching PostgreSQL backup client unavailable": "أداة النسخ الموافقة لإصدار قاعدة البيانات غير متاحة",
    "generated backup header could not be read": "تعذّرت قراءة ترويسة النسخة المولّدة",
    "restore refused: not a pg_dump file": "الملف ليس نسخة قاعدة بيانات صالحة",
    "generated backup version header is incomplete": "ترويسة إصدار النسخة المولّدة غير مكتملة",
    "generated backup client and source versions are incompatible": "إصدار أداة النسخ لا يوافق إصدار مصدر النسخة",
    "PostgreSQL backup version check could not start": "تعذّر بدء فحص إصدار النسخة الاحتياطية",
    "PostgreSQL backup version could not be verified": "تعذّر التحقق من إصدار النسخة الاحتياطية",
    "pg_dump failed": "فشلت أداة إنشاء النسخة الاحتياطية",
    "generated backup version changed during dump": "تغيّر إصدار النسخة أثناء إنشائها",
    "decompressed backup exceeds the announced restore size cap": "حجم النسخة بعد فك الضغط يتجاوز حد الاسترجاع المعلن",
    "generated backup does not match target PostgreSQL version": "إصدار النسخة لا يطابق إصدار قاعدة البيانات الهدف",
    "psql restore could not start": "تعذّر بدء أداة الاسترجاع",
    "psql restore failed": "فشلت أداة الاسترجاع",
}


def _safe_failure_label(exc: BaseException) -> str:
    """Arabic, secret-free failure label for the owner (display only).

    A known fixed BackupError text is named in Arabic with its tool exit
    code; anything else is a generic Arabic internal-error line. The
    exception class name and raw message never reach the chat (the type
    stays in the server log, where the callers already record it).
    """
    if isinstance(exc, BackupError):
        label = _BACKUP_FAILURE_AR.get(str(exc), "تعذّر داخلي في أداة النسخ الاحتياطي")
        if isinstance(exc.returncode, int):
            label += f" (رمز خروج الأداة: {exc.returncode})"
        return label
    return "خطأ داخلي غير متوقع"


def _purge_abort_ar(exc: BaseException) -> str:
    """Arabic meaning of a PurgeAborted refusal (display only).

    The refusal code/message is internal vocabulary; the owner is told in
    Arabic why nothing was deleted and what to do next. The counts in a
    count-changed refusal are legitimate operational detail and are kept.
    """
    text = str(exc)
    code = text.split(":", 1)[0].strip()
    if code == "COUNT_CHANGED":
        m = re.search(r"dry run (\d+), now (\d+)", text)
        counts = f" كان الجرد {m.group(1)} وأصبح الآن {m.group(2)}." if m else ""
        return f"تغيّر العدد منذ الجرد، فلم يُحذف شيء.{counts} أعد الجرد ثم نفّذ بالمجموع الجديد."
    return {
        "BACKUP_EXISTS": "توجد نسخة احتياطية سابقة بنفس الاسم، فلم يُحذف شيء. تحقّق من النسخ السابقة قبل إعادة المحاولة.",
        "BACKUP_COUNT_MISMATCH": "عدد صفوف النسخة الاحتياطية لا يطابق الجرد، فلم يُحذف شيء. أعد الجرد قبل إعادة المحاولة.",
        "NOT_ZERO_AFTER_DELETE": "لم تصل الأعداد إلى صفر بعد الحذف، فأُلغيت العملية ولم يتغير شيء. أعد الجرد للتحقق من الحالة.",
        "INVALID_SOURCE_POST": "المنشور المحدد غير صالح، فلم يُحذف شيء. حدّد معرّف القناة ومعرّف المنشور معًا (قناة:منشور).",
        "AMBIGUOUS_SOURCE_MESSAGE_ID": "رقم الرسالة وحده لا يحدد منشورًا واحدًا، فلم يُحذف شيء. حدّد معرّف القناة ومعرّف المنشور معًا (قناة:منشور).",
        "AMBIGUOUS_STUDY_SCOPE": "لا يحدد هذا الطلب دراسة واحدة موثّقة، فلم يُحذف شيء ولا يتوفر أمر تنفيذ.",
        "MULTIPLE_RECEIPTS_FOR_SOURCE_POST": "تطابق أكثر من إيصال مع المنشور المحدد، فلم يُحذف شيء ولا يتوفر أمر تنفيذ.",
        "EXACT_PREVIEW_REQUIRED": "يلزم جرد دقيق حديث قبل التنفيذ، فلم يُحذف شيء. أعد الجرد بالأمر نفسه ثم نفّذ بما يظهر فيه.",
        "SCOPE_CHANGED": "تغيّر نطاق الحذف منذ الجرد، فلم يُحذف شيء. أعد الجرد الدقيق ثم نفّذ بما يظهر فيه.",
        "NOTHING_TO_PURGE": "لا شيء مطابقًا للحذف، فلم يتغير شيء.",
    }.get(code, "رفضت العملية لسبب داخلي، فلم يُحذف شيء. أعد الجرد للتحقق من الحالة قبل إعادة المحاولة.")


async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Admin Command: /backup — إنشاء نسخة احتياطية يدوية وإرسالها.
    ✅ BUG-B6 FIX: يستخدم BackupService.send_backup_to_telegram() (async بالكامل).
    """
    if not _is_admin(update.effective_chat.id):
        return

    await update.message.reply_text(
        "⏳ جارٍ إنشاء النسخة الاحتياطية...\n"
        "قد يستغرق ذلك بضع ثوانٍ."
    )

    # Three stages, three honest outcomes: a creation failure is not a
    # send failure (the backup exists, saved at its path), and a failed
    # confirmation message after a successful send must never claim
    # nothing was sent or invite a repeat of a success.
    try:
        backup_path = await BackupService.create_backup()
    except Exception as e:
        log.error("cmd_backup failed (%s)", type(e).__name__)
        await update.message.reply_text(
            f"❌ فشل إنشاء النسخة الاحتياطية: {_safe_failure_label(e)}.\n"
            "لم تُرسل أي نسخة؛ عالج السبب ثم أعد المحاولة."
        )
        return

    token    = getattr(settings, "TELEGRAM_BOT_TOKEN", None)
    admin_id = getattr(settings, "TELEGRAM_ADMIN_CHAT_ID", None)

    # ✅ BUG-B6 FIX: الإرسال عبر BackupService (async + فحص الحجم)
    try:
        sent = await BackupService.send_backup_to_telegram(
            backup_path=backup_path,
            token=token,
            admin_id=str(admin_id),
            caption=pf.backup_line(),
        )
    except Exception as e:
        log.error("cmd_backup send failed (%s)", type(e).__name__)
        try:
            await update.message.reply_text(
                "✅ تم إنشاء النسخة الاحتياطية وحفظها على السيرفر.\n"
                f"⚠️ لم يكتمل إرسالها عبر تيليجرام: {_safe_failure_label(e)}. "
                "إن وصلت أجزاء منها فهي ناقصة؛ لا تستخدمها.\n"
                f"الملف محفوظ على السيرفر: `{backup_path}`\nلا حاجة لإعادة الإنشاء.",
            )
        except Exception as notify_exc:
            log.error("cmd_backup send-failure notice failed (%s)", type(notify_exc).__name__)
        return

    # sent is the delivery state: "SENT" (whole backup confirmed),
    # "PARTIAL" (some parts confirmed, delivery definitely incomplete),
    # "NOT_SENT" (definite non-delivery), "UNCERTAIN" (nothing
    # confirmed, but it may have arrived), or "PARTIAL_UNCERTAIN"
    # (some parts confirmed, the rest may or may not have arrived).
    # Partial and uncertain are never "not sent".
    try:
        if sent == "SENT":
            await update.message.reply_text(pf.backup_line())
        else:
            import os
            try:
                size_note = f"حجم الملف ({os.path.getsize(backup_path) / 1024 / 1024:.1f} MB).\n"
            except OSError:
                size_note = ""
            delivery_note = (
                "⚠️ لم يكتمل إرسالها عبر تيليجرام: وصلت أجزاء منها فقط، "
                "وهي ناقصة؛ لا تستخدم الأجزاء الناقصة.\n"
                if sent == "PARTIAL" else
                "⚠️ تعذّر تأكد وصولها عبر تيليجرام: قد تكون وصلت كاملة أو لم تصل. "
                "تحقق مما وصلك قبل إعادة الإرسال.\n"
                if sent == "UNCERTAIN" else
                "⚠️ وصلت أجزاء مؤكدة منها، وتعذّر تأكد وصول الباقي وبيان الاكتمال: "
                "قد تكون اكتملت أو بقيت ناقصة. تحقق مما وصلك قبل إعادة الإرسال، "
                "ولا تستخدم أجزاء دون بيان الاكتمال.\n"
                if sent == "PARTIAL_UNCERTAIN" else
                "⚠️ لم تُرسل عبر تيليجرام.\n"
            )
            await update.message.reply_text(
                "✅ تم إنشاء النسخة الاحتياطية وحفظها على السيرفر.\n"
                f"{delivery_note}"
                f"{size_note}"
                f"الملف محفوظ على السيرفر: `{backup_path}`\nلا حاجة لإعادة الإنشاء.",
            )
    except Exception as e:
        # The send result above already stands; only the confirmation
        # message failed. Log it and try one honest notice -- never a
        # claim that nothing was sent, never an invitation to repeat.
        log.error("cmd_backup confirmation failed after sent=%s (%s)", sent, type(e).__name__)
        try:
            if sent == "SENT":
                fallback = "✅ تم إنشاء النسخة الاحتياطية وإرسالها بنجاح (تعذّرت رسالة التأكيد الأولى)."
            elif sent == "PARTIAL":
                fallback = (
                    "✅ تم إنشاء النسخة الاحتياطية وحفظها على السيرفر، ولم يكتمل إرسالها عبر تيليجرام: "
                    "وصلت أجزاء ناقصة لا تُستخدم (تعذّرت رسالة التأكيد الأولى).\n"
                    f"الملف محفوظ على السيرفر: `{backup_path}`\nلا حاجة لإعادة الإنشاء."
                )
            elif sent in ("UNCERTAIN", "PARTIAL_UNCERTAIN"):
                fallback = (
                    "✅ تم إنشاء النسخة الاحتياطية وحفظها على السيرفر، وتعذّر تأكد وصولها كاملة "
                    "عبر تيليجرام: قد تكون وصلت أو بقيت ناقصة (تعذّرت رسالة التأكيد الأولى). "
                    "تحقق مما وصلك قبل إعادة الإرسال، ولا تستخدم أجزاء دون بيان الاكتمال.\n"
                    f"الملف محفوظ على السيرفر: `{backup_path}`\nلا حاجة لإعادة الإنشاء."
                )
            else:
                fallback = (
                    "✅ تم إنشاء النسخة الاحتياطية وحفظها على السيرفر، ولم تُرسل عبر تيليجرام "
                    "(تعذّرت رسالة التأكيد الأولى).\n"
                    f"الملف محفوظ على السيرفر: `{backup_path}`\nلا حاجة لإعادة الإنشاء."
                )
            await update.message.reply_text(fallback, parse_mode="Markdown")
        except Exception as notify_exc:
            log.error("cmd_backup confirmation notice failed (%s)", type(notify_exc).__name__)



# ─────────────────────────────────────────────────────────────────
# Restore — Step 1: استلام الملف وطلب التأكيد
# ─────────────────────────────────────────────────────────────────

async def handle_restore_document(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    ✅ BUG-R1 FIX: التأكيد المزدوج — الاسترجاع لا يبدأ إلا بعد الضغط على زر التأكيد.
    ✅ BUG-R3 FIX: تحذير صريح بأن الخدمات تعمل أثناء الاسترجاع.

    الخطوة 1: تنزيل الملف وحفظ مساره في user_data، ثم طلب التأكيد.
    """
    if not _is_admin_private_user(update):
        return

    doc = update.message.document
    upload_suffix = _restore_upload_suffix(getattr(doc, "file_name", None))
    if not doc or upload_suffix is None:
        return

    # تنزيل الملف أولاً
    await update.message.reply_text("⏳ جاري تنزيل الملف...")
    try:
        file = await context.bot.get_file(doc.file_id)
        os.makedirs("backups", exist_ok=True)
        # F-47: the on-disk name never comes from the client (no path parts, no collisions); the original
        # name is kept only for display.
        download_path = f"backups/restore_{uuid.uuid4().hex}{upload_suffix}"
        await file.download_to_drive(download_path)
    except Exception as e:
        log.error("handle_restore_document: download failed (%s)", type(e).__name__)
        _remove_restore_temp(locals().get("download_path"))
        await update.message.reply_text("❌ فشل تنزيل الملف.")
        return

    # F-47 (B14): only a plain pg_dump script (the format BackupService creates) may proceed to the
    # confirmation step; anything else is rejected before a confirm prompt exists.
    from capitalguard.infrastructure.db.backup_service import is_pg_dump
    if not is_pg_dump(download_path):
        _remove_restore_temp(download_path)
        log.warning("handle_restore_document: rejected non-pg_dump upload '%s'", doc.file_name[:80])
        await update.message.reply_text("❌ الملف ليس نسخة pg_dump صالحة أنتجها هذا النظام.")
        return

    # ✅ BUG-R1 FIX: حفظ المسار في user_data لاستخدامه عند التأكيد
    _remove_restore_temp(context.user_data.get("pending_restore_path"))  # a newer upload replaces the older pending one
    context.user_data["pending_restore_path"] = download_path
    context.user_data["pending_restore_file"] = doc.file_name

    import os as _os
    file_size_mb = _os.path.getsize(download_path) / 1024 / 1024

    # ✅ BUG-R3 FIX: تحذير صريح بأن الخدمات تعمل
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ نعم، استرجع البيانات", callback_data=_CB_CONFIRM_RESTORE),
        InlineKeyboardButton("❌ إلغاء",                callback_data=_CB_CANCEL_RESTORE),
    ]])

    await update.message.reply_text(
        "⚠️ <b>تحذير: عملية خطرة وغير قابلة للتراجع!</b>\n\n"
        f"الملف: <code>{html.escape(doc.file_name)}</code> ({file_size_mb:.1f} MB)\n\n"
        "🔴 <b>سيتم استبدال قاعدة البيانات الإنتاجية بالكامل.</b>\n\n"
        "⚠️ <b>تنبيه:</b> الخدمات (API + Bot) تعمل الآن.\n"
        "يُنصح بإيقافها قبل الاسترجاع لتجنب تعارض البيانات.\n\n"
        "هل أنت متأكد تماماً من المتابعة؟",
        reply_markup=keyboard,
        parse_mode="HTML",
    )


# ─────────────────────────────────────────────────────────────────
# Restore — Step 2: تنفيذ أو إلغاء الاسترجاع
# ─────────────────────────────────────────────────────────────────

async def handle_restore_confirmation(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    ✅ BUG-R1 FIX: الخطوة 2 — يُنفِّذ الاسترجاع فقط عند الضغط على زر التأكيد.
    """
    query = update.callback_query
    await query.answer()

    if not _is_admin(query.from_user.id):
        await query.edit_message_text("❌ غير مصرح.")
        return

    if query.data == _CB_CANCEL_RESTORE:
        _remove_restore_temp(context.user_data.pop("pending_restore_path", None))
        context.user_data.pop("pending_restore_file", None)
        await query.edit_message_text("✅ تم إلغاء عملية الاسترجاع.")
        log.info("Admin cancelled restore operation.")
        return

    if query.data == _CB_CONFIRM_RESTORE:
        download_path = context.user_data.pop("pending_restore_path", None)
        file_name     = context.user_data.pop("pending_restore_file", "unknown")

        if not download_path:
            await query.edit_message_text(
                "❌ انتهت صلاحية الطلب. أرسل الملف مجدداً."
            )
            return

        await query.edit_message_text(
            "⏳ جاري الاسترجاع...\n"
            "قد يستغرق دقيقة أو أكثر حسب حجم قاعدة البيانات."
        )

        try:
            await BackupService.restore_backup(download_path)
        except RestoreOutcomeUnknown:
            outcome = "unconfirmed"
            reply = "⚠️ <b>تعذّر تأكيد نتيجة الاسترجاع.</b> تحقّق من حالة قاعدة البيانات قبل إعادة المحاولة."
            log.error("Restore outcome unconfirmed; do not retry without checking the database")
        except BackupError as exc:
            outcome = "failed"
            reply = (f"❌ <b>فشل الاسترجاع:</b> {html.escape(_safe_failure_label(exc))}.\n"
                     "لم يكتمل الاسترجاع؛ تحقّق من الملف وإعدادات قاعدة البيانات قبل إعادة المحاولة.")
            log.error("Restore failed before a confirmed commit")
        except Exception as exc:
            outcome = "unconfirmed"
            reply = "⚠️ <b>تعذّر تأكيد نتيجة الاسترجاع.</b> تحقّق من حالة قاعدة البيانات قبل إعادة المحاولة."
            log.error("Restore outcome unconfirmed (%s)", type(exc).__name__)
        else:
            outcome = "committed"
            reply = (
                "✅ <b>تمت عملية الاسترجاع بنجاح.</b>\n\n"
                f"الملف المُستخدم: <code>{html.escape(file_name)}</code>\n\n"
                "⚠️ يُنصح بإعادة تشغيل الخدمات للتأكد من تحميل البيانات الجديدة."
            )
            log.info("Restore committed")
        finally:
            _remove_restore_temp(download_path)

        try:
            await query.message.reply_text(reply, parse_mode="HTML")
        except Exception as exc:
            # A Telegram failure is only a notification failure, even after a
            # confirmed commit. Never re-run the database operation or claim it failed.
            log.warning("Restore result notification failed; restore_outcome=%s (%s)", outcome, type(exc).__name__)


# ─────────────────────────────────────────────────────────────────
# Registration
# ─────────────────────────────────────────────────────────────────


_AUDIT_TASKS: set = set()


async def _run_audit_and_reply(message, cards) -> None:
    """Runs off the update loop: the audit takes minutes and must not hold every other command and callback."""
    import asyncio
    from capitalguard.application.services import golden_replay_audit as audit
    from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider
    summary = None
    try:
        result = await asyncio.to_thread(audit.run_audit, cards, BinanceHistoricalOhlcvProvider())
        summary = audit.format_summary(result)
    except Exception as exc:
        log.warning("golden replay audit failed: %s", type(exc).__name__)
        try:
            await message.reply_text("The golden audit failed (see the server log). Nothing was changed.", do_quote=True)
        except Exception as send_exc:
            log.warning("golden replay audit: failure notice not delivered: %s", type(send_exc).__name__)
        return
    try:
        await message.reply_text(summary, do_quote=True)
    except Exception as send_exc:   # the audit itself succeeded; only the delivery failed
        log.warning("golden replay audit: summary not delivered: %s", type(send_exc).__name__)


async def golden_replay_audit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only, read-only: compare stored real trade cards with real candles. Replies to the admin only.
    The work runs as a background task so the bot keeps answering other updates meanwhile; one run at a time."""
    if not _is_admin(update.effective_chat.id):
        return
    import asyncio
    from capitalguard.application.services import golden_replay_audit as audit

    if _AUDIT_TASKS:
        await update.message.reply_text("A golden audit is already running. The summary will arrive here when it finishes.", do_quote=True)
        return
    cards = audit.load_cards()
    if not cards:
        await update.message.reply_text("no data configured (GOLDEN_AUDIT_DATA_PATH / _JSON)", do_quote=True)
        return
    # Claim the slot before any await: two simultaneous commands cannot both pass the check above.
    task = asyncio.get_running_loop().create_task(_run_audit_and_reply(update.message, cards))
    _AUDIT_TASKS.add(task)
    task.add_done_callback(_AUDIT_TASKS.discard)
    await update.message.reply_text("Running the read-only golden audit in the background. The bot stays available; the summary will arrive here.", do_quote=True)


_MAE_TASKS: set = set()


async def _run_mae_and_reply(message, cards) -> None:
    """Runs off the update loop: the measurement takes minutes and must not hold every other command and callback."""
    import asyncio
    from capitalguard.application.services import golden_replay_mae as gmae
    from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider
    summary = None
    try:
        result = await asyncio.to_thread(gmae.run_mae, cards, BinanceHistoricalOhlcvProvider())
        summary = gmae.format_mae_summary(result)
    except Exception as exc:
        log.warning("golden replay mae failed: %s", type(exc).__name__)
        try:
            await message.reply_text("The golden MAE/MFE measurement failed (see the server log). Nothing was changed.", do_quote=True)
        except Exception as send_exc:
            log.warning("golden replay mae: failure notice not delivered: %s", type(send_exc).__name__)
        return
    try:
        await message.reply_text(summary, do_quote=True)
    except Exception as send_exc:   # the measurement itself succeeded; only the delivery failed
        log.warning("golden replay mae: summary not delivered: %s", type(send_exc).__name__)


async def golden_replay_mae_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only, read-only: per-card MAE/MFE for the golden cards from real candles. Replies to the admin only.
    The work runs as a background task so the bot keeps answering other updates meanwhile; one run at a time."""
    if not _is_admin(update.effective_chat.id):
        return
    import asyncio
    from capitalguard.application.services import golden_replay_audit as audit

    if _MAE_TASKS:
        await update.message.reply_text("A golden MAE/MFE measurement is already running. The summary will arrive here when it finishes.", do_quote=True)
        return
    cards = audit.load_cards()
    if not cards:
        await update.message.reply_text("no data configured (GOLDEN_AUDIT_DATA_PATH / _JSON)", do_quote=True)
        return
    # Claim the slot before any await: two simultaneous commands cannot both pass the check above.
    task = asyncio.get_running_loop().create_task(_run_mae_and_reply(update.message, cards))
    _MAE_TASKS.add(task)
    task.add_done_callback(_MAE_TASKS.discard)
    await update.message.reply_text("Running the read-only golden MAE/MFE measurement in the background. The bot stays available; the summary will arrive here.", do_quote=True)


_EVAL_TASKS: set = set()


async def chart_eval_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only, read-only. /charteval as the caption of a photo, or as a reply to a photo.
    Calls the ai-service /ai/chart_levels eval endpoint (gated there by CHART_EVAL_ENDPOINT_ENABLED,
    Telegram file hosts only) and replies with the raw result. Nothing is saved, no trade is touched,
    no card is sent. Shares the single eval slot with /extracteval so an in-flight eval is never interrupted."""
    import asyncio
    import json as _json
    if not _is_admin(update.effective_chat.id):
        return
    msg = update.message
    photo_source = msg
    if not getattr(msg, "photo", None) and getattr(msg, "reply_to_message", None) is not None:
        photo_source = msg.reply_to_message
    photos = list(getattr(photo_source, "photo", None) or [])
    if not photos:
        await msg.reply_text("Send /charteval as the caption of a chart image, or as a reply to one.", do_quote=True)
        return
    if _EVAL_TASKS:
        await msg.reply_text("An evaluation is already running. The result will arrive here when it finishes.", do_quote=True)
        return
    _EVAL_TASKS.add("PENDING")  # claim the single slot BEFORE any await
    try:
        file_id = str(getattr(photos[-1], "file_id", ""))
        if not file_id:
            await msg.reply_text("No readable image file on that message.", do_quote=True)
            return
        task = asyncio.get_running_loop().create_task(_run_chart_eval(msg, file_id))
        _EVAL_TASKS.add(task)
        task.add_done_callback(_EVAL_TASKS.discard)
        await msg.reply_text("Reading the chart in the background. Read-only; the result will arrive here.", do_quote=True)
    finally:
        _EVAL_TASKS.discard("PENDING")


async def _run_chart_eval(message, file_id: str) -> None:
    """Background, read-only: image -> ai-service -> raw JSON result to the admin."""
    import io
    import json as _json
    from capitalguard.application.services.image_parsing_service import ImageParsingService
    try:
        result = await ImageParsingService().chart_levels_from_file_id(message.chat_id, file_id)
        data = _json.dumps(result, ensure_ascii=False, indent=1, default=str).encode("utf-8")
        chart = (result or {}).get("chart_levels") or {}
        levels = chart.get("levels") or []
        if levels:
            labeled = sum(1 for l in levels if l.get("level_class") == "LABELED")
            head = f"Chart levels: {len(levels)} level(s), {labeled} labeled, asset={chart.get('asset') or '-'}, dual_read={chart.get('dual_read')}."
        else:
            head = f"No signal and no chart levels ({result.get('error_code') or result.get('error') or 'unknown'})."
        await _safe_reply(message, head)
        await message.reply_document(document=io.BytesIO(data), filename="charteval_result.json", do_quote=True)
    except Exception as exc:
        log.warning("chart eval failed: %s", type(exc).__name__)
        await _safe_reply(message, "The chart evaluation failed (see the server log). Nothing was changed.")


async def _run_extract_eval(message, items) -> None:
    """Background, read-only: reads the given texts with the single-truth reader and replies a counts summary plus a JSON file."""
    import io
    import json as _json
    from capitalguard.application.services import single_truth_eval as ev
    try:
        out = await ev.evaluate(items)
        data = _json.dumps(out["results"], ensure_ascii=False, indent=1).encode("utf-8")
        await message.reply_text(ev.format_summary(out["summary"]), do_quote=True)
        await message.reply_document(document=io.BytesIO(data), filename="extracteval_results.json", do_quote=True)
        for chunk in ev.format_result_chunks(out["results"]):
            await _safe_reply(message, chunk)
    except ev.ReaderDisabled:
        await _safe_reply(message, "The single-truth reader is disabled (SINGLE_TRUTH_READER_ENABLED is not 1 on the AI service).")
    except Exception as exc:
        log.warning("extract eval failed: %s", type(exc).__name__)
        await _safe_reply(message, "The extraction evaluation failed (see the server log). Nothing was changed.")


async def _safe_reply(message, text: str) -> None:
    try:
        await message.reply_text(text, do_quote=True)
    except Exception as exc:
        log.warning("admin reply not delivered: %s", type(exc).__name__)


async def extract_eval_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only, read-only. /extracteval <text>  or  /extracteval as a reply to a message  or  attach a JSON file
    [{"id": "...", "text": "..."}] with the command as caption. Nothing is saved and no trade is touched."""
    import asyncio
    import json as _json
    if not _is_admin(update.effective_chat.id):
        return
    msg = update.message
    if _EVAL_TASKS:
        await msg.reply_text("An extraction evaluation is already running.", do_quote=True)
        return
    _EVAL_TASKS.add("PENDING")  # claim the single slot BEFORE any await (the document download below)
    try:
        items = []
        doc = getattr(msg, "document", None)
        if doc is not None:
            if (doc.file_size or 0) > 2_000_000:
                await msg.reply_text("File too large (2 MB max).", do_quote=True)
                return
            raw = bytes(await (await doc.get_file()).download_as_bytearray())
            try:
                parsed = _json.loads(raw.decode("utf-8"))
                items = [{"id": str(x.get("id")), "text": str(x.get("text") or "")} for x in parsed if isinstance(x, dict)]
            except Exception:
                await msg.reply_text("Could not read the JSON file: expected [{id, text}].", do_quote=True)
                return
        else:
            text = " ".join(context.args or []).strip() or getattr(getattr(msg, "reply_to_message", None), "text", "") or ""
            if text:
                items = [{"id": "single", "text": text}]
        if not items:
            await msg.reply_text("Send /extracteval with text, reply to a message, or attach a JSON file [{id, text}].", do_quote=True)
            return
        task = asyncio.get_running_loop().create_task(_run_extract_eval(msg, items))
        _EVAL_TASKS.add(task)
        task.add_done_callback(_EVAL_TASKS.discard)
        await msg.reply_text(f"Reading {len(items)} message(s) in the background. Read-only; the summary will arrive here.", do_quote=True)
    finally:
        _EVAL_TASKS.discard("PENDING")


async def inspect_receipt_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only: old receipt reads, or /inspect_receipt q9:<signal_id> for one owned Q9 row."""
    import asyncio
    raw_args = list(context.args or [])
    if raw_args and raw_args[0].lower().startswith("q9:"):
        if not _is_admin_private_user(update) or update.effective_chat.id != update.effective_user.id:
            return
        import re
        from capitalguard.application.services.historical_inspect_service import Q9_SIGNAL_UNAVAILABLE, inspect_q9_signal_inputs
        from capitalguard.application.services.web_command_service import WebCommandError
        from capitalguard.infrastructure.db.uow import independent_read_session

        signal_ref = re.fullmatch(r"q9:([1-9][0-9]{0,8})", raw_args[0], re.IGNORECASE | re.ASCII)
        if len(raw_args) != 1 or signal_ref is None:
            await update.effective_message.reply_text("الاستخدام: /inspect_receipt q9:<رقم الإشارة التاريخية>", protect_content=True)
            return
        actor = update.effective_user.id
        signal_id = int(signal_ref[1])

        def _read_q9():
            with independent_read_session() as s:
                return inspect_q9_signal_inputs(s, signal_id, actor_telegram_id=actor)

        try:
            text = await asyncio.to_thread(_read_q9)
        except WebCommandError:
            text = Q9_SIGNAL_UNAVAILABLE
        except Exception as exc:
            log.warning("inspect_receipt q9 read failed: error_type=%s", type(exc).__name__)
            text = "تعذّرت قراءة المدخلات. لم يُعدّل أي سجل."
        await update.effective_message.reply_text(text, protect_content=True)
        return
    if not _is_admin(update.effective_chat.id):
        return
    from capitalguard.application.services.historical_inspect_service import inspect_receipt, inspect_receipt_state
    from capitalguard.infrastructure.db.uow import session_scope
    state_id = None
    if raw_args and raw_args[0].lower().startswith("r:") and len(raw_args[0]) <= 22 and raw_args[0][2:].isdecimal():
        state_id = int(raw_args[0][2:])
    args = [a for a in raw_args if len(a) <= 20 and a.isdecimal()]
    if state_id is None and not args:
        await update.message.reply_text("الاستخدام: /inspect_receipt <معرّف الرسالة في المصدر> أو r:<معرّف الإيصال> أو q9:<رقم الإشارة التاريخية>")
        return

    def _run():
        with session_scope() as s:
            return inspect_receipt_state(s, state_id) if state_id is not None else inspect_receipt(s, int(args[0]))
    try:
        text = await asyncio.to_thread(_run)
    except Exception as exc:
        log.warning("inspect_receipt failed: error_type=%s", type(exc).__name__)
        text = "تعذّر فحص الإيصال (خطأ داخلي)؛ لم يُعدّل أي سجل، أعد المحاولة لاحقًا."
    await update.message.reply_text(text)


async def purge_forwarded_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only. /purge_forwarded = dry run (counts only). /purge_forwarded execute <total> = backup tables + one-transaction
    delete of forwarded/historical-ingested recommendations and what derives only from them (owner 59674055)."""
    if not _is_admin(update.effective_chat.id):
        return
    import asyncio
    from capitalguard.application.services import historical_purge_service as P
    from capitalguard.infrastructure.db.uow import session_scope
    args = [a for a in (context.args or []) if a]
    msg = update.message
    if args and args[0] == "ids":
        if not _is_admin_private_user(update):
            return
        # Preview may resolve an unambiguous bare number. Execute requires explicit channel/post pairs and the preview token.
        rest = args[1:]
        execute = bool(rest) and rest[0] == "execute"
        usage = "الاستخدام: /purge_forwarded ids <قناة:منشور...> (جرد)، ثم نفّذ بالأمر الذي يظهر في الجرد."
        expected = token = None
        if execute:
            rest = rest[1:]
            if len(rest) < 3 or not re.fullmatch(r"[0-9]{1,19}", rest[0]) or not re.fullmatch(r"[a-f0-9]{64}", rest[1]):
                await msg.reply_text(usage)
                return
            expected, token, rest = int(rest[0]), rest[1], rest[2:]
        ids = []
        for value in rest:
            pair = re.fullmatch(r"(-[0-9]{1,19}):([0-9]{1,19})", value)
            if pair:
                ids.append(tuple(map(int, pair.groups())))
            elif not execute and re.fullmatch(r"[0-9]{1,19}", value):
                ids.append(int(value))
            else:
                await msg.reply_text(usage)
                return
        if not ids:
            await msg.reply_text(usage)
            return
        if not execute:
            def _pdry():
                with session_scope() as s:
                    return P.partial_dry_run(s, ids)
            try:
                r = await asyncio.to_thread(_pdry)
            except P.PurgeAborted as exc:
                if str(exc) == "AMBIGUOUS_STUDY_SCOPE":
                    await msg.reply_text("لم يُحذف شيء. لا يحدد هذا الطلب دراسة واحدة موثّقة؛ لا يتوفر أمر تنفيذ.")
                elif str(exc) == "MULTIPLE_RECEIPTS_FOR_SOURCE_POST":
                    await msg.reply_text("لم يُحذف شيء. تطابق أكثر من إيصال مع المنشور المحدد؛ لا يتوفر أمر تنفيذ.")
                else:
                    await msg.reply_text("لم يُحذف شيء. حدّد معرّف القناة ومعرّف المنشور معًا (قناة:منشور).")
                return
            note = "جرد حذف جزئي (لم يُحذف شيء):\n" + P.format_counts(r["counts"]) + f"\nالمجموع: {r['total']}\nالإيصالات (رقم:قناة/منشور): " + ("، ".join(r["receipts"]) or "لا شيء")
            if r["total"]:
                exact = " ".join(f"{channel}:{post}" for channel, post in r["exact_posts"])
                note += f"\nللتنفيذ: /purge_forwarded ids execute {r['total']} {r['scope_token']} {exact}"
            await msg.reply_text(note)
            return
        def _prun():
            with session_scope() as s:
                return P.partial_execute(s, ids, expected, expected_scope=token)
        try:
            r = await asyncio.to_thread(_prun)
        except P.PurgeAborted as exc:
            log.warning("purge_forwarded aborted: %s", str(exc)[:120])
            await msg.reply_text(f"أُلغي التنفيذ: {_purge_abort_ar(exc)}")
            return
        except Exception as exc:
            log.warning("purge_forwarded partial failed: error_type=%s", type(exc).__name__)
            await msg.reply_text("فشل تنفيذ الحذف الجزئي (خطأ داخلي) ولم يتغير شيء؛ أعد الجرد للتحقق من الحالة قبل إعادة المحاولة.")
            return
        await msg.reply_text("تم الحذف الجزئي في معاملة واحدة.\nالمحذوف:\n" + P.format_counts(r["deleted"]) + f"\nالمجموع: {r['total']}\nنسخ احتياطية: bk_p_{r['stamp']}_* بنفس الأعداد.")
        return
    if not args:
        def _dry():
            with session_scope() as s:
                return P.dry_run(s)
        r = await asyncio.to_thread(_dry)
        await msg.reply_text("جرد للحذف (لم يُحذف شيء):\n" + P.format_counts(r["counts"]) + f"\nالمجموع: {r['total']}\nللتنفيذ بعد أخذ /backup: /purge_forwarded execute {r['total']}")
        return
    if len(args) == 2 and args[0] == "execute" and len(args[1]) <= 20 and args[1].isdecimal():
        def _run():
            with session_scope() as s:
                return P.execute(s, int(args[1]))
        try:
            r = await asyncio.to_thread(_run)
        except P.PurgeAborted as exc:
            log.warning("purge_forwarded aborted: %s", str(exc)[:120])
            await msg.reply_text(f"أُلغي التنفيذ: {_purge_abort_ar(exc)}")
            return
        except Exception as exc:
            log.warning("purge_forwarded failed: error_type=%s", type(exc).__name__)
            await msg.reply_text("فشل تنفيذ الحذف (خطأ داخلي) ولم يتغير شيء؛ أعد الجرد للتحقق من الحالة قبل إعادة المحاولة.")
            return
        await msg.reply_text("تم الحذف في معاملة واحدة.\nالمحذوف:\n" + P.format_counts(r["deleted"]) + f"\nالمجموع: {r['total']}\nنسخ احتياطية: bk_{r['stamp']}_* بنفس الأعداد.\nبعد الحذف: كل الأعداد صفر.")
        return
    await msg.reply_text("الاستخدام: /purge_forwarded (جرد) أو /purge_forwarded execute <المجموع>")


async def close_stale_recommendations_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """One explicit private admin review. No automatic processing or age cutoff."""
    import asyncio
    if not _is_admin_private_user(update):
        return
    import re
    from datetime import datetime, timezone
    from sqlalchemy import select
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.stale_recommendation_closure_service import StaleRecommendationClosureService
    from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum as Status
    from capitalguard.infrastructure.db.uow import independent_read_session
    from capitalguard.interfaces.telegram.helpers import get_service

    try:
        if not context.args or len(context.args) != 1:
            await update.effective_message.reply_text('الاستخدام: /close_stale_recommendations <رقم التوصية أو after:رقم أو spot_review:رقم أو spot_inventory أو spot_admin_review:أرقام>')
            return
        arg = context.args[0]
        if arg == 'spot_inventory':
            # Read the same live snapshot as readiness. No DB write, no market replay, no public route.
            alert = get_service(context, 'lifecycle_service', LifecycleService).alert_service
            inventory = alert.spot_cutover_inventory() if alert is not None else None
            if inventory is None:
                await update.effective_message.reply_text('جرد Spot: INVENTORY_UNVERIFIABLE')
                return
            _, rows = inventory
            from collections import Counter
            counts = Counter(row['cohort'] for row in rows)
            counts.update(row['kind'] for row in rows if row['cohort'] == 'PLAN')
            cohorts = ('SCALAR_RECOMMENDATION', 'PLAN', 'LIVE_PLAN', 'UNAVAILABLE_PLAN_SCOPE',
                       'NATIVE_RECOMMENDATION', 'PERSONAL_USER_TRADE', 'WATCH')
            header = ', '.join(f'{name}={counts[name]}' for name in cohorts)
            lines = [f'جرد Spot (قراءة فقط) · {header}']
            for row in rows[:20]:
                lines.append(f'#{row["id"]} · {row["market"]} · {row["status"]} · {row["cohort"]}/{row["kind"]}')
            if len(rows) > 20:
                lines.append(f'INVENTORY_TRUNCATED: 20/{len(rows)}؛ الجرد التفصيلي غير مكتمل.')
            await update.effective_message.reply_text('\n'.join(lines))
            return
        exact_receipt = re.fullmatch(
            r'receipt_(review|read):([1-9][0-9]{0,9}):([1-9][0-9]{0,9}):(-[1-9][0-9]{0,18}):([1-9][0-9]{0,9})(?::([0-9a-f]{64}))?', arg,
        )
        if exact_receipt:
            from capitalguard.application.services.spot_administrative_closure import exact_channel_receipt
            action, rec_id, event_id, channel_id, anchor, key = exact_receipt.groups()
            if (action == 'read') != bool(key):
                await update.effective_message.reply_text('إيصال الرد: النطاق غير مطابق أو غير قابل للتحقق.')
                return
            row = await asyncio.to_thread(exact_channel_receipt, int(rec_id), int(event_id), int(channel_id),
                                          int(anchor), actor=update.effective_user.id, key=key)
            if row is None:
                await update.effective_message.reply_text('إيصال الرد: النطاق غير مطابق أو غير قابل للتحقق.')
            elif action == 'review':
                await update.effective_message.reply_text('قراءة إيصال الرد، دون إرسال أو تعديل:\n'
                    f'/close_stale_recommendations receipt_read:{rec_id}:{event_id}:{channel_id}:{anchor}:{row["key"]}')
            else:
                text = (f'إيصال الرد، قراءة فقط (UTC): #{row["rec_id"]} '
                    f'· حدث {row["event_id"]} · مرسى {row["original_post_id"]} · {row["delivery_status"]} '
                    f'· محاولات {row["attempts"]} · وقت الإقرار {row["sent_at"] or "غير متاح"} '
                    f'· معرف الرد {row["reply_message_id"] or "غير مخزّن"}')
                timing = row.get('timing')
                if timing:
                    text += (f'\nأزمنة Core (ms): الحدث إلى الإقرار {timing["event_to_ack_ms"]} · صف الصادر إلى الالتقاط '
                        f'{timing["outbox_row_to_claim_ms"]} · الالتقاط إلى الطلب {timing["claim_to_request_ms"]} '
                        f'· استدعاء Telegram {timing["telegram_call_ms"]} · عودة Telegram إلى حفظ الإقرار {timing["telegram_return_to_ack_ms"]}')
                await update.effective_message.reply_text(text)
            return
        receipts = re.fullmatch(r'spot_admin_receipts:([1-9][0-9]{0,8}(?:,[1-9][0-9]{0,8}){0,7}):([0-9a-f]{64})', arg)
        if receipts:
            from capitalguard.application.services.spot_administrative_closure import administrative_receipts
            raw_ids, key = receipts.groups()
            rows = await asyncio.to_thread(administrative_receipts, tuple(map(int, raw_ids.split(','))),
                                           actor=update.effective_user.id, key=key)
            if rows is None:
                await update.effective_message.reply_text('إيصالات الإغلاق الإداري: النطاق غير مطابق أو غير قابل للتحقق.')
                return
            lines = ['صادر الإغلاق الإداري، قراءة فقط (UTC):']
            for row in rows:
                reply = row['reply_message_id'] or 'غير مخزّن'
                lines.append(f'#{row["rec_id"]} · {row["channel_id"]}/{row["original_post_id"]} '
                             f'· {row["delivery_status"]} · محاولات {row["attempts"]} '
                             f'· وقت الإقرار {row["sent_at"] or "غير متاح"} · معرف الرد {reply}')
            await update.effective_message.reply_text('\n'.join(lines))
            return
        admin = re.fullmatch(r'spot_admin_(review|apply):([1-9][0-9]{0,8}(?:,[1-9][0-9]{0,8}){0,7})(?::([0-9a-f]{64}))?', arg)
        if admin:
            action, raw_ids, key = admin.groups()
            if (action == 'apply') != bool(key):
                await update.effective_message.reply_text('استخدم spot_admin_review:أرقام أولاً. التطبيق يتطلب مفتاح النطاق الكامل.')
                return
            from capitalguard.application.services.spot_administrative_closure import NOTICE
            service = get_service(context, 'lifecycle_service', LifecycleService)
            result = await asyncio.to_thread(service.administrative_spot, tuple(map(int, raw_ids.split(','))),
                                             actor=update.effective_user.id, apply_key=key)
            lines = [f'إغلاق إداري Spot: {result["status"]}']
            if result.get('reason'):
                lines.append(result['reason'])
            if result['status'] == 'REVIEW_REQUIRED':
                lines.append(NOTICE)
                for rid, ref, state, _, _, bindings in result['rows']:
                    dest = ', '.join(f'{channel}/{post}' for channel, (_, post) in bindings)
                    lines.append(f'#{rid} · {ref or "—"} · {state} · {dest}')
                lines.append(f'/close_stale_recommendations spot_admin_apply:{raw_ids}:{result["key"]}')
            elif result['status'] in ('CLOSED', 'ALREADY_CLOSED'):
                lines.extend(f'#{rid} · {at}' for rid, at in result['rows'])
                lines.append('وقت قرار الإغلاق الإداري (UTC)، لا وقت عبور. تحقّق من وصول الإشعارات في القنوات الأصلية.')
            await update.effective_message.reply_text('\n'.join(lines))
            return
        ordered = re.fullmatch(r'spot_(review|apply):([1-9][0-9]{0,8})(?::([0-9a-f]{64}))?', arg)
        if ordered:
            action, rid, proof_key = ordered.groups()
            if (action == 'apply') != bool(proof_key):
                await update.effective_message.reply_text('استخدم spot_review:رقم للقراءة أولاً؛ التطبيق يتطلب مفتاح المراجعة الكامل.')
                return
            service = StaleRecommendationClosureService(get_service(context, 'lifecycle_service', LifecycleService))
            end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            result = await service.ordered_spot(int(rid), end=end, apply_key=proof_key)
            lines = [f'مصالحة Spot #{rid}: {result["status"]}']
            for field in ('ref', 'market', 'order_type', 'row_status', 'last_event', 'last_at', 'eligibility_at', 'reason'):
                if result.get(field) is not None:
                    lines.append(f'{field}: {result[field]}')
            if action == 'review' and result.get('proof_key'):
                lines.append('وجهات الإشعار المثبتة (القناة / منشور الإسناد):')
                lines.extend(f'{channel} / {post}' for channel, post in result['destinations'])
                lines.append('طباعة سوق مؤهلة، لا تنفيذ صفقة:')
                lines.extend(f'{kind} {target if target is not None else ""} · {at} UTC · {price} · agg {sequence}'
                             for kind, target, at, price, sequence in result['effects'])
                lines.append(f'/close_stale_recommendations spot_apply:{rid}:{result["proof_key"]}')
            await update.effective_message.reply_text('\n'.join(lines))
            return
        with independent_read_session() as session:
            if arg.startswith('after:') and arg[6:].isdecimal() and len(arg[6:]) <= 9:
                ids = list(session.scalars(select(Recommendation.id).where(
                    Recommendation.id > int(arg[6:]), Recommendation.status.in_((Status.PENDING, Status.ACTIVE)),
                ).order_by(Recommendation.id).limit(10)))
            elif arg.isdecimal() and len(arg) <= 9 and int(arg) > 0:
                ids = [int(arg)]
            else:
                await update.effective_message.reply_text('أرسل رقماً صالحاً أو after:رقم. لم تُعدّل أي توصية.')
                return
        service = StaleRecommendationClosureService(get_service(context, 'lifecycle_service', LifecycleService))
        end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        results = [(rid, await service.close_one(rid, end=end)) for rid in ids]
        lines = ['نتائج الإغلاق بالدليل التاريخي؛ لا إثبات لتنفيذ صفقة:']
        lines.extend(f'#{rid}: {result["status"]}' + (f' ({result["reason"]})' if result.get('reason') else '')
                     for rid, result in results)
        if not results:
            lines.append('لا توجد توصيات مفتوحة في هذه الصفحة.')
        elif arg.startswith('after:'):
            lines.append(f'للصفحة التالية: /close_stale_recommendations after:{ids[-1]}')
        await update.effective_message.reply_text('\n'.join(lines))
    except Exception as exc:
        log.warning('Verified recommendation review interrupted: %s', type(exc).__name__)
        await update.effective_message.reply_text('توقفت المراجعة قبل اكتمال الصفحة. تحقّق من حالة كل توصية قبل إعادة الطلب.')


async def ops_counters_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only, read-only. /ops_counters prints retry-queue, publication-delivery and silent-zero counters."""
    if not _is_admin(update.effective_chat.id):
        return
    import asyncio
    from capitalguard.application.services.historical_inspect_service import ops_counters
    from capitalguard.infrastructure.db.uow import session_scope

    def _run():
        with session_scope() as s:
            return ops_counters(s)
    try:
        text = await asyncio.to_thread(_run)
    except Exception as exc:
        log.warning("ops_counters failed: error_type=%s", type(exc).__name__)
        text = "تعذّرت قراءة عدّادات التشغيل (خطأ داخلي)؛ لم يتغير أي سجل، أعد المحاولة لاحقًا."
    await update.message.reply_text(text)


async def active_users_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only, read-only. /active_users [days] prints distinct active-user counts and the count a first alert on old
    NULL-market recommendations would reach. Numbers only."""
    if not _is_admin(update.effective_chat.id):
        return
    import asyncio
    from capitalguard.application.services.historical_inspect_service import active_user_counts
    from capitalguard.infrastructure.db.uow import session_scope
    try:
        days = int((context.args or ["30"])[0])
    except (TypeError, ValueError):
        days = 30

    def _run():
        with session_scope() as s:
            return active_user_counts(s, days=days)
    try:
        text = await asyncio.to_thread(_run)
    except Exception as exc:
        log.warning("active_users failed: error_type=%s", type(exc).__name__)
        text = "تعذّرت قراءة عدّ المستخدمين النشطين (خطأ داخلي)؛ لم يتغير أي سجل، أعد المحاولة لاحقًا."
    await update.message.reply_text(text)


async def watch_items_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only, read-only. /watch_items [n] lists the most recent WATCH items (ids, status, times, replay marker, newest event)."""
    if not _is_admin(update.effective_chat.id):
        return
    import asyncio
    from capitalguard.application.services.historical_inspect_service import watch_items
    from capitalguard.infrastructure.db.uow import session_scope
    try:
        n = int((context.args or ["10"])[0])
    except (TypeError, ValueError):
        n = 10

    def _run():
        with session_scope() as s:
            return watch_items(s, limit=n)
    try:
        text = await asyncio.to_thread(_run)
    except Exception as exc:
        log.warning("watch_items failed: error_type=%s", type(exc).__name__)
        text = "تعذّرت قراءة عناصر المراقبة (خطأ داخلي)؛ لم يتغير أي سجل، أعد المحاولة لاحقًا."
    await update.message.reply_text(text)


async def protection_counts_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only, read-only. /protection_counts prints counts of ACTIVE trades by profit-stop mode (no ids, no users)."""
    if not _is_admin(update.effective_chat.id):
        return
    import asyncio
    from capitalguard.application.services.historical_inspect_service import protection_counts
    from capitalguard.infrastructure.db.uow import session_scope

    def _run():
        with session_scope() as s:
            return protection_counts(s)
    try:
        text = await asyncio.to_thread(_run)
    except Exception as exc:
        log.warning("protection_counts failed: error_type=%s", type(exc).__name__)
        text = "تعذّرت قراءة عدّات الحماية (خطأ داخلي)؛ لم يتغير أي سجل، أعد المحاولة لاحقًا."
    await update.message.reply_text(text)


async def db_defaults_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only, read-only. /db_defaults compares the live column defaults of 7 columns with the migration values (SELECT only)."""
    if not _is_admin(update.effective_chat.id):
        return
    import asyncio
    from capitalguard.application.services.historical_inspect_service import db_defaults
    from capitalguard.infrastructure.db.uow import session_scope

    def _run():
        with session_scope() as s:
            return db_defaults(s)
    try:
        text = await asyncio.to_thread(_run)
    except Exception as exc:
        log.warning("db_defaults failed: error_type=%s", type(exc).__name__)
        text = "تعذّرت قراءة افتراضيات قاعدة البيانات (خطأ داخلي)؛ لم يتغير أي سجل، أعد المحاولة لاحقًا."
    await update.message.reply_text(text)


async def verify_gap_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only, read-only. /verify_gap [days] [limit] counts, per uncovered/partial verify check, how many stored
    receipts it would flag. SELECT only; the output is counts and receipt IDs only - no message text, no user data."""
    if not _is_admin(update.effective_chat.id):
        return
    import asyncio
    from capitalguard.application.services.historical_inspect_service import verify_gap
    from capitalguard.infrastructure.db.uow import session_scope

    def _arg(i: int, default: int, lo: int, hi: int) -> int:
        try:
            v = int((context.args or [])[i])
        except (IndexError, TypeError, ValueError):
            return default
        return max(lo, min(v, hi))

    days, limit = _arg(0, 7, 1, 30), _arg(1, 200, 1, 500)

    def _run():
        with session_scope() as s:
            return verify_gap(s, days=days, limit=limit)
    try:
        text = await asyncio.to_thread(_run)
    except Exception as exc:
        log.warning("verify_gap failed: error_type=%s", type(exc).__name__)
        text = "تعذّرت قراءة فجوات التحقق (خطأ داخلي)؛ لم يتغير أي سجل، أعد المحاولة لاحقًا."
    await update.message.reply_text(text)


async def verify_sample_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only, read-only. /verify_sample <check|norecord> [n] [days] prints a spread sample of flagged
    receipts: id, stored values and text numbers only (no words, no quotes), plus the alarm reason."""
    if not _is_admin(update.effective_chat.id):
        return
    import asyncio
    from capitalguard.application.services.historical_inspect_service import verify_sample
    from capitalguard.infrastructure.db.uow import session_scope

    args = context.args or []
    check = str(args[0]).strip().lower() if args else ""

    def _arg(i: int, default: int, lo: int, hi: int) -> int:
        try:
            v = int(args[i])
        except (IndexError, TypeError, ValueError):
            return default
        return max(lo, min(v, hi))

    n, days = _arg(1, 10, 1, 20), _arg(2, 7, 1, 30)

    def _run():
        with session_scope() as s:
            return verify_sample(s, check, n=n, days=days)
    try:
        text = await asyncio.to_thread(_run)
    except Exception as exc:
        log.warning("verify_sample failed: error_type=%s", type(exc).__name__)
        text = "تعذّرت قراءة عيّنة التحقق (خطأ داخلي)؛ لم يتغير أي سجل، أعد المحاولة لاحقًا."
    for i in range(0, len(text), 3800):
        await update.message.reply_text(text[i:i + 3800])


async def ops_status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner face: per-channel projection, coexistence, provider usage."""
    if not _is_admin(update.effective_chat.id):
        return
    import asyncio
    from capitalguard.application.services.owner_operations import owner_operations_text
    from capitalguard.infrastructure.db.uow import session_scope
    page = 1
    if context.args:
        try:
            page = max(1, int(context.args[0]))
        except (TypeError, ValueError):
            page = 1
    latest_quote = None
    feed_diagnosis = None
    try:
        from capitalguard.application.services.lifecycle_service import LifecycleService
        from capitalguard.interfaces.telegram.helpers import get_service
        alert = get_service(context, 'lifecycle_service', LifecycleService).alert_service
        latest = getattr(alert, 'latest_stream_quote', None)
        latest_quote = latest() if callable(latest) else None
    except Exception as exc:
        alert = None
        log.warning("ops_status stream quote unavailable: %s", type(exc).__name__)
    try:
        # Owner-only feed layer diagnosis; a failure here is declared
        # unavailable on the face, never silently dropped.
        diagnose = getattr(alert, 'feed_diagnostics', None)
        feed_diagnosis = diagnose() if callable(diagnose) else None
    except Exception as exc:
        log.warning("ops_status feed diagnosis unavailable: %s", type(exc).__name__)
    def _run():
        # Local copy: assigning feed_diagnosis itself here would make it
        # local to _run and the read above would raise UnboundLocalError,
        # taking the whole owner face down (reviewer HOLD 2026-12-29).
        diagnosis = feed_diagnosis
        with session_scope() as s:
            if isinstance(diagnosis, dict):
                try:
                    from capitalguard.infrastructure.observability.feed_evidence import (
                        load_evidence,
                    )
                    diagnosis = {**diagnosis,
                                 "durable_evidence": load_evidence(s)}
                except Exception as exc:
                    log.warning(
                        "ops_status durable feed evidence unavailable: %s",
                        type(exc).__name__)
            return owner_operations_text(
                s, page=page, latest_quote=latest_quote,
                feed_diagnosis=diagnosis)
    try:
        text = await asyncio.to_thread(_run)
    except Exception as exc:
        log.warning("ops_status failed: %s", type(exc).__name__)
        text = "تعذّرت قراءة حالة التشغيل؛ لم يتغير أي سجل، أعد المحاولة لاحقاً."
    from capitalguard.infrastructure.observability.handler_failure import (
        last_handler_failure_line,
    )
    text = text + "\n" + last_handler_failure_line()
    await update.message.reply_html(text)


async def owner_record_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner internal record, read-only, nothing deleted."""
    if not _is_admin(update.effective_chat.id):
        return
    import asyncio
    from capitalguard.application.services.owner_operations import owner_record_text
    from capitalguard.infrastructure.db.uow import session_scope
    page = 1
    if context.args:
        try:
            page = max(1, int(context.args[0]))
        except (TypeError, ValueError):
            page = 1
    def _run():
        with session_scope() as s:
            return owner_record_text(s, page=page)
    try:
        text = await asyncio.to_thread(_run)
    except Exception as exc:
        log.warning("owner_record failed: %s", type(exc).__name__)
        text = "تعذّرت قراءة السجل الداخلي؛ لم يتغير أي سجل، أعد المحاولة لاحقاً."
    await update.message.reply_html(text)


_OUTBOX_VERDICT_AR = {
    "sent_recorded": "ثبت وصوله وسُجل بلا إعادة إرسال",
    "resend_allowed": "ثبت عدم وصوله وسُمح بإعادة إرسال واحدة",
    "inconclusive": "غير محسوم، بقي مختوماً بلا إعادة إرسال",
    "abandoned": "تُرك بقرار المالك وسُجل",
    "not_uncertain": "ليس إرسالاً غير مؤكد، لم يتغير شيء",
}


async def outbox_uncertain_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner face: sealed uncertain sends awaiting reconciliation."""
    if not _is_admin(update.effective_chat.id):
        return
    import asyncio
    from capitalguard.application.services.outbox_reconciliation import (
        uncertain_deliveries,
    )
    from capitalguard.infrastructure.db.uow import session_scope
    def _run():
        with session_scope() as s:
            return uncertain_deliveries(s)
    try:
        rows = await asyncio.to_thread(_run)
    except Exception as exc:
        log.warning("outbox_uncertain failed: %s", type(exc).__name__)
        await update.message.reply_text(
            "تعذّرت قراءة الإرسالات غير المؤكدة؛ لم يتغير أي سجل.")
        return
    if not rows:
        await update.message.reply_text(
            "لا إرسالات غير مؤكدة مختومة الآن.")
        return
    lines = [f"إرسالات غير مؤكدة مختومة: {len(rows)}",
             "المطابقة من القناة: /outbox_reconcile",
             "التسوية اليدوية: /outbox_settle <الرقم> sent <رقم الرسالة> | resend | abandon"]
    for row in rows:
        lines.append(
            f"#{row['delivery_id']} {row['operation']} توصية "
            f"{row['recommendation_id']} محاولات {row['attempts']} "
            f"مطابقات سابقة {row['reconciliations']}")
    await update.message.reply_text("\n".join(lines)[:3800])


async def outbox_reconcile_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner trigger: reconcile sealed sends against the real channel."""
    if not _is_admin(update.effective_chat.id):
        return
    import asyncio
    from capitalguard.application.services.outbox_channel_reader import (
        reconcile_uncertain,
    )
    from capitalguard.infrastructure.db.uow import session_scope
    def _run():
        with session_scope() as s:
            verdicts = reconcile_uncertain(s, limit=50, force=True)
            s.commit()
            return verdicts
    try:
        verdicts = await asyncio.to_thread(_run)
    except Exception as exc:
        log.warning("outbox_reconcile failed: %s", type(exc).__name__)
        await update.message.reply_text(
            "تعذّرت مطابقة القناة؛ بقيت الإرسالات مختومة بلا إعادة إرسال.")
        return
    if not verdicts:
        await update.message.reply_text("لا إرسالات غير مؤكدة للمطابقة.")
        return
    lines = ["نتيجة مطابقة القناة:"]
    for v in verdicts:
        lines.append(
            f"#{v['delivery_id']} {v['operation']}: "
            f"{_OUTBOX_VERDICT_AR.get(v['verdict'], v['verdict'])}")
    await update.message.reply_text("\n".join(lines)[:3800])


async def outbox_settle_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner manual settlement when channel reconciliation is impossible."""
    if not _is_admin(update.effective_chat.id):
        return
    import asyncio
    args = context.args or []
    usage = ("الاستخدام: /outbox_settle <الرقم> sent <رقم الرسالة في القناة>"
             " أو /outbox_settle <الرقم> resend أو /outbox_settle <الرقم> abandon")
    try:
        delivery_id = int(args[0])
        decision = {"sent": "confirmed_sent", "resend": "resend",
                    "abandon": "abandon"}[args[1]]
        message_id = int(args[2]) if decision == "confirmed_sent" else None
    except (IndexError, KeyError, TypeError, ValueError):
        await update.message.reply_text(usage)
        return
    from capitalguard.application.services.outbox_reconciliation import (
        manual_settle,
    )
    from capitalguard.infrastructure.db.models import PublicationDelivery
    from capitalguard.infrastructure.db.uow import session_scope
    actor = f"owner:{update.effective_chat.id}"
    def _run():
        with session_scope() as s:
            row = s.query(PublicationDelivery).filter_by(
                id=delivery_id).one_or_none()
            if row is None:
                return "missing"
            verdict = manual_settle(
                s, row, decision=decision, actor=actor,
                message_id=message_id)
            s.commit()
            return verdict
    try:
        verdict = await asyncio.to_thread(_run)
    except Exception as exc:
        log.warning("outbox_settle failed: %s", type(exc).__name__)
        await update.message.reply_text(
            "تعذّرت التسوية؛ لم يتغير أي سجل.")
        return
    if verdict == "missing":
        await update.message.reply_text("لا إرسال بهذا الرقم.")
        return
    await update.message.reply_text(
        f"#{delivery_id}: {_OUTBOX_VERDICT_AR.get(verdict, verdict)}")


async def ops_drill_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only G acceptance drill: inject a designed, reversible
    operational failure (accumulated/stuck/price_stream) or clean it up.
    The real sweep then alarms through the normal pipeline, labelled as
    a drill; no recommendation or financial data is created."""
    if not _is_admin_private_user(update):
        if update.message:
            await update.message.reply_html(pf.admin_only_refusal())
        return
    import asyncio
    from capitalguard.application.services.owner_operations import (
        DRILL_KINDS, inject_drill, sweep, wake_outbox)
    from capitalguard.infrastructure.db.uow import session_scope
    kind = str(context.args[0]).strip().lower() if context.args else ""
    if kind not in DRILL_KINDS:
        await update.message.reply_html(
            "تمرين قبول الإنذار التشغيلي — اختر نوعاً واحداً:\n"
            "• <code>/ops_drill accumulated</code> إسقاط متراكم تجاوز حد مساره\n"
            "• <code>/ops_drill stuck</code> أقدم عنصر طابور عالق بلا تقدم\n"
            "• <code>/ops_drill price_stream</code> تعطل بث السعر\n"
            "• <code>/ops_drill cleanup</code> إزالة أثر التمرين\n"
            "الإنذار يصلك هنا موسوماً تمريناً، ولا تُنشأ توصية ولا بيانات مالية.")
        return
    def _run():
        with session_scope() as s:
            result = inject_drill(s, kind)
            swept = sweep(s) if result.get("ok") and kind != "cleanup" else None
            return result, swept
    try:
        result, swept = await asyncio.to_thread(_run)
        wake_outbox()  # after commit: first alarm picked up now
    except Exception as exc:
        log.warning("ops_drill failed: %s", type(exc).__name__)
        await update.message.reply_html(
            "تعذّر تنفيذ تمرين القبول؛ لم يُحقن شيء، أعد المحاولة لاحقاً.")
        return
    if not result.get("ok"):
        await update.message.reply_html(
            "تعذّر تنفيذ تمرين القبول؛ تحقق من إعداد محادثة المالك ثم أعد المحاولة.")
        return
    if kind == "cleanup":
        await update.message.reply_html(
            f"أُزيل أثر التمرين ({result.get('cleaned', 0)} صف حقن)؛ "
            "سجل الإنذار الموسوم تمريناً باقٍ كما هو.")
        return
    await update.message.reply_html(
        "حُقن فشل التمرين المصمم وجرى المسح التشغيلي؛ "
        "الإنذار العربي الموسوم تمريناً يصلك هنا فوراً، "
        "والتكرار المتميز داخل الساعة يُجمع لا يُغرقك. "
        "لإزالة الأثر: <code>/ops_drill cleanup</code>")


async def _owner_ops_sweep_job(context) -> None:
    """Scheduled ops sweep: immediate alarms, hourly grouping, periodic summary."""
    import asyncio
    from capitalguard.application.services.owner_operations import sweep, wake_outbox
    from capitalguard.infrastructure.db.uow import session_scope
    def _run():
        with session_scope() as s:
            return sweep(s)
    try:
        await asyncio.to_thread(_run)
        wake_outbox()  # after commit: first alarm picked up now
    except Exception as exc:
        log.warning("owner ops sweep failed: %s", type(exc).__name__)


ADMIN_COMMAND_NAMES = (
    "admin", "ops_status", "owner_record", "ops_drill", "close_stale_recommendations", "ops_counters", "active_users",
    "watch_items", "protection_counts", "db_defaults", "verify_gap",
    "verify_sample", "golden_replay_audit", "golden_replay_mae",
    "extracteval", "charteval", "grantaccess", "makeanalyst", "revokeaccess",
    "grantalpha", "setplan", "planusage", "backup", "purge_forwarded",
    "inspect_receipt", "outbox_uncertain", "outbox_reconcile",
    "outbox_settle",
)


async def _admin_only_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Explicit refusal for an admin command from a non-owner: never silence
    and never a misleading «unknown command»."""
    if update.message:
        await update.message.reply_html(pf.admin_only_refusal())


def register_admin_commands(app: Application) -> None:
    """تسجيل جميع أوامر المشرف."""
    if not getattr(settings, "TELEGRAM_ADMIN_CHAT_ID", None):
        log.warning("TELEGRAM_ADMIN_CHAT_ID not set. Admin commands unavailable.")
        app.add_handler(CommandHandler(list(ADMIN_COMMAND_NAMES), _admin_only_reply,
                                       filters=filters.ChatType.PRIVATE))
        return

    # لوحة الإدارة — نقطة دخول واحدة قابلة للاكتشاف
    app.add_handler(CommandHandler("admin", admin_panel_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("ops_status", ops_status_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("owner_record", owner_record_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("ops_drill", ops_drill_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("outbox_uncertain", outbox_uncertain_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("outbox_reconcile", outbox_reconcile_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("outbox_settle", outbox_settle_cmd, filters=admin_filter))
    _jq = getattr(app, "job_queue", None)
    if _jq is not None:
        _jq.run_repeating(_owner_ops_sweep_job, interval=60, first=30,
                          name="owner-ops-sweep", job_kwargs={"max_instances": 1})
    app.add_handler(CommandHandler("close_stale_recommendations", close_stale_recommendations_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("ops_counters", ops_counters_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("active_users", active_users_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("watch_items", watch_items_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("protection_counts", protection_counts_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("db_defaults", db_defaults_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("verify_gap", verify_gap_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("verify_sample", verify_sample_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("golden_replay_audit", golden_replay_audit_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("golden_replay_mae", golden_replay_mae_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("extracteval", extract_eval_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("charteval", chart_eval_cmd, filters=admin_filter))
    app.add_handler(MessageHandler(filters.PHOTO & filters.CaptionRegex(r"^/charteval\b") & admin_filter, chart_eval_cmd))
    app.add_handler(MessageHandler(filters.Document.ALL & filters.CaptionRegex(r"^/extracteval\b") & admin_filter, extract_eval_cmd))

    # أوامر إدارة المستخدمين
    app.add_handler(CommandHandler("grantaccess", grant_access_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("makeanalyst", make_analyst_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("revokeaccess", revoke_access_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("grantalpha", grant_alpha_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("setplan", set_plan_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("planusage", plan_usage_cmd, filters=admin_filter))

    # أوامر النسخ الاحتياطي
    app.add_handler(CommandHandler("backup", cmd_backup, filters=admin_filter))
    app.add_handler(CommandHandler("purge_forwarded", purge_forwarded_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("inspect_receipt", inspect_receipt_cmd, filters=admin_filter))

    # استلام ملف .sql/.sql.gz لطلب الاسترجاع (Step 1)
    # Only a .sql or .sql.gz file belongs to the restore flow. Any other admin document must fall through to the
    # later handlers of group 0 (PTB runs the FIRST matching handler per group, so a broader filter swallowed every
    # admin document, a forwarded one included, and answered nothing). The name test is the same one the handler
    # itself applies (_restore_upload_suffix), so the restore path is unchanged for .sql uploads.
    app.add_handler(
        MessageHandler(
            _RestoreDumpUploadFilter() & admin_filter,
            handle_restore_document,
        )
    )

    # ✅ BUG-R1 FIX: معالج زرَّي التأكيد/الإلغاء (Step 2)
    app.add_handler(
        CallbackQueryHandler(
            handle_restore_confirmation,
            pattern=rf"^({_CB_CONFIRM_RESTORE}|{_CB_CANCEL_RESTORE})$",
        )
    )

    # Non-owners typing an admin command get the explicit refusal above,
    # registered after the owner handlers in the same group.
    # One refusal handler after every admin handler: PTB runs the first
    # match per group, so the owner reaches the admin handler and every
    # other private user gets the explicit Arabic refusal, never silence.
    app.add_handler(CommandHandler(list(ADMIN_COMMAND_NAMES), _admin_only_reply,
                                   filters=filters.ChatType.PRIVATE))
    log.info("Admin commands registered (filter: numeric admin id, private chat).")
#--- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/interfaces/telegram/admin_commands.py ---
