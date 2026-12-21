"""/ops_counters is read-only, admin-only, and counts what the owner needs to prove sweepers and silent zeros."""
from decimal import Decimal
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum, User
from capitalguard.infrastructure.db.models.ai_retry_job import AiRetryJob
from capitalguard.application.services.historical_inspect_service import ops_counters


def _session():
    e = create_engine("sqlite://")
    Base.metadata.create_all(e)
    return sessionmaker(bind=e)()


def test_empty_db_prints_zero_counts():
    out = ops_counters(_session())
    assert "ai_retry_jobs: لا صفوف" in out and "صفقات مغلقة: 0" in out


def test_counts_and_no_writes():
    s = _session()
    s.add(AiRetryJob(update_id=1, telegram_user_id=1, chat_id=1, status="QUEUED"))
    s.add(AiRetryJob(update_id=2, telegram_user_id=1, chat_id=1, status="DONE"))
    s.commit()
    out = ops_counters(s)
    assert "QUEUED=1" in out and "DONE=1" in out
    assert s.query(AiRetryJob).count() == 2


def test_command_registered_admin_only():
    import inspect
    from capitalguard.interfaces.telegram import admin_commands as a
    assert 'CommandHandler("ops_counters", ops_counters_cmd, filters=admin_filter)' in inspect.getsource(a)


def test_open_retry_jobs_show_attempts_error_and_due_time():
    s = _session()
    s.add(AiRetryJob(update_id=3, telegram_user_id=1, chat_id=1, status="QUEUED", attempts=4, last_error_code="PROVIDER_FAILURE"))
    s.commit()
    out = ops_counters(s)
    assert "QUEUED خطأ=تعذّر مزوّد قراءة الذكاء الاصطناعي عدد=1 محاولات=4..4" in out and "أقدم موعد=" in out
    assert "PROVIDER_FAILURE" not in out


def test_modes_line_shows_only_the_two_flags(monkeypatch):
    monkeypatch.setenv("HISTORICAL_AI_ROUTING_MODE", "AI_FIRST")
    monkeypatch.delenv("SINGLE_TRUTH_READER_ENABLED", raising=False)
    monkeypatch.setenv("SOME_SECRET_TOKEN", "do-not-print")
    out = ops_counters(_session())
    assert "HISTORICAL_AI_ROUTING_MODE=AI_FIRST" in out and "SINGLE_TRUTH_READER_ENABLED=(غير مضبوط)" in out
    assert "do-not-print" not in out and "SOME_SECRET_TOKEN" not in out


def test_modes_line_labels_bot_process_only_and_truncates(monkeypatch):
    monkeypatch.setenv("HISTORICAL_AI_ROUTING_MODE", "X" * 200 + "\nINJECTED")
    out = ops_counters(_session())
    assert "قيمة عملية البوت فقط" in out
    line = [l for l in out.splitlines() if "HISTORICAL_AI_ROUTING_MODE" in l][0]
    assert "INJECTED" not in line and "X" * 81 not in line


def test_verdict_sent_is_named_as_state_not_error():
    # VERDICT_SENT: the shortened verdict already went out and the job
    # keeps retrying -- /ops_counters must name that meaning, not an
    # internal error.
    s = _session()
    s.add(AiRetryJob(update_id=4, telegram_user_id=1, chat_id=1, status="QUEUED",
                     attempts=4, last_error_code="VERDICT_SENT"))
    s.commit()
    out = ops_counters(s)
    assert "حالة=أُرسل الرد المختصر والعمل في الطابور" in out
    assert "VERDICT_SENT" not in out and "خطأ داخلي" not in out
    line = [l for l in out.splitlines() if "الرد المختصر" in l][0]
    assert "خطأ=" not in line
