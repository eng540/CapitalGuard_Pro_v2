"""Version/schema compatibility: official rollback enforcement.

The official rollback (redeploying the previous release) never passes
the schema-downgrade gate, so compatibility is enforced where that
path does pass: entrypoint pre-upgrade, application startup, and the
rollback decision check run before a previous release is redeployed.
An incompatible version/schema pair refuses declared in Arabic and
never serves a restricted surface as open.
"""
import sqlalchemy as sa
import pytest
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services import owner_controls as oc

REQUIRED = oc.REQUIRED_SCHEMA_REVISION
OLDER = "20261220_backup_schedule"  # down_revision of the controls schema


class _Script:
    def __init__(self, down):
        self.down_revision = down


class _Scripts:
    """Migration chain of this binary: required -> older -> base."""

    _chain = {REQUIRED: _Script(OLDER), OLDER: _Script(None)}

    def get_revision(self, revision):
        if revision not in self._chain:
            raise KeyError(revision)
        return self._chain[revision]


def _db(revision=None, controls=None, archive=None):
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        if revision is not None:
            conn.execute(sa.text(
                "CREATE TABLE alembic_version (version_num VARCHAR(64))"))
            conn.execute(sa.text(
                "INSERT INTO alembic_version VALUES (:r)"), {"r": revision})
        for table, rows in (("owner_surface_controls", controls),
                            ("owner_surface_controls_archive", archive)):
            if rows is None:
                continue
            conn.execute(sa.text(
                f"CREATE TABLE {table} (surface_key VARCHAR(64) PRIMARY KEY,"
                " state VARCHAR(16), reason VARCHAR(500))"))
            for key, state in rows:
                conn.execute(sa.text(
                    f"INSERT INTO {table} VALUES (:k, :s, 'سبب معلن')"),
                    {"k": key, "s": state})
    return sessionmaker(bind=engine)()


def test_compatible_schema_serves():
    session = _db(REQUIRED, controls=[("channel_audit", "paused")])
    assert oc.check_schema_compatibility(session, _Scripts()) == REQUIRED
    assert oc.check_pre_upgrade(session, _Scripts()) == REQUIRED


def test_downgraded_schema_refuses_startup_declared_arabic():
    # App + DB downgrade pair: schema rolled back under this version,
    # archived restriction left behind. Startup refuses declared.
    session = _db(OLDER, archive=[("channel_audit", "paused")])
    with pytest.raises(oc.OwnerControlSchemaIncompatible):
        oc.check_schema_compatibility(session, _Scripts())
    assert "غير متوافقة" in oc.SCHEMA_INCOMPATIBLE_MESSAGE


def test_schema_newer_than_binary_refuses_pre_upgrade_and_startup():
    # Official rollback pair: previous binary activated on a schema
    # whose revision it does not know.
    session = _db("20990101_future_schema", controls=[])
    with pytest.raises(oc.OwnerControlSchemaIncompatible):
        oc.check_pre_upgrade(session, _Scripts())
    with pytest.raises(oc.OwnerControlSchemaIncompatible):
        oc.check_schema_compatibility(session, _Scripts())


def test_fresh_database_may_upgrade_but_not_serve_unmigrated():
    session = _db(None)
    assert oc.check_pre_upgrade(session, _Scripts()) == "fresh"
    with pytest.raises(oc.OwnerControlSchemaIncompatible):
        oc.check_schema_compatibility(session, _Scripts())


def test_known_older_revision_may_upgrade():
    session = _db(OLDER)
    assert oc.check_pre_upgrade(session, _Scripts()) == OLDER


def test_rollback_to_pre_controls_refused_under_live_restriction():
    session = _db(REQUIRED, controls=[("channel_audit", "paused")])
    decision = oc.rollback_decision(session, OLDER, _Scripts())
    assert decision["allowed"] is False
    assert "قيود مالك نافذة" in decision["reason"]


def test_rollback_allowed_when_open_and_schema_downgraded_first():
    session = _db(OLDER, archive=[("channel_audit", "open")])
    decision = oc.rollback_decision(session, OLDER, _Scripts())
    assert decision["allowed"] is True


def test_rollback_refused_when_schema_newer_than_target():
    # Even with every surface open, redeploying the previous release
    # before downgrading the schema is refused declared.
    session = _db(REQUIRED, controls=[("channel_audit", "open")])
    decision = oc.rollback_decision(session, OLDER, _Scripts())
    assert decision["allowed"] is False
    assert "أحدث من إصدار التراجع" in decision["reason"]


def test_rollback_to_compatible_target_allowed_under_restriction():
    session = _db(REQUIRED, controls=[("channel_audit", "restricted")])
    decision = oc.rollback_decision(session, REQUIRED, _Scripts())
    assert decision["allowed"] is True


def test_rollback_to_unknown_target_refused():
    session = _db(REQUIRED, controls=[])
    decision = oc.rollback_decision(session, "20990101_future", _Scripts())
    assert decision["allowed"] is False
