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
from capitalguard.infrastructure.db.backup_service import BackupError, BackupService
from capitalguard.config import settings

log = logging.getLogger(__name__)

ADMIN_USERNAMES = [
    u.strip()
    for u in (os.getenv("ADMIN_USERNAMES") or "").split(",")
    if u.strip()
]
admin_filter = filters.User(username=ADMIN_USERNAMES)

# Callback data constants
_CB_CONFIRM_RESTORE = "admin:confirm_restore"
_CB_CANCEL_RESTORE  = "admin:cancel_restore"


# ─────────────────────────────────────────────────────────────────
# Discoverable administration panel
# ─────────────────────────────────────────────────────────────────

async def admin_panel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the complete administrator command surface in one place."""
    if not _is_admin(update.effective_chat.id):
        return
    text = (
        "<b>🛠️ CapitalGuard Admin Panel</b>\n\n"
        "<b>Users & Roles</b>\n"
        "<code>/grantaccess &lt;telegram_user_id&gt;</code> — منح الوصول\n"
        "<code>/revokeaccess &lt;telegram_user_id&gt;</code> — سحب الوصول\n"
        "<code>/makeanalyst &lt;telegram_user_id&gt;</code> — ترقية إلى محلل\n"
        "<code>/grantalpha &lt;telegram_user_id&gt; &lt;FEATURES&gt;</code> — منح Alpha مجاني\n\n"
        "<b>Historical Intake</b>\n"
        "أرسل أي Forward من قناة إلى الخاص — اكتشاف وتدقيق تلقائي\n"
        "<code>/historical_forward_start &lt;channel_code&gt;</code> — فتح دفعة إعادة توجيه\n"
        "<code>/historical_forward_one &lt;channel_code&gt;</code> — استقبال رسالة واحدة\n"
        "<code>/historical_channels</code> — عرض أكواد القنوات ومعرّفات Telegram\n"
        "<code>/historical_forward_status</code> — عرض حالة الدفعة الحالية\n"
        "<code>/historical_forward_finish</code> — إنشاء Dry-Run للمراجعة\n"
        "<code>/historical_forward_review BATCH approve|reject</code> — قرار المالك قبل الإدخال\n"
        "<code>/historical_forward_ingest BATCH</code> — إدخال Evidence بعد الاعتماد\n"
        "<code>/historical_forward_cancel</code> — إلغاء staging دون إدخال\n\n"
        "<b>Operations</b>\n"
        "<code>/backup</code> — إنشاء وإرسال نسخة احتياطية\n"
        "إرسال ملف <code>.sql</code> — بدء الاسترجاع بعد تأكيد مزدوج\n\n"
        "<b>Safety</b>\n"
        "الاسترجاع لا يبدأ قبل زر التأكيد، ويجب إيقاف الخدمات قبل استرجاع قاعدة الإنتاج.\n\n"
        "<b>Audit</b>\n"
        "راجع Railway Deploy Logs وHealth وMetrics بعد أي عملية حساسة."
    )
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
    if not context.args:
        await update.message.reply_text("Usage: /grantaccess <user_id>")
        return
    try:
        target_user_id = int(context.args[0])
        user_repo = UserRepository(db_session)
        target_user = user_repo.find_by_telegram_id(target_user_id)
        if not target_user:
            await update.message.reply_text(f"User {target_user_id} not found.")
            return
        if target_user.is_active:
            await update.message.reply_text(f"User {target_user_id} already active.")
            return
        target_user.is_active = True
        await update.message.reply_text(f"✅ Access granted to {target_user_id}.")
        log.info(f"Admin granted access to {target_user_id}.")
    except (ValueError, IndexError):
        await update.message.reply_text("Invalid User ID.")
    except Exception as e:
        log.error("grant_access_cmd failed (%s)", type(e).__name__)
        await update.message.reply_text("An error occurred.")


@uow_transaction
async def make_analyst_cmd(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    db_session,
    db_user=None,
    **kwargs,
):
    """Admin Command: ترقية مستخدم إلى محلل."""
    if not context.args:
        await update.message.reply_text("Usage: /makeanalyst <user_id>")
        return
    try:
        target_user_id = int(context.args[0])
        user_repo = UserRepository(db_session)
        target_user = user_repo.find_by_telegram_id(target_user_id)
        if not target_user:
            await update.message.reply_text(f"User {target_user_id} not found.")
            return
        if target_user.user_type == UserType.ANALYST:
            await update.message.reply_text(f"User {target_user_id} is already analyst.")
            return
        target_user.user_type = UserType.ANALYST.value
        await update.message.reply_text(f"✅ User {target_user_id} promoted to Analyst.")
        log.info(f"Admin promoted {target_user_id} to Analyst.")
    except (ValueError, IndexError):
        await update.message.reply_text("Invalid User ID.")
    except Exception as e:
        log.error("make_analyst_cmd failed (%s)", type(e).__name__)
        await update.message.reply_text("An error occurred.")


@uow_transaction
async def revoke_access_cmd(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    db_session,
    db_user=None,
    **kwargs,
):
    """Admin Command: سحب حق الوصول."""
    if not context.args:
        await update.message.reply_text("Usage: /revokeaccess <user_id>")
        return
    try:
        target_user_id = int(context.args[0])
        user_repo = UserRepository(db_session)
        target_user = user_repo.find_by_telegram_id(target_user_id)
        if not target_user:
            await update.message.reply_text(f"User {target_user_id} not found.")
            return
        if not target_user.is_active:
            await update.message.reply_text(f"User {target_user_id} already inactive.")
            return
        target_user.is_active = False
        await update.message.reply_text(f"❌ Access revoked for {target_user_id}.")
        log.info(f"Admin revoked access for {target_user_id}.")
    except (ValueError, IndexError):
        await update.message.reply_text("Invalid User ID.")
    except Exception as e:
        log.error("revoke_access_cmd failed (%s)", type(e).__name__)
        await update.message.reply_text("An error occurred.")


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
        await update.message.reply_text("Usage: /grantalpha <telegram_user_id> <FEATURE1,FEATURE2> [key=...]")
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
            f"✅ Alpha grant recorded (zero cost).\nFeatures: {', '.join(grant.feature_code for grant in grants)}"
        )
    except (ValueError, IndexError) as exc:
        log.warning("grant_alpha_cmd invalid input (%s)", type(exc).__name__)
        await update.message.reply_text("⚠️ Invalid Alpha grant. Check the arguments.")
    except Exception as exc:
        log.error("grant_alpha_cmd failed (%s)", type(exc).__name__)
        await update.message.reply_text("❌ تعذر تسجيل منح Alpha. لم يتم تحصيل أي مبلغ.")


# ─────────────────────────────────────────────────────────────────
# Backup command
# ─────────────────────────────────────────────────────────────────

def _is_admin(chat_id) -> bool:
    """تحقق مركزي من صلاحية المدير."""
    admin_id = getattr(settings, "TELEGRAM_ADMIN_CHAT_ID", None)
    if not admin_id:
        return False
    return str(chat_id) == str(admin_id)


def _safe_failure_label(exc: BaseException) -> str:
    """Generic, secret-free failure label: exception type, plus the fixed BackupError text and exit code."""
    if isinstance(exc, BackupError):
        code = f" (code {exc.returncode})" if isinstance(exc.returncode, int) else ""
        return f"BackupError: {exc}{code}"
    return type(exc).__name__


async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Admin Command: /backup — إنشاء نسخة احتياطية يدوية وإرسالها.
    ✅ BUG-B6 FIX: يستخدم BackupService.send_backup_to_telegram() (async بالكامل).
    """
    if not _is_admin(update.effective_chat.id):
        return

    await update.message.reply_text(
        "⏳ جاري إنشاء النسخة الاحتياطية من Supabase...\n"
        "قد يستغرق ذلك بضع ثوانٍ."
    )

    try:
        backup_path = await BackupService.create_backup()

        token    = getattr(settings, "TELEGRAM_BOT_TOKEN", None)
        admin_id = getattr(settings, "TELEGRAM_ADMIN_CHAT_ID", None)

        # ✅ BUG-B6 FIX: الإرسال عبر BackupService (async + fحص الحجم)
        sent = await BackupService.send_backup_to_telegram(
            backup_path=backup_path,
            token=token,
            admin_id=str(admin_id),
            caption="✅ نسخة احتياطية يدوية — CapitalGuard (Supabase)",
        )

        if sent:
            await update.message.reply_text("✅ تم إنشاء النسخة الاحتياطية وإرسالها بنجاح.")
        else:
            import os
            file_size_mb = os.path.getsize(backup_path) / 1024 / 1024
            await update.message.reply_text(
                f"✅ تم إنشاء النسخة الاحتياطية.\n"
                f"⚠️ حجم الملف ({file_size_mb:.1f} MB) كبير للإرسال عبر تيليجرام.\n"
                f"الملف محفوظ على السيرفر: `{backup_path}`",
                parse_mode="Markdown",
            )

    except Exception as e:
        log.error("cmd_backup failed (%s)", type(e).__name__)
        await update.message.reply_text(
            f"❌ فشل إنشاء النسخة الاحتياطية.\n<code>{html.escape(_safe_failure_label(e))}</code>",
            parse_mode="HTML",
        )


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
    if not _is_admin(update.effective_chat.id):
        return

    doc = update.message.document
    if not doc or not doc.file_name or not doc.file_name.endswith(".sql"):
        return

    # تنزيل الملف أولاً
    await update.message.reply_text("⏳ جاري تنزيل الملف...")
    try:
        file = await context.bot.get_file(doc.file_id)
        os.makedirs("backups", exist_ok=True)
        download_path = f"backups/restore_{doc.file_name}"
        await file.download_to_drive(download_path)
    except Exception as e:
        log.error("handle_restore_document: download failed (%s)", type(e).__name__)
        await update.message.reply_text("❌ فشل تنزيل الملف.")
        return

    # ✅ BUG-R1 FIX: حفظ المسار في user_data لاستخدامه عند التأكيد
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
        f"الملف: <code>{doc.file_name}</code> ({file_size_mb:.1f} MB)\n\n"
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
        context.user_data.pop("pending_restore_path", None)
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
            await query.message.reply_text(
                "✅ <b>تمت عملية الاسترجاع بنجاح.</b>\n\n"
                f"الملف المُستخدم: <code>{file_name}</code>\n\n"
                "⚠️ يُنصح بإعادة تشغيل الخدمات للتأكد من تحميل البيانات الجديدة.",
                parse_mode="HTML",
            )
            log.info(f"Admin completed restore from: {download_path}")
        except Exception as e:
            log.error("handle_restore_confirmation: restore failed (%s)", type(e).__name__)
            await query.message.reply_text(
                f"❌ <b>فشل الاسترجاع.</b>\n<code>{html.escape(_safe_failure_label(e))}</code>",
                parse_mode="HTML",
            )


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


_EVAL_TASKS: set = set()


_EVAL_JOB_MARGIN = 120.0   # whole-job ceiling = per-item hard timeout x items + margin; partial results survive any abort
_EVAL_STEP_TIMEOUT = 60.0  # one Telegram delivery step; a hung send aborts loudly instead of stalling silently


async def _deliver_step(step: str, send, retries: int = 1) -> None:
    """One Telegram delivery step with a hard timeout. A flood-wait (RetryAfter) is waited out and retried once.
    Raises _DeliveryError naming the step so the failure notice can say exactly which step failed."""
    import asyncio
    for attempt in range(retries + 1):
        try:
            await asyncio.wait_for(send(), timeout=_EVAL_STEP_TIMEOUT)
            return
        except asyncio.TimeoutError:
            raise _DeliveryError(step, "timeout")
        except Exception as exc:
            wait = getattr(exc, "retry_after", None)
            if wait is not None and attempt < retries:
                try:
                    delay = float(getattr(wait, "total_seconds", lambda: wait)())
                except (TypeError, ValueError):
                    delay = 5.0
                log.warning("extract eval step %s flood-wait %.0fs, retrying", step, delay)
                await asyncio.sleep(min(delay, 30.0))
                continue
            raise _DeliveryError(step, type(exc).__name__)


class _DeliveryError(Exception):
    def __init__(self, step: str, reason: str):
        super().__init__(f"{step}: {reason}")
        self.step, self.reason = step, reason


async def _run_extract_eval(message, items) -> None:
    """Background, read-only: reads the given texts with the single-truth reader and replies a counts summary plus a JSON file.
    Every phase is logged and bounded. Items are bounded one by one inside evaluate(); an overall abort still delivers
    the partial results. A delivery failure names the failed step and what was already delivered."""
    import asyncio
    import io
    import time
    import json as _json
    from capitalguard.application.services import single_truth_eval as ev
    started = time.monotonic()
    n = min(len(items), ev.MAX_ITEMS)
    log.info("extract eval started: %d item(s)", len(items))
    sink: list = []
    inflight: list = []
    journal = ev.open_journal(ids=[str(i.get('id')) for i in items])
    checkpoint = None
    if (getattr(getattr(message, "chat", None), "type", None) == "private"
            and _is_admin(getattr(message, "chat_id", None))):
        import secrets
        from capitalguard.application.services.eval_checkpoints import Checkpoints
        checkpoint = Checkpoints(message, secrets.token_hex(6), [str(i.get('id')) for i in items]).start()
    aborted = None
    out = None
    try:
        try:
            out = await asyncio.wait_for(ev.evaluate(items, sink=sink, journal=journal, inflight=inflight, progress=checkpoint.submit if checkpoint else None), timeout=ev.ITEM_TIMEOUT * n + _EVAL_JOB_MARGIN)
        except asyncio.TimeoutError:
            aborted = "job_timeout"
            log.warning("extract eval whole-job timeout after %.0fs with %d/%d item(s) done", time.monotonic() - started, len(sink), n)
        except asyncio.CancelledError:
            log.warning("extract eval cancelled with %d/%d item(s) done", len(sink), n)
            raise
        if out is None:
            full = ev.account_for_all(items, list(sink), inflight)
            out = {"results": full, "summary": ev.summarize(full, max(0, len(items) - n), aborted)}
        log.info("extract eval reads done in %.0fs: %s", time.monotonic() - started, out["summary"])
    except ev.ReaderDisabled:
        await _safe_reply(message, "The single-truth reader is disabled (SINGLE_TRUTH_READER_ENABLED is not 1 on the AI service).")
        return
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("extract eval failed: %s", type(exc).__name__)
        await _safe_reply(message, "The extraction evaluation failed (see the server log). Nothing was changed.")
        return
    finally:
        if checkpoint:
            await checkpoint.close()
    delivered = []
    try:
        data = _json.dumps(out["results"], ensure_ascii=False, indent=1).encode("utf-8")
        await _deliver_step("summary", lambda: message.reply_text(ev.format_summary(out["summary"]), do_quote=True))
        delivered.append("summary")
        log.info("extract eval summary delivered")
        await _deliver_step("results document", lambda: message.reply_document(document=io.BytesIO(data), filename="extracteval_results.json", do_quote=True))
        delivered.append("results document")
        log.info("extract eval results document delivered")
        chunks = ev.format_result_chunks(out["results"])
        for k, chunk in enumerate(chunks, 1):
            await _deliver_step(f"result lines {k}/{len(chunks)}", lambda c=chunk: message.reply_text(c, do_quote=True))
        log.info("extract eval done: %d chunk(s) delivered in %.0fs", len(chunks), time.monotonic() - started)
    except _DeliveryError as exc:
        log.warning("extract eval delivery failed at step '%s' (%s); delivered so far: %s", exc.step, exc.reason, ", ".join(delivered) or "nothing")
        await _safe_reply(message, f"The evaluation finished but delivery failed at step '{exc.step}' ({exc.reason}). Already delivered: {', '.join(delivered) or 'nothing'}. The finished rows are kept in a private server-side journal. Nothing was changed.")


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
    if getattr(update.effective_chat, "type", None) != "private":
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
        from capitalguard.application.services import single_truth_eval as _ev
        dups = _ev.duplicate_ids(items)
        if dups:
            await msg.reply_text(f"Duplicate ids in the file ({len(dups)}): the ids must be unique. Nothing was read.", do_quote=True)
            return
        task = asyncio.get_running_loop().create_task(_run_extract_eval(msg, items))
        _EVAL_TASKS.add(task)
        task.add_done_callback(_EVAL_TASKS.discard)
        await msg.reply_text(f"Reading {len(items)} message(s) in the background. Read-only; the summary will arrive here.", do_quote=True)
    finally:
        _EVAL_TASKS.discard("PENDING")


def register_admin_commands(app: Application) -> None:
    """تسجيل جميع أوامر المشرف."""
    if not ADMIN_USERNAMES:
        log.warning("ADMIN_USERNAMES not set. Admin commands unavailable.")
        return

    # لوحة الإدارة — نقطة دخول واحدة قابلة للاكتشاف
    app.add_handler(CommandHandler("admin", admin_panel_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("golden_replay_audit", golden_replay_audit_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("extracteval", extract_eval_cmd, filters=admin_filter))
    app.add_handler(MessageHandler(filters.Document.ALL & filters.CaptionRegex(r"^/extracteval\b") & admin_filter, extract_eval_cmd))

    # أوامر إدارة المستخدمين
    app.add_handler(CommandHandler("grantaccess", grant_access_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("makeanalyst", make_analyst_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("revokeaccess", revoke_access_cmd, filters=admin_filter))
    app.add_handler(CommandHandler("grantalpha", grant_alpha_cmd, filters=admin_filter))

    # أوامر النسخ الاحتياطي
    app.add_handler(CommandHandler("backup", cmd_backup, filters=admin_filter))

    # استلام ملف .sql لطلب الاسترجاع (Step 1)
    app.add_handler(
        MessageHandler(filters.Document.ALL & admin_filter, handle_restore_document)
    )

    # ✅ BUG-R1 FIX: معالج زرَّي التأكيد/الإلغاء (Step 2)
    app.add_handler(
        CallbackQueryHandler(
            handle_restore_confirmation,
            pattern=rf"^({_CB_CONFIRM_RESTORE}|{_CB_CANCEL_RESTORE})$",
        )
    )

    log.info(f"Admin commands registered for: {ADMIN_USERNAMES}")
#--- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/interfaces/telegram/admin_commands.py ---
