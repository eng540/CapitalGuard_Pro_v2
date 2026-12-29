"""Deploy-refusal naming + ALERT_DIAG_KEY scope (2026-12-29).

The entrypoint compatibility gate merged three distinct failures into
one Arabic message naming owner restrictions -- including the case
where the schema revision is merely unreadable (database suspended)
and the gate reads no restriction at all. Each failure now names its
own cause; the fail-closed behaviour and exit code are unchanged.
ALERT_DIAG_KEY stays: internal detail behind loopback + bearer,
unset/short named distinctly, public readiness untouched.
"""
import sqlalchemy as sa
import pytest
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services import owner_controls as oc

REQUIRED = oc.REQUIRED_SCHEMA_REVISION
OLDER = "20261220_backup_schedule"


class _Script:
    def __init__(self, down):
        self.down_revision = down


class _Scripts:
    _chain = {REQUIRED: _Script(OLDER), OLDER: _Script(None)}

    def get_revision(self, revision):
        if revision not in self._chain:
            raise KeyError(revision)
        return self._chain[revision]


def _db(revisions=(), controls_table=False):
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        if revisions is not None:
            conn.execute(sa.text(
                "CREATE TABLE alembic_version (version_num VARCHAR(64))"))
            for revision in revisions:
                conn.execute(sa.text(
                    "INSERT INTO alembic_version VALUES (:r)"), {"r": revision})
        if controls_table:
            conn.execute(sa.text(
                "CREATE TABLE owner_surface_controls"
                " (surface_key VARCHAR(64) PRIMARY KEY, state VARCHAR(16),"
                " reason VARCHAR(500))"))
    return sessionmaker(bind=engine)()


class _BrokenSession:
    def execute(self, statement, params=None):
        raise RuntimeError("connection to host db.example does not exist")

    def rollback(self):
        pass


def test_unreadable_revision_names_unreadable_not_owner_restrictions():
    with pytest.raises(oc.SchemaRevisionUnreadable) as refused:
        oc.check_pre_upgrade(_BrokenSession(), _Scripts())
    assert refused.value.code == "SCHEMA_REVISION_UNREADABLE"
    assert "تعذرت قراءة مراجعة مخطط" in refused.value.declared_message
    assert "لم تُقرأ قيود مالك" in refused.value.declared_message
    # Still an OwnerControlUnavailable: every existing fail-closed
    # caller keeps refusing exactly as before.
    assert isinstance(refused.value, oc.OwnerControlUnavailable)


def test_connection_error_containing_does_not_exist_is_not_missing_table():
    # A host/database "does not exist" connection error must not pass
    # the gate as a fresh database.
    assert oc._is_missing_table(
        RuntimeError('database "capitalguard" does not exist')) is False
    assert oc._is_missing_table(RuntimeError(
        'relation "alembic_version" does not exist')) is True
    assert oc._is_missing_table(
        RuntimeError("no such table: alembic_version")) is True


def test_unknown_revision_names_unknown():
    session = _db(("20990101_future_schema",), controls_table=True)
    for gate in (oc.check_pre_upgrade, oc.check_schema_compatibility):
        with pytest.raises(oc.OwnerControlSchemaIncompatible) as refused:
            gate(session, _Scripts())
        assert refused.value.declared_message == \
            oc.SCHEMA_REVISION_UNKNOWN_MESSAGE
        assert "غير معروفة لهذه النسخة" in refused.value.declared_message


def test_older_revision_names_before_required():
    session = _db((OLDER,))
    assert oc.check_pre_upgrade(session, _Scripts()) == OLDER
    with pytest.raises(oc.OwnerControlSchemaIncompatible) as refused:
        oc.check_schema_compatibility(session, _Scripts())
    assert refused.value.declared_message == \
        oc.SCHEMA_BEFORE_REQUIRED_MESSAGE


def test_no_revision_names_unmigrated():
    session = _db(())
    assert oc.check_pre_upgrade(session, _Scripts()) == "fresh"
    with pytest.raises(oc.OwnerControlSchemaIncompatible) as refused:
        oc.check_schema_compatibility(session, _Scripts())
    assert refused.value.declared_message == oc.SCHEMA_NO_REVISION_MESSAGE


def test_missing_alembic_table_is_fresh_not_unreadable():
    session = _db(None)
    assert oc.check_pre_upgrade(session, _Scripts()) == "fresh"


def test_required_revision_without_table_names_absent_table():
    session = _db((REQUIRED,), controls_table=False)
    with pytest.raises(oc.OwnerControlSchemaIncompatible) as refused:
        oc.check_schema_compatibility(session, _Scripts())
    assert refused.value.declared_message == oc.SCHEMA_TABLE_ABSENT_MESSAGE


def test_multiple_revisions_name_multiple():
    session = _db((REQUIRED, OLDER), controls_table=True)
    with pytest.raises(oc.OwnerControlSchemaIncompatible) as refused:
        oc.check_pre_upgrade(session, _Scripts())
    assert refused.value.declared_message == \
        oc.SCHEMA_MULTIPLE_REVISIONS_MESSAGE


def test_all_refusal_messages_are_distinct():
    messages = {
        oc.SCHEMA_REVISION_UNREADABLE_MESSAGE,
        oc.SCHEMA_REVISION_UNKNOWN_MESSAGE,
        oc.SCHEMA_BEFORE_REQUIRED_MESSAGE,
        oc.SCHEMA_NO_REVISION_MESSAGE,
        oc.SCHEMA_TABLE_ABSENT_MESSAGE,
        oc.SCHEMA_MULTIPLE_REVISIONS_MESSAGE,
        oc.SCHEMA_GATE_UNEXPECTED_MESSAGE,
    }
    assert len(messages) == 7


def test_cli_unreadable_database_prints_unreadable_and_exits_2(
        monkeypatch, capsys, tmp_path):
    monkeypatch.setenv(
        "DATABASE_URL", f"sqlite:///{tmp_path}/no-such-dir/x.db")
    assert oc._cli(["--pre-upgrade"]) == 2
    out = capsys.readouterr().out
    assert "تعذرت قراءة مراجعة مخطط" in out
    assert "قيود المالك المحفوظة لا تستطيع" not in out


def test_cli_unexpected_error_names_type_only_never_value(
        monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    # The CLI builds its engine with pool settings for PostgreSQL;
    # hand it a plain in-memory engine for this naming test.
    real_create_engine = sa.create_engine
    monkeypatch.setattr(
        sa, "create_engine",
        lambda *a, **k: real_create_engine("sqlite://"))

    def boom(session, script_directory=None):
        raise ValueError("secret-value-must-not-print")

    monkeypatch.setattr(oc, "check_pre_upgrade", boom)
    assert oc._cli(["--pre-upgrade"]) == 2
    out = capsys.readouterr().out
    assert "خطأ غير متوقع" in out and "(ValueError)" in out
    assert "secret-value-must-not-print" not in out


def test_cli_missing_database_url_still_named(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert oc._cli(["--pre-upgrade"]) == 2
    assert "DATABASE_URL غير مضبوط" in capsys.readouterr().out


# --- ALERT_DIAG_KEY scope: kept, fail-closed, distinctly named ---

def test_diag_credential_state_names_unset_short_configured(monkeypatch):
    from capitalguard.config import settings
    from capitalguard.interfaces.api.routers import diagnostics as diag

    monkeypatch.setattr(settings, "ALERT_DIAG_KEY", None)
    assert diag.diagnostics_credential_state() == "unset"
    monkeypatch.setattr(settings, "ALERT_DIAG_KEY", "short")
    assert diag.diagnostics_credential_state() == "too_short"
    monkeypatch.setattr(settings, "ALERT_DIAG_KEY", "x" * 32)
    assert diag.diagnostics_credential_state() == "configured"


def test_diag_guard_distinguishes_unset_from_too_short(monkeypatch):
    from fastapi import HTTPException
    from starlette.requests import Request

    from capitalguard.config import settings
    from capitalguard.interfaces.api.routers import diagnostics as diag

    request = Request({"type": "http", "headers": [],
                       "client": ("127.0.0.1", 40000)})
    monkeypatch.setattr(settings, "ALERT_DIAG_KEY", None)
    with pytest.raises(HTTPException) as unset:
        diag.require_alert_diag_access(request, authorization=None)
    assert unset.value.status_code == 503
    assert "not configured" in unset.value.detail

    monkeypatch.setattr(settings, "ALERT_DIAG_KEY", "short-secret-value")
    with pytest.raises(HTTPException) as short:
        diag.require_alert_diag_access(request, authorization=None)
    assert short.value.status_code == 503
    assert "too short" in short.value.detail
    assert "short-secret-value" not in short.value.detail
