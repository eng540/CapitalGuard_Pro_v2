"""Surface 7 v2: the remaining raw-failure remnants, in Arabic only.

Three proven paths carried internal vocabulary to a face:
1. the conditional first-AI-read review path printed the stored failure
   class in parentheses (the mixed-case ``AiProviderError`` slipped past
   the code stripper) on the single-result card;
2. owner admin commands printed exception class names, raw purge refusals,
   raw backup/restore failure text, and the inspect/ops surfaces printed
   stored failure classes/reasons/codes raw;
3. the Web owner preview stored ``str(exc)`` in the historical preview and
   projected it whole into the openable extraction evidence.

Every known cause is named in Arabic, an unknown one gets an honest
generic Arabic line, and no class name, code, or exception text is shown.
"""
import asyncio
import json
import re
from contextlib import contextmanager
from types import SimpleNamespace as NS

import pytest

# --- 1. first-AI-read review path -------------------------------------------

from capitalguard.application.services.historical_ai_first_adapter import review_reason_lines
from capitalguard.application.services.historical_single_truth import review_reasons_ar


@pytest.mark.parametrize("failure_class,arabic", [
    ("AiProviderError", "خدمة قراءة الذكاء الاصطناعي كانت غير متاحة"),
    ("AI_PROVIDER_RATE_LIMITED", "مشغولة مؤقتًا"),
    ("AI_DEADLINE", "انتهت مهلة قراءة الذكاء الاصطناعي"),
    ("AI_MALFORMED_OUTPUT", "بصيغة غير صالحة"),
    ("AI_NOT_CONFIGURED", "غير مهيأ"),
    ("SomeFutureFailure", "تعذّر إكمال القراءة"),
])
def test_review_lines_name_the_failure_class_in_arabic_never_raw(failure_class, arabic):
    rec = {"mode": "AI_FIRST", "outcome": "PROVIDER_FAILURE", "failure_class": failure_class,
           "needs_review": True, "unresolved_reasons": [failure_class],
           "contract": {"missing": ["asset", "side", "entry"], "conflicting": [], "fields": {}}}
    lines = review_reason_lines(rec)
    joined = "\n".join(lines)
    assert arabic in joined
    assert failure_class not in joined and "PROVIDER_FAILURE" not in joined
    # The same lines reach the card through the single-truth conduit.
    assert review_reasons_ar(rec) == lines


def test_review_lines_still_name_a_known_field_in_arabic():
    rec = {"mode": "AI_FIRST", "outcome": "AI_PARSED", "failure_class": None,
           "contract": {"missing": ["stop_loss"], "conflicting": [], "fields": {}},
           "final_reading": {"asset": "BTCUSDT", "side": "LONG", "entry": "100",
                             "stop_loss": None, "targets": [{"price": "110"}]}}
    lines = review_reason_lines(rec)
    assert any("حقل ناقص (وقف الخسارة)" in line for line in lines)
    assert "stop_loss" not in "\n".join(lines)


def test_single_truth_review_lines_name_fields_in_arabic_never_raw():
    rec = {"mode": "SINGLE_TRUTH", "reasons": [
        {"code": "MISSING", "field": "stop_loss"},
        {"code": "GEOMETRY", "field": "reading"},
        {"code": "SCHEMA", "field": "AiProviderError"},
    ]}
    lines = review_reasons_ar(rec)
    joined = "\n".join(lines)
    assert "حقل ناقص في القراءة (وقف الخسارة)" in joined
    assert "stop_loss" not in joined and "reading" not in joined and "AiProviderError" not in joined


# --- 2. owner admin commands + inspect/ops ----------------------------------

from capitalguard.interfaces.telegram import admin_commands as ac
from capitalguard.infrastructure.db import backup_service as bs
from capitalguard.application.services.historical_inspect_service import failure_ar, inspect_receipt


@pytest.mark.parametrize("message", sorted(ac._BACKUP_FAILURE_AR))
def test_every_fixed_backup_failure_text_is_named_in_arabic(message):
    label = ac._safe_failure_label(bs.BackupError(message, 7))
    assert not re.search(r"[A-Za-z]", label.replace("رمز خروج الأداة: 7", ""))
    assert message not in label and "BackupError" not in label
    assert "رمز خروج الأداة: 7" in label


def test_unknown_backup_or_generic_failure_is_generic_arabic():
    assert ac._safe_failure_label(bs.BackupError("some new internal text")) == "تعذّر داخلي في أداة النسخ الاحتياطي"
    assert ac._safe_failure_label(ValueError("secret detail")) == "خطأ داخلي غير متوقع"


@pytest.mark.parametrize("refusal,arabic", [
    ("COUNT_CHANGED: dry run 12, now 9", "تغيّر العدد منذ الجرد"),
    ("BACKUP_EXISTS: bk_20261221_x", "نسخة احتياطية سابقة بنفس الاسم"),
    ("BACKUP_COUNT_MISMATCH: bk_20261221_x", "لا يطابق الجرد"),
    ("NOT_ZERO_AFTER_DELETE", "لم تصل الأعداد إلى صفر"),
    ("INVALID_SOURCE_POST", "المنشور المحدد غير صالح"),
    ("AMBIGUOUS_SOURCE_MESSAGE_ID: use exact channel:message", "لا يحدد منشورًا واحدًا"),
    ("AMBIGUOUS_STUDY_SCOPE", "دراسة واحدة موثّقة"),
    ("MULTIPLE_RECEIPTS_FOR_SOURCE_POST", "أكثر من إيصال"),
    ("EXACT_PREVIEW_REQUIRED", "يلزم جرد دقيق"),
    ("SCOPE_CHANGED: run an exact dry run again", "تغيّر نطاق الحذف"),
    ("NOTHING_TO_PURGE", "لا شيء مطابقًا للحذف"),
    ("SOME_FUTURE_REFUSAL: detail", "رفضت العملية لسبب داخلي"),
])
def test_purge_refusals_are_arabic_never_the_raw_code(refusal, arabic):
    text = ac._purge_abort_ar(Exception(refusal))
    assert arabic in text and "لم يُحذف شيء" in text or "لم يتغير شيء" in text
    assert refusal.split(":")[0] not in text and "bk_20261221_x" not in text


def test_purge_count_changed_keeps_the_counts():
    text = ac._purge_abort_ar(Exception("COUNT_CHANGED: dry run 12, now 9"))
    assert "12" in text and "9" in text


class _Msg:
    def __init__(self):
        self.sent = []

    async def reply_text(self, text, **kw):
        self.sent.append(text)


@contextmanager
def _fake_scope():
    yield None


@pytest.mark.parametrize("cmd_name,svc_name,operation", [
    ("ops_counters_cmd", "ops_counters", "عدّادات التشغيل"),
    ("active_users_cmd", "active_user_counts", "عدّ المستخدمين النشطين"),
    ("watch_items_cmd", "watch_items", "عناصر المراقبة"),
    ("protection_counts_cmd", "protection_counts", "عدّات الحماية"),
    ("db_defaults_cmd", "db_defaults", "افتراضيات قاعدة البيانات"),
    ("verify_sample_cmd", "verify_sample", "عيّنة التحقق"),
])
def test_admin_read_commands_fail_in_arabic_without_class_name(monkeypatch, cmd_name, svc_name, operation):
    import capitalguard.application.services.historical_inspect_service as svc
    import capitalguard.infrastructure.db.uow as uow
    monkeypatch.setattr(ac, "_is_admin", lambda cid: True)
    monkeypatch.setattr(uow, "session_scope", _fake_scope)

    def _boom(*a, **k):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(svc, svc_name, _boom)
    msg = _Msg()
    upd = NS(effective_chat=NS(id=1), message=msg)
    asyncio.run(getattr(ac, cmd_name)(upd, NS(args=[])))
    assert len(msg.sent) == 1
    assert operation in msg.sent[0] and "خطأ داخلي" in msg.sent[0] and "أعد المحاولة" in msg.sent[0]
    assert "RuntimeError" not in msg.sent[0] and "secret detail" not in msg.sent[0]


@pytest.mark.parametrize("value,arabic", [
    ("AiProviderError", "خدمة قراءة الذكاء الاصطناعي غير متاحة"),
    ("AI_PROVIDER_RATE_LIMITED", "مشغولة مؤقتًا"),
    ("provider_unavailable", "خدمة قراءة الذكاء الاصطناعي غير متاحة"),
    ("PROVIDER_FAILURE", "تعذّر مزوّد قراءة الذكاء الاصطناعي"),
    ("AGG_TRADES_UNAVAILABLE:ConnectTimeout", "الصفقات المجمعة"),
    ("SANITY_ENTRY_IMPLAUSIBLE: the entry is 10x away", "10 أضعاف"),
    ("Historical candle provider is unavailable (HTTP 451)", "بيانات السوق التاريخية"),
    ("AI_UNVERIFIED", "لم يكتمل التحقق من بعض حقولها"),
    ("VERDICT_SENT", "أُرسل الرد المختصر والعمل في الطابور"),
    ("some raw exception text", "دون وصف عربي معروف"),
])
def test_failure_ar_names_stored_failures_in_arabic(value, arabic):
    text = failure_ar(value)
    assert arabic in text
    assert value.split(":")[0] not in text and "ConnectTimeout" not in text


def test_ai_unverified_outcome_keeps_its_meaning_in_arabic():
    # Expected gated outcome (fields unmatched, flagged values kept),
    # reached as outcome/unresolved reason -- not an unknown internal
    # failure.
    from capitalguard.application.services.historical_inspect_service import _reason_ar
    for text in (failure_ar("AI_UNVERIFIED"), _reason_ar("AI_UNVERIFIED")):
        assert "لم يكتمل التحقق من بعض حقولها" in text
        assert "قيمها المعلّمة محفوظة" in text
        assert "دون وصف عربي معروف" not in text and "AI_UNVERIFIED" not in text


def test_inspect_receipt_names_failure_values_in_arabic():
    from capitalguard.application.services.historical_ai_shadow import RECORD_KEY
    row = NS(id=5, source_chat_id=-1, source_message_id=7, source_message_timestamp=None,
             validation_status="STAGED", evidence_id=9,
             metadata_json={
                 RECORD_KEY: {"mode": "AI_FIRST", "outcome": "PROVIDER_FAILURE",
                              "failure_class": "AiProviderError",
                              "unresolved_reasons": ["AiProviderError"]},
                 "ai_read_failure": {"class": "provider_rate_limited", "kind": "TEXT"},
                 "ai_retry": {"n": 3, "last_class": "AI_DEADLINE", "last_at": "2026-12-21T00:00:00+00:00"},
             })
    sig = NS(id=9, public_ref="x", asset="BTCUSDT", side="LONG", market="FUTURES",
             entry="100", stop_loss="95", targets=[])
    run = NS(id=1, status="FAILED", window_start=None, window_end=None, actual_start=None,
             actual_end=None, coverage_status=None, coverage_ratio=None, interval=None,
             data_source=None, quality_status=None, ambiguity_status=None,
             failure_reason="AGG_TRADES_UNAVAILABLE:ConnectTimeout", provider_metadata={})
    event = NS(event_type="AMBIGUOUS", event_timestamp=None, price=None, replay_status="AMBIGUOUS",
               event_data={"reason": "AGG_TRADES_UNAVAILABLE:ConnectTimeout", "replay_run_id": 1})
    rows = {"HistoricalForwardReceipt": [row], "HistoricalSignal": [sig],
            "HistoricalReplayRun": [run], "HistoricalSignalEvent": [event]}

    class _Q:
        def __init__(self, r):
            self.r = r

        def filter(self, *a, **k):
            return self

        def order_by(self, *a, **k):
            return self

        def limit(self, *a, **k):
            return self

        def all(self):
            return self.r

    class _S:
        def query(self, model):
            return _Q(rows.get(model.__name__, []))

    out = inspect_receipt(_S(), 7)
    for raw in ("AiProviderError", "provider_rate_limited", "AI_DEADLINE",
                "AGG_TRADES_UNAVAILABLE", "ConnectTimeout"):
        assert raw not in out, raw
    assert "خدمة قراءة الذكاء الاصطناعي غير متاحة" in out
    assert "مشغولة مؤقتًا" in out and "انتهت مهلة قراءة الذكاء الاصطناعي" in out
    assert "الصفقات المجمعة" in out


# --- 3. Web owner preview ----------------------------------------------------

from capitalguard.application.services.historical_web_intake_service import HistoricalWebIntakeService
from capitalguard.application.services.historical_signal_service import HistoricalSignalValidationError


def test_preview_error_is_an_arabic_classification_never_exception_text():
    text = HistoricalWebIntakeService._preview_error_ar(
        HistoricalSignalValidationError("raw internal validation detail"))
    assert "فحص الصلاحية" in text and "raw internal" not in text
    text = HistoricalWebIntakeService._preview_error_ar(ValueError("raw internal detail"))
    assert "تعذّر استخراج قيم هذا السجل" in text and "raw internal" not in text


def test_batch_review_snapshot_never_projects_raw_exception_text():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from capitalguard.infrastructure.db.models.base import Base
    from capitalguard.infrastructure.db.models.historical_forwarding import HistoricalForwardReceipt
    from capitalguard.infrastructure.db.models.historical_signal import HistoricalImportBatch
    from capitalguard.application.services.web_command_service import WebCommandService

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    batch = HistoricalImportBatch(batch_ref="b1", source_kind="MANUAL_ADMIN_IMPORT",
                                  status="REVIEW_REQUIRED", manifest_hash="h",
                                  total_records=2, accepted_records=1, rejected_records=1)
    session.add(batch)
    session.flush()
    session.add_all([
        # Legacy row: raw exception text stored under ``error``.
        HistoricalForwardReceipt(
            batch_id=batch.id, receiver_chat_id=1, receiver_message_id=1,
            source_origin_type="WEB", content_hash="c1", validation_status="STAGED",
            rejection_reason="DUPLICATE",
            metadata_json={"historical_preview": {"status": "INCOMPLETE", "canonical": {},
                                                  "error": "raw internal exception detail"}}),
        # Current row: Arabic classification under ``error_ar``.
        HistoricalForwardReceipt(
            batch_id=batch.id, receiver_chat_id=1, receiver_message_id=2,
            source_origin_type="WEB", content_hash="c2", validation_status="STAGED",
            metadata_json={"historical_preview": {"status": "INCOMPLETE", "canonical": {},
                                                  "error_ar": "تعذّر استخراج قيم هذا السجل؛ السجل محفوظ للمراجعة."}}),
    ])
    session.commit()

    snapshot = WebCommandService._batch_review_snapshot(session, batch.id)
    dumped = json.dumps(snapshot["contents"], ensure_ascii=False)
    assert "raw internal exception detail" not in dumped
    assert '"error":' not in dumped
    legacy, current = snapshot["contents"]
    assert legacy["content_basis"]["error_ar"].startswith("تعذّر استخراج قيم هذا السجل")
    assert legacy["rejection_reason"] == "DUPLICATE"  # translated beside it, unchanged
    assert current["content_basis"]["error_ar"].startswith("تعذّر استخراج قيم هذا السجل")
    # The snapshot identity still covers the stored contents: recomputing
    # gives the same digest, so a preview already shown stays approvable.
    assert WebCommandService._batch_review_snapshot(session, batch.id)["snapshot"] == snapshot["snapshot"]


# --- 4. v3: unknown unresolved reasons / outcome never raw in inspect ------

@pytest.mark.parametrize("outcome,reasons,arabic,raw", [
    # Future failure class stored as the unresolved reason (producer:
    # ``failure_class or outcome``): honest generic Arabic, never raw.
    ("PROVIDER_FAILURE", ["FutureReaderException"],
     "دون وصف عربي معروف", "FutureReaderException"),
    # Unknown SANITY_* code: closed set only — honest generic Arabic,
    # never interpreted as a price-sanity cause and never the raw code.
    ("PROVIDER_FAILURE", ["SANITY_FUTURE_CHECK"],
     "دون وصف عربي معروف", "SANITY_FUTURE_CHECK"),
    # Outcome itself stored as the reason, and shown in its own field:
    # named in Arabic in both places, never the raw outcome code.
    ("PROVIDER_FAILURE", ["PROVIDER_FAILURE"],
     "تعذّر مزوّد قراءة الذكاء الاصطناعي", "PROVIDER_FAILURE"),
    ("NON_SIGNAL", ["NON_SIGNAL"], "ليست توصية تداول", "NON_SIGNAL"),
    ("AI_PARSED", ["AI_PARSED"], "قراءة ذكاء اصطناعي مكتملة", "AI_PARSED"),
    # Unknown future outcome in both fields: generic Arabic, never raw.
    ("FUTURE_OUTCOME_X", ["FUTURE_OUTCOME_X"],
     "دون وصف عربي معروف", "FUTURE_OUTCOME_X"),
])
def test_inspect_receipt_unknown_unresolved_reason_never_raw(outcome, reasons, arabic, raw):
    from capitalguard.application.services.historical_ai_shadow import RECORD_KEY
    row = NS(id=5, source_chat_id=-1, source_message_id=7,
             source_message_timestamp=None, validation_status="STAGED",
             evidence_id=None,
             metadata_json={RECORD_KEY: {
                 "mode": "AI_FIRST", "outcome": outcome,
                 "unresolved_reasons": reasons + [3],  # a count stays a count
                 "unread_numbers": ["2."]}})
    rows = {"HistoricalForwardReceipt": [row]}

    class _Q:
        def __init__(self, r):
            self.r = r

        def filter(self, *a, **k):
            return self

        def order_by(self, *a, **k):
            return self

        def limit(self, *a, **k):
            return self

        def all(self):
            return self.r

    class _S:
        def query(self, model):
            return _Q(rows.get(model.__name__, []))

    out = inspect_receipt(_S(), 7)
    assert raw not in out
    assert arabic in out
    assert ", 3]" in out  # legitimate operational count kept as stored


# --- 5. v3: /backup stages tell the truth separately -----------------------

class _BackupMsg:
    """reply_text that can be made to fail on chosen call numbers."""

    def __init__(self, fail_on=()):
        self.sent = []
        self.fail_on = set(fail_on)
        self.calls = 0

    async def reply_text(self, text, **kw):
        self.calls += 1
        if self.calls in self.fail_on:
            raise RuntimeError("confirmation transport down")
        self.sent.append(text)


def _run_backup(monkeypatch, msg, *, create=None, send=None):
    from unittest.mock import AsyncMock
    monkeypatch.setattr(ac, "_is_admin", lambda cid: True)
    monkeypatch.setattr(ac.BackupService, "create_backup",
                        create or AsyncMock(return_value="backups/bk_fixture.sql"))
    monkeypatch.setattr(ac.BackupService, "send_backup_to_telegram",
                        send or AsyncMock(return_value="SENT"))
    upd = NS(effective_chat=NS(id=7), message=msg)
    asyncio.run(ac.cmd_backup(upd, NS()))
    return msg.sent


def test_backup_send_failure_says_created_and_saved_not_recreate(monkeypatch):
    from unittest.mock import AsyncMock
    msg = _BackupMsg()
    sent = _run_backup(monkeypatch, msg,
                       send=AsyncMock(side_effect=RuntimeError("raw send detail")))
    joined = "\n".join(sent)
    assert "تم إنشاء النسخة الاحتياطية وحفظها على السيرفر" in joined
    assert "لم يكتمل إرسالها عبر تيليجرام" in joined
    assert "backups/bk_fixture.sql" in joined
    assert "لا حاجة لإعادة الإنشاء" in joined
    assert "لم تُرسل أي نسخة" not in joined and "أعد المحاولة" not in joined
    assert "RuntimeError" not in joined and "raw send detail" not in joined


def test_backup_not_sent_result_is_honest_about_cause(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    artifact = tmp_path / "bk_fixture.sql"
    artifact.write_bytes(b"x" * 1024)
    msg = _BackupMsg()
    sent = _run_backup(
        monkeypatch, msg,
        create=AsyncMock(return_value=str(artifact)),
        send=AsyncMock(return_value="NOT_SENT"))
    joined = "\n".join(sent)
    assert "تم إنشاء النسخة الاحتياطية وحفظها على السيرفر" in joined
    assert "لم تُرسل عبر تيليجرام" in joined and str(artifact) in joined
    # False also means HTTP failure/unavailable, not only oversize: the
    # message must not assert size as the proven cause.
    assert "كبير للإرسال" not in joined
    assert "لا حاجة لإعادة الإنشاء" in joined and "أعد المحاولة" not in joined


def test_backup_partial_delivery_never_says_not_sent(monkeypatch):
    # Reviewer probe on v4: first part confirmed, second rejected. The
    # reply must say delivery did not complete and warn the arrived parts
    # are incomplete -- never "لم تُرسل" -- with the saved path.
    from unittest.mock import AsyncMock
    msg = _BackupMsg()
    sent = _run_backup(monkeypatch, msg,
                       send=AsyncMock(return_value="PARTIAL"))
    joined = "\n".join(sent)
    assert "لم يكتمل إرسالها عبر تيليجرام" in joined
    assert "لا تستخدم الأجزاء الناقصة" in joined
    assert "لم تُرسل عبر تيليجرام" not in joined
    assert "backups/bk_fixture.sql" in joined
    assert "لا حاجة لإعادة الإنشاء" in joined and "أعد المحاولة" not in joined


def test_backup_partial_fallback_notice_keeps_saved_path(monkeypatch):
    # Same partial delivery, and the first status message fails: the
    # fallback notice still carries the saved backup path.
    from unittest.mock import AsyncMock
    msg = _BackupMsg(fail_on={2})
    sent = _run_backup(monkeypatch, msg,
                       send=AsyncMock(return_value="PARTIAL"))
    joined = "\n".join(sent)
    assert "لم يكتمل إرسالها عبر تيليجرام" in joined
    assert "أجزاء ناقصة لا تُستخدم" in joined
    assert "backups/bk_fixture.sql" in joined
    assert "لم تُرسل" not in joined


@pytest.mark.parametrize("state", ["UNCERTAIN", "PARTIAL_UNCERTAIN"])
def test_backup_uncertain_delivery_never_denies_or_claims(monkeypatch, state):
    # ReadTimeout before/without full confirmation: delivery may have
    # arrived, so /backup must say so, ask the admin to check what
    # arrived before resending, and keep the saved path -- never
    # "لم تُرسل" and never a success claim.
    from unittest.mock import AsyncMock
    msg = _BackupMsg()
    sent = _run_backup(monkeypatch, msg,
                       send=AsyncMock(return_value=state))
    joined = "\n".join(sent)
    assert "تعذّر تأكد وصول" in joined
    assert "تحقق مما وصلك قبل إعادة الإرسال" in joined
    assert "backups/bk_fixture.sql" in joined
    assert "لم تُرسل عبر تيليجرام" not in joined
    assert "وإرسالها بنجاح" not in joined


def test_backup_uncertain_fallback_notice_keeps_saved_path(monkeypatch):
    from unittest.mock import AsyncMock
    msg = _BackupMsg(fail_on={2})
    sent = _run_backup(monkeypatch, msg,
                       send=AsyncMock(return_value="UNCERTAIN"))
    joined = "\n".join(sent)
    assert "تعذّر تأكد وصولها كاملة" in joined
    assert "تحقق مما وصلك قبل إعادة الإرسال" in joined
    assert "backups/bk_fixture.sql" in joined
    assert "لم تُرسل" not in joined


def test_backup_200_unreadable_receipt_never_denies_delivery(monkeypatch, tmp_path):
    # v7, end to end through the real send path: Telegram answers HTTP 200
    # but the receipt body is unreadable, so delivery may have happened.
    # /backup must say confirmation was lost -- never "لم تُرسل", never a
    # success claim -- and keep the saved path.
    from unittest.mock import AsyncMock

    from capitalguard.infrastructure.db import backup_service as bs

    artifact = tmp_path / "bk_fixture.sql"
    artifact.write_bytes(b"x" * 1024)

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aclose(self):
            await self.__aexit__()

        async def post(self, url, *, data, files):
            def _json():
                raise ValueError("not json")

            return NS(status_code=200, json=_json)

    monkeypatch.setattr(bs.httpx, "AsyncClient", lambda **_: Client())
    monkeypatch.setattr(ac, "_is_admin", lambda cid: True)
    monkeypatch.setattr(ac.BackupService, "create_backup",
                        AsyncMock(return_value=str(artifact)))
    msg = _BackupMsg()
    upd = NS(effective_chat=NS(id=7), message=msg)
    asyncio.run(ac.cmd_backup(upd, NS()))
    joined = "\n".join(msg.sent)
    assert "تعذّر تأكد وصولها" in joined
    assert "تحقق مما وصلك قبل إعادة الإرسال" in joined
    assert str(artifact) in joined
    assert "لم تُرسل" not in joined
    assert "وإرسالها بنجاح" not in joined


def test_backup_confirmation_failure_after_send_never_denies_the_send(monkeypatch):
    # Call 1 = progress, call 2 = success confirmation (fails),
    # call 3 = the honest fallback notice.
    msg = _BackupMsg(fail_on={2})
    sent = _run_backup(monkeypatch, msg)
    joined = "\n".join(sent)
    assert "تم إنشاء النسخة الاحتياطية وإرسالها بنجاح" in joined
    assert "تعذّرت رسالة التأكيد الأولى" in joined
    assert "لم تُرسل" not in joined and "أعد المحاولة" not in joined
    assert "فشل إنشاء" not in joined


def test_backup_confirmation_and_notice_both_fail_without_raising(monkeypatch, caplog):
    import logging
    msg = _BackupMsg(fail_on={2, 3})
    with caplog.at_level(logging.ERROR):
        sent = _run_backup(monkeypatch, msg)  # must not raise / flip result
    assert len(sent) == 1  # only the progress message got through
    assert "cmd_backup confirmation failed after sent=SENT" in caplog.text
    assert "cmd_backup confirmation notice failed" in caplog.text


# --- 6. v3: Web preview + approval through the real HTTP routes ------------
# The Admin page renders ``content_basis`` verbatim
# (frontend/client/src/pages/Admin.tsx: JSON.stringify(item.content_basis)),
# so the route payload asserted here is the text the owner actually sees.
# A DOM run is not available locally (no frontend/node_modules, no pnpm);
# this drives the real Core routes and the real approval path instead.

@pytest.mark.asyncio
async def test_owner_preview_and_approval_routes_never_project_raw_error(
        monkeypatch, db_session):
    from contextlib import nullcontext

    import httpx
    from fastapi import FastAPI

    from capitalguard.domain.entities import UserType
    from capitalguard.infrastructure.db.models.historical_forwarding import (
        HistoricalForwardReceipt,
    )
    from capitalguard.infrastructure.db.models.historical_signal import (
        HistoricalImportBatch,
    )
    from capitalguard.infrastructure.db.repository import UserRepository
    from capitalguard.interfaces.api.routers import webapp

    owner = UserRepository(db_session).find_or_create(
        telegram_id=791301, user_type=UserType.ANALYST, is_active=True)
    batch = HistoricalImportBatch(
        batch_ref="b-route", source_kind="MANUAL_ADMIN_IMPORT",
        status="REVIEW_REQUIRED", manifest_hash="h",
        total_records=2, accepted_records=1, rejected_records=1)
    db_session.add(batch)
    db_session.flush()
    db_session.add_all([
        HistoricalForwardReceipt(
            batch_id=batch.id, receiver_chat_id=1, receiver_message_id=1,
            source_origin_type="WEB", content_hash="c1",
            validation_status="STAGED", rejection_reason="DUPLICATE",
            metadata_json={"historical_preview": {
                "status": "INCOMPLETE", "canonical": {},
                "error": "raw internal exception detail"}}),
        HistoricalForwardReceipt(
            batch_id=batch.id, receiver_chat_id=1, receiver_message_id=2,
            source_origin_type="WEB", content_hash="c2",
            validation_status="REJECTED",
            metadata_json={"historical_preview": {
                "status": "INCOMPLETE", "canonical": {},
                "error_ar": "تعذّر استخراج قيم هذا السجل؛ السجل محفوظ للمراجعة."}}),
    ])
    db_session.commit()

    monkeypatch.setattr(webapp.settings, "API_KEY", "surface7-fixture-key")
    monkeypatch.setattr(webapp.settings, "TELEGRAM_ADMIN_CHAT_ID",
                        owner.telegram_user_id)
    monkeypatch.setattr(webapp, "session_scope",
                        lambda: nullcontext(db_session))
    monkeypatch.setattr(webapp, "independent_read_session",
                        lambda: nullcontext(db_session))
    app = FastAPI()
    app.include_router(webapp.router)
    headers = {"Authorization": "Bearer surface7-fixture-key"}
    async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://synthetic.invalid", headers=headers) as c:
        preview = await c.get(
            f"/api/webapp/owner/review-batches/{batch.id}/preview",
            params={"actor_telegram_id": owner.telegram_user_id})
        assert preview.status_code == 200, preview.text
        # The exact bytes the Admin page renders from content_basis.
        assert "raw internal exception detail" not in preview.text
        assert '"error":' not in preview.text
        body = preview.json()["batch"]
        legacy, current = body["contents"]
        assert legacy["content_basis"]["error_ar"].startswith(
            "تعذّر استخراج قيم هذا السجل")
        assert current["content_basis"]["error_ar"].startswith(
            "تعذّر استخراج قيم هذا السجل")
        assert body["can_approve"] is True

        # A non-owner gets neither the preview nor the raw text.
        denied = await c.get(
            f"/api/webapp/owner/review-batches/{batch.id}/preview",
            params={"actor_telegram_id": owner.telegram_user_id + 1})
        assert denied.status_code == 403
        assert "raw internal exception detail" not in denied.text

        # The snapshot shown in the preview approves through the real
        # approval route, legacy row included.
        approved = await c.post("/api/webapp/owner/review-batches", json={
            "actor_telegram_id": owner.telegram_user_id, "approved": True,
            "batch_id": batch.id, "reviewed_snapshot": body["snapshot"],
            "idempotency_key": "surface7-route-approve-0001"})
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "VALIDATED"
        assert "raw internal exception detail" not in approved.text


# --- v4 blocker 3: rate-limited busy line makes no unproven re-read promise --

def test_rate_limited_reply_sent_without_reread_promise_when_retry_disabled(monkeypatch):
    """Through the real finalize job to the sent reply (not the intermediate
    reason function): with the receipt-retry flag OFF, the stored
    AI_PROVIDER_RATE_LIMITED class alone must not promise a later re-read —
    scheduling also needs the flag and receipt eligibility."""
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h
    from capitalguard.interfaces.telegram import historical_receipt_retry as rr

    monkeypatch.delenv(rr.ENABLED_ENV, raising=False)
    assert rr.retry_enabled() is False
    record = {"mode": "AI_FIRST", "outcome": "PROVIDER_FAILURE",
              "failure_class": "AI_PROVIDER_RATE_LIMITED", "needs_review": True,
              "unresolved_reasons": ["AI_PROVIDER_RATE_LIMITED"],
              "contract": {"missing": ["asset", "side", "entry"],
                           "conflicting": [], "fields": {}}}
    receipt = NS(metadata_json={"ai_routing": record, "needs_review": True},
                 raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")

    class Session:
        def get(self, model, rid):
            if model.__name__ == "HistoricalImportBatch":
                return NS(metadata_json={})
            return receipt

    @contextmanager
    def scope():
        yield Session()

    preview_record = {
        "raw_text": receipt.raw_text,
        "metadata": {
            "forwarding_receipt_id": 5, "validation_status": "STAGED",
            "semantic_projection": {
                "status": "NEEDS_COMPLETION",
                "canonical": {"asset": "BTCUSDT", "direction": "LONG",
                              "entry": "100", "stop_loss": "90",
                              "targets": ["110"], "market": "FUTURES"}}}}
    preview = NS(manifest={"records": [preview_record]}, total_records=1,
                 rejected_records=0, duplicate_records=0, trace_ref=None)

    class Ingest:
        def preview(self, session, batch_id):
            return preview

    class Fwd:
        def auto_progress_canonical_batch(self, session, batch_id):
            # Values from an earlier reading exist and replay failed: the
            # review reasons are shown on the sent card (not review-blocked).
            return {"status": "PARTIAL", "progressed": 0,
                    "review_required": 0, "failed": 1,
                    "items": [{"receipt_id": 5, "status": "REPLAY_FAILED",
                               "replay_status": "FAILED",
                               "error_type": "HistoricalMarketProviderError"}]}

    sent = []

    async def send(*a, **k):
        sent.append(k)
        return True

    monkeypatch.setattr(h, "session_scope", scope)
    monkeypatch.setattr(h, "FrictionlessIngestionService", Ingest)
    monkeypatch.setattr(h, "HistoricalForwardingService", Fwd)
    monkeypatch.setattr(h, "_label_possible_duplicates", lambda *a, **k: None)
    monkeypatch.setattr(h, "_send_historical_html", send)
    monkeypatch.setattr(h, "_safe_edit_historical_message", send)
    ctx = NS(job=NS(data={"batch_id": 1, "chat_id": 2}), user_data={},
             bot=NS())
    asyncio.run(h._finalize_auto_batch_job(ctx))

    assert sent, "a reply was sent"
    text = "\n".join(str(k.get("text")) for k in sent)
    assert "مشغولة مؤقتًا (حد الاستخدام)" in text
    assert "الرسالة محفوظة ويمكن إعادة إرسالها لاحقًا" in text
    assert "ستُعاد قراءتها" not in text
    assert "AI_PROVIDER_RATE_LIMITED" not in text


# --- v4 blocker 4: admin exhaust notice carries count+meaning, no raw code ---

def test_sweep_admin_exhaust_notice_count_and_meaning_no_raw_code(
        db_session, monkeypatch):
    """Through the real sweep_callback: the one-time admin notice keeps the
    count and the Arabic meaning; the internal state code stays off it, and
    eligibility/counting/state are unchanged (notice sent once)."""
    import hashlib
    from datetime import datetime, timedelta, timezone

    from capitalguard.application.services.historical_signal_service import (
        HistoricalSignalService)
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt
    from capitalguard.interfaces.telegram import historical_receipt_retry as rr

    @contextmanager
    def scope():
        yield db_session
        db_session.commit()

    monkeypatch.setattr(rr, "session_scope", scope)
    monkeypatch.setattr(rr, "_PAUSE", {"until": 0.0})
    batch = HistoricalSignalService().create_import_batch(
        db_session, source_kind="TELEGRAM_FORWARD",
        manifest=[{"message_id": 1}],
        metadata={"owner_review": {"approved": True, "reviewer_user_id": 99}})
    raw = "#BTCUSDT LONG Entry 69000 Stop 68000 TP1 70000"
    receipt = HistoricalForwardReceipt(
        batch_id=batch.id, forwarding_user_id=99, receiver_chat_id=500,
        receiver_message_id=77, source_chat_id=-100123, source_message_id=77,
        source_message_revision=0, source_origin_type="CHANNEL",
        source_message_timestamp=datetime(2026, 8, 20, 12, 0,
                                          tzinfo=timezone.utc),
        raw_text=raw, content_hash=hashlib.sha256(raw.encode()).hexdigest(),
        validation_status="AWAITING_AI_READ",
        metadata_json={"ai_retry": {"n": rr.AWAITING_MAX_ATTEMPTS,
                                    "last_at": datetime.now(timezone.utc).isoformat()}},
        created_at=datetime.now(timezone.utc) - timedelta(seconds=900))
    db_session.add(receipt)
    db_session.commit()
    monkeypatch.setenv(rr.ENABLED_ENV, "1")
    from capitalguard.config import settings
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "123",
                        raising=False)

    class Bot:
        def __init__(self):
            self.sent = []

        async def send_message(self, **kw):
            self.sent.append(kw)

    bot = Bot()
    asyncio.run(rr.sweep_callback(NS(bot=bot)))
    assert len(bot.sent) == 1
    assert bot.sent[0]["chat_id"] == 123
    text = bot.sent[0]["text"]
    assert "1" in text and "إيصالًا مؤجلًا استنفد محاولات القراءة" in text
    assert "AI_READ_EXHAUSTED" not in text
    db_session.expire_all()
    assert db_session.get(
        HistoricalForwardReceipt, receipt.id).validation_status == "AI_READ_EXHAUSTED"
    asyncio.run(rr.sweep_callback(NS(bot=bot)))
    assert len(bot.sent) == 1  # counted/noticed once, never repeated
