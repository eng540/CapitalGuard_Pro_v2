"""Arabic presenter batch v3: review blockers closed on the one presenter.

Covers: Python 3.11 grammar of the touched modules, every stored historical
batch status named in Arabic, allocated owner codes scoping record refs,
manufactured stored refs (REC-42/legacy-42) becoming null/unavailable on the
Web/export/card paths, usage text matching the batch/channel parsers, the
batch-status command checking the account before resolving the batch ref,
and the rejection fallback path (not only success).
"""
import ast
import asyncio
import inspect
import pathlib
import types
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from capitalguard.application.display_presentation import (
    qualified_display_ref, qualified_owner_code, scoped_display_ref,
    status_label_ar,
)
from capitalguard.application.services.private_ledger_export import _row
from capitalguard.domain.entities import RecommendationStatus, UserTradeStatus
from capitalguard.interfaces.api.routers import webapp
from capitalguard.interfaces.telegram import historical_forwarding_handler as h

NOW = datetime(2026, 12, 21, tzinfo=timezone.utc)
UNAVAILABLE = "المرجع غير متاح"


def test_touched_modules_parse_on_python311_grammar():
    root = pathlib.Path(__file__).resolve().parents[1]
    for rel in (
        "src/capitalguard/interfaces/telegram/commands.py",
        "src/capitalguard/interfaces/telegram/historical_forwarding_handler.py",
        "src/capitalguard/interfaces/telegram/ui_texts.py",
        "src/capitalguard/application/display_presentation.py",
        "src/capitalguard/application/services/lifecycle_service.py",
        "src/capitalguard/application/services/private_ledger_export.py",
        "src/capitalguard/infrastructure/db/repository.py",
        "src/capitalguard/interfaces/api/routers/webapp.py",
    ):
        source = (root / rel).read_text(encoding="utf-8")
        ast.parse(source, filename=rel, feature_version=(3, 11))


@pytest.mark.parametrize("status,label", [
    ("REVIEW_REQUIRED", "بانتظار مراجعة المالك"),
    ("OWNER_REVIEW_REQUIRED", "بانتظار مراجعة المالك"),
    ("EVIDENCE_INGESTED", "استُوعبت الأدلة"),
    ("QUEUED", "في قائمة الانتظار"),
    ("STAGING", "قيد التجهيز"),
    ("INTERRUPTED", "توقفت قبل الاكتمال"),
    ("SOURCE_INCOMPLETE", "المصدر غير مكتمل"),
    ("AWAITING_AI_READ", "بانتظار القراءة"),
    ("DUPLICATE", "مكررة"),
    ("INGESTED", "استُوعبت"),
    ("REJECTED_CHANNEL", "رُفضت: قناة غير مطابقة"),
])
def test_known_historical_statuses_have_arabic_names(status, label):
    assert status_label_ar(status) == label


# Every value the code writes to historical_import_batches.status (creation
# in historical_signal_service, assignments in the historical/frictionless
# services, AUDIT_SCOPE via PUBLIC_PREVIEW_BATCH_STATUS): none may fall
# through to «الحالة غير متاحة».
@pytest.mark.parametrize("status,label", [
    ("DRY_RUN", "فحص دون تنفيذ"),
    ("STAGING", "قيد التجهيز"),
    ("TRACK_ONLY", "تتبع فقط"),
    ("DISMISSED", "تم تجاهلها"),
    ("AUDIT_SCOPE", "نطاق تدقيق القناة"),
    ("EVIDENCE_INGESTED", "استُوعبت الأدلة"),
    ("REVIEW_REQUIRED", "بانتظار مراجعة المالك"),
    ("VALIDATED", "تم التحقق"),
    ("REJECTED", "مرفوضة"),
])
def test_every_stored_batch_status_has_its_arabic_name(status, label):
    assert status_label_ar(status) == label
    assert status_label_ar(status) != "الحالة غير متاحة"


def test_unknown_status_alone_is_unavailable():
    assert status_label_ar("SOME_FUTURE_STATE") == "الحالة غير متاحة"
    assert status_label_ar(None) == "الحالة غير متاحة"


def test_allocated_owner_code_scopes_record_ref():
    assert qualified_owner_code("USR-000001", "USR") == "USR-000001"
    assert qualified_owner_code("AN-000001", "AN") == "AN-000001"
    assert qualified_owner_code("CH-000001", "CH") == "CH-000001"
    # Wrong prefix / manufactured shape / raw id never qualify as owner code.
    assert qualified_owner_code("AN-000001", "USR") is None
    assert qualified_owner_code("USR-7", "USR") is None
    assert qualified_owner_code(7, "USR") is None
    # The code alone is still not a record reference...
    assert qualified_display_ref("USR-000001") is None
    # ...but scoped with its allocated sequence it is the qualified ref.
    assert scoped_display_ref("USR-000001", "T", 4) == "USR-000001/T-000004"
    assert scoped_display_ref("AN-000001", "R", 13) == "AN-000001/R-000013"
    assert scoped_display_ref("USR-7", "T", 4) is None
    assert scoped_display_ref("USR-000001", "T", None) is None


@pytest.mark.asyncio
async def test_lifecycle_notice_builds_scoped_ref_from_allocated_codes():
    from capitalguard.application.services.lifecycle_service import LifecycleService

    svc = LifecycleService.__new__(LifecycleService)
    source = types.SimpleNamespace(
        public_ref="REC-42",  # manufactured stored ref must not display
        analyst=types.SimpleNamespace(analyst_code="AN-000001"),
        channel=None,
    )
    svc.repo = types.SimpleNamespace(get=lambda session, rid: source)
    captured = {}

    async def capture(user_id, text, session=None):
        captured["text"] = text

    svc._notify_user_trade_update = capture
    trade = types.SimpleNamespace(
        id=31, user_id=7, user=types.SimpleNamespace(user_code="USR-000001"),
        trader_sequence=4, public_ref="TRD-31", source_recommendation_id=9,
        watched_channel=types.SimpleNamespace(
            catalog=types.SimpleNamespace(channel_code="CH-000002")),
        source_type="TRACKED_RECOMMENDATION",
    )
    session = types.SimpleNamespace(
        query=lambda *a, **k: types.SimpleNamespace(
            filter=lambda *a, **k: types.SimpleNamespace(scalar=lambda: None)))
    await svc._notify_trade_event(session, trade, "▶️ تفعّلت الصفقة", "الأصل: BTCUSDT", mode="AUTO")
    text = captured["text"]
    assert "USR-000001/T-000004" in text
    assert "AN-000001" in text and "CH-000002" in text
    assert "REC-42" not in text and "TRD-31" not in text
    assert "المحلل غير متاح" not in text and "القناة غير متاحة" not in text


def _trade(public_ref, source_ref=None):
    return types.SimpleNamespace(
        id=42, public_ref=public_ref, asset="BTCUSDT", side="LONG", market="Futures",
        entry=Decimal(100), stop_loss=Decimal(90), open_size_percent=Decimal(100),
        targets=[], status=UserTradeStatus.ACTIVATED, source_type="TRADER_LOG",
        source_recommendation=types.SimpleNamespace(
            public_ref=source_ref, analyst_id=3) if source_ref is not None else None,
        created_at=NOW, activated_at=NOW, closed_at=None, events=[],
        profit_stop_mode="NONE", profit_stop_active=False,
        profit_stop_trailing_value=None, break_even_after_profit_pct=None,
    )


@pytest.mark.parametrize("manufactured", ["REC-42", "legacy-42", "#42", "BATCH-7", "TR-42"])
def test_webapp_paths_null_manufactured_stored_refs(manufactured):
    assert webapp._qualified_ref(manufactured) is None
    out = webapp._serialize_trade_read_model(_trade(manufactured, source_ref=manufactured))
    assert out["public_ref"] is None and out["display_ref"] is None
    assert out["source"]["public_ref"] is None
    ent = types.SimpleNamespace(
        id=42, asset=types.SimpleNamespace(value="BTCUSDT"),
        side=types.SimpleNamespace(value="LONG"),
        entry=types.SimpleNamespace(value=Decimal(100)), entry_activation_price=None,
        stop_loss=types.SimpleNamespace(value=Decimal(90)),
        targets=types.SimpleNamespace(values=[]), market="Futures",
        open_size_percent=100, created_at=None, unified_status="ACTIVE",
        public_ref=manufactured,
    )
    live = webapp._serialize_live_position(ent, 101.0)
    assert live["public_ref"] is None and live["display_ref"] is None


@pytest.mark.parametrize("manufactured", ["REC-42", "legacy-42"])
def test_private_ledger_export_nulls_manufactured_stored_ref(manufactured):
    record = types.SimpleNamespace(
        id=42, public_ref=manufactured, asset="BTCUSDT", side="LONG", market="Spot",
        status=RecommendationStatus.CLOSED, entry=Decimal(100),
        open_size_percent=Decimal(0), created_at=NOW, closed_at=NOW,
    )
    row = _row(record, status_bucket="CLOSED", exit_price=None, value=None,
               basis=None, reason="NO_RESULT")
    assert row["ref"] is None


def test_card_source_codes_allocated_only():
    from capitalguard.interfaces.telegram import ui_texts as ui

    rec = types.SimpleNamespace(
        id=42, asset=types.SimpleNamespace(value="BTCUSDT"),
        side=types.SimpleNamespace(value="LONG"), market="Futures",
        live_price=None, entry=Decimal("100"), stop_loss=Decimal("90"),
        targets=types.SimpleNamespace(values=[{"price": "110", "close_percent": 50},
                                              {"price": "120", "close_percent": 50}]),
        status=RecommendationStatus.ACTIVE, events=[], notes="",
        source_type="TRACKED_RECOMMENDATION", source_public_ref="REC-42",
        source_analyst_code="AN-42", channel_code="CH-42",
        public_ref=None, display_ref=None, record_id=42,
        native_order_kind=None, entry_plan_terms=None,
        open_size_percent=Decimal("100"), leverage_x=None,
    )
    text = asyncio.run(ui.build_trade_card_text(rec, "Bot"))
    assert "REC-42" not in text and "AN-42" not in text and "CH-42" not in text
    assert UNAVAILABLE in text
    rec.source_analyst_code = "AN-000001"
    rec.channel_code = "CH-000002"
    text = asyncio.run(ui.build_trade_card_text(rec, "Bot"))
    assert "AN-000001" in text and "CH-000002" in text


def test_batch_arg_parser_accepts_displayed_ref_and_numeric_id(db_session):
    from capitalguard.infrastructure.db.models import HistoricalImportBatch

    batch = HistoricalImportBatch(
        batch_ref="HIMP-0123456789ABCDEF012345", status="REVIEW_REQUIRED",
        source_kind="FORWARD", manifest_hash="0" * 64)
    db_session.add(batch)
    db_session.flush()
    assert h._resolve_batch_id_arg(db_session, batch.batch_ref) == batch.id
    assert h._resolve_batch_id_arg(db_session, str(batch.id)) == batch.id
    assert h._resolve_batch_id_arg(db_session, "HIMP-NOPE") is None
    assert h._resolve_batch_id_arg(db_session, "0") is None
    assert h._resolve_batch_id_arg(db_session, "مرجع الدفعة") is None


def _status_cmd_fakes(monkeypatch, db_user, session=None):
    """Wire historical_forward_status_cmd to fakes; return (sent, resolve_calls)."""
    import contextlib

    sent = {}
    resolve_calls = []
    real_resolve = h._resolve_batch_id_arg

    def spy_resolve(db_session, value):
        resolve_calls.append(value)
        return real_resolve(db_session, value)

    monkeypatch.setattr(h, "_resolve_batch_id_arg", spy_resolve)
    monkeypatch.setattr(
        h, "UserRepository",
        lambda _session: types.SimpleNamespace(
            find_by_telegram_id=lambda telegram_id: db_user))
    monkeypatch.setattr(
        h, "independent_read_session",
        lambda: contextlib.nullcontext(session if session is not None else object()))

    class _Message:
        async def reply_text(self, text, **kw):
            sent["text"] = text
            sent["parse_mode"] = kw.get("parse_mode")

    update = types.SimpleNamespace(
        message=_Message(),
        effective_user=types.SimpleNamespace(id=555),
        effective_chat=types.SimpleNamespace(type="private"),
    )
    return update, sent, resolve_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("db_user", [
    None,  # no account
    types.SimpleNamespace(id=9, is_active=False),  # inactive account
])
async def test_status_cmd_account_check_precedes_batch_ref_resolution(
        monkeypatch, db_user):
    update, sent, resolve_calls = _status_cmd_fakes(monkeypatch, db_user)
    context = types.SimpleNamespace(
        args=["HIMP-0123456789ABCDEF012345"], user_data={})
    await h.historical_forward_status_cmd(update, context)
    assert sent["text"] == "🚫 يلزم حساب نشط قائم لفحص الحالة التاريخية."
    # The batch ref was never resolved (no batch_ref query spent).
    assert resolve_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_arg", ["X" * 49, "مرجع الدفعة"])
async def test_status_cmd_overlong_or_invalid_arg_gets_arabic_usage(
        monkeypatch, bad_arg):
    class _NoQuerySession:
        def query(self, *a, **k):
            raise AssertionError("invalid arg must not reach a batch_ref query")

    active = types.SimpleNamespace(id=9, is_active=True)
    update, sent, resolve_calls = _status_cmd_fakes(
        monkeypatch, active, session=_NoQuerySession())
    context = types.SimpleNamespace(args=[bad_arg], user_data={})
    await h.historical_forward_status_cmd(update, context)
    assert sent["text"] == "الاستخدام: /historical_forward_status [مرجع الدفعة]"
    # Shape guard answers before any resolution or batch_ref query.
    assert resolve_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("arg", ["HIMP-0123456789ABCDEF012345", "7"])
async def test_status_cmd_active_owner_still_resolves_ref_and_numeric_id(
        monkeypatch, arg):
    batch = types.SimpleNamespace(id=7, requested_by_user_id=9)
    session = types.SimpleNamespace(
        query=lambda *a, **k: types.SimpleNamespace(
            filter=lambda *a, **k: types.SimpleNamespace(scalar=lambda: 7)),
        get=lambda model, batch_id: batch if batch_id == 7 else None,
    )
    monkeypatch.setattr(
        h, "_batch_review_view",
        lambda _session, _batch: types.SimpleNamespace(text="عرض الدفعة"))
    active = types.SimpleNamespace(id=9, is_active=True)
    update, sent, resolve_calls = _status_cmd_fakes(
        monkeypatch, active, session=session)
    context = types.SimpleNamespace(args=[arg], user_data={})
    await h.historical_forward_status_cmd(update, context)
    assert resolve_calls == [arg]
    assert sent["text"] == "عرض الدفعة" and sent["parse_mode"] == "HTML"


@pytest.mark.asyncio
async def test_status_cmd_nonexistent_and_unowned_reply_identically(monkeypatch):
    """Ownership-reply contract: a well-formed ref that does not exist and a
    batch owned by someone else get the literally identical reply, so the
    answer never reveals whether the batch exists."""
    unavailable = "⚠️ الدفعة التاريخية غير متاحة في هذه المحادثة."
    active = types.SimpleNamespace(id=9, is_active=True)
    monkeypatch.setattr(h, "_is_admin_private_user", lambda update: False)

    # Nonexistent: resolver returns None for a well-formed ref.
    missing_session = types.SimpleNamespace(
        query=lambda *a, **k: types.SimpleNamespace(
            filter=lambda *a, **k: types.SimpleNamespace(scalar=lambda: None)),
        get=lambda model, batch_id: None,
    )
    update, sent_missing, resolve_calls = _status_cmd_fakes(
        monkeypatch, active, session=missing_session)
    context = types.SimpleNamespace(
        args=["HIMP-0123456789ABCDEF012345"], user_data={})
    await h.historical_forward_status_cmd(update, context)
    assert resolve_calls == ["HIMP-0123456789ABCDEF012345"]
    assert sent_missing["text"] == unavailable
    assert sent_missing["parse_mode"] is None

    # Unowned: resolver finds the batch, but it belongs to another user.
    other_batch = types.SimpleNamespace(id=7, requested_by_user_id=999)
    unowned_session = types.SimpleNamespace(
        query=lambda *a, **k: types.SimpleNamespace(
            filter=lambda *a, **k: types.SimpleNamespace(scalar=lambda: 7)),
        get=lambda model, batch_id: other_batch if batch_id == 7 else None,
    )
    update, sent_unowned, resolve_calls = _status_cmd_fakes(
        monkeypatch, active, session=unowned_session)
    context = types.SimpleNamespace(
        args=["HIMP-0123456789ABCDEF012345"], user_data={})
    await h.historical_forward_status_cmd(update, context)
    assert resolve_calls == ["HIMP-0123456789ABCDEF012345"]
    assert sent_unowned["text"] == unavailable
    assert sent_unowned["parse_mode"] is None

    # Literally identical: no existence leak between the two cases.
    assert sent_missing["text"] == sent_unowned["text"]


def test_usage_text_matches_parsers():
    source = pathlib.Path(inspect.getfile(h)).read_text(encoding="utf-8")
    # Batch usage asks for the displayed batch ref, which the parser resolves.
    assert "/historical_forward_review <مرجع الدفعة>" in source
    assert "/historical_forward_ingest <مرجع الدفعة>" in source
    assert "/historical_forward_status [مرجع الدفعة]" in source
    # Channel usage names every form _resolve_catalog accepts.
    assert source.count("<رمز القناة أو معرّفها في تيليجرام>") >= 3


@pytest.mark.asyncio
async def test_review_rejection_uses_arabic_fallback_not_name_error(db_session, monkeypatch):
    monkeypatch.setattr(h, "_is_admin_private_user", lambda update: True)
    sent = {}

    class _Message:
        async def reply_text(self, text, **kw):
            sent["text"] = text

    update = types.SimpleNamespace(message=_Message(), effective_user=types.SimpleNamespace(id=1))
    context = types.SimpleNamespace(args=["HIMP-UNKNOWNREF", "approve"])
    raw = inspect.unwrap(h.historical_forward_review_cmd)
    await raw(update, context, db_session=db_session,
              db_user=types.SimpleNamespace(id=1))
    assert h._REJECTED_FALLBACK in sent["text"]
    assert "batch not found" not in sent["text"]
