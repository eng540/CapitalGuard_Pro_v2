"""Open-to-all owner controls: the persisted row is the only decision.

No process cache exists to consult: two sessions over one store stand
for two workers, a fresh session stands for a restarted worker, and a
rolled-back save must leave no restriction anywhere.
"""
import pytest

from capitalguard.application.services import owner_controls as oc


class FakeRow:
    def __init__(self, surface_key):
        self.surface_key = surface_key
        self.state = self.reason = self.updated_by_telegram_id = self.updated_at = None


class FakeSession:
    """One worker's session over a shared store (the database)."""

    def __init__(self, store=None):
        self.store = {} if store is None else store
        self.pending = {}
        self.reads = 0

    def get(self, model, key, populate_existing=False):
        self.reads += 1
        row = self.pending.get(key) or self.store.get(key)
        return row if row is not None and row.state else None  # no row yet

    def add(self, row):
        self.pending[row.surface_key] = row

    def flush(self):
        pass

    def expire_all(self):
        pass

    def begin_nested(self):
        from contextlib import contextmanager

        @contextmanager
        def savepoint():
            snapshot = dict(self.pending)
            try:
                yield
            except Exception:
                self.pending = snapshot
                raise
        return savepoint()

    def commit(self):
        for key, row in self.pending.items():
            self.store[key] = row
        self.pending.clear()

    def rollback(self):
        self.pending.clear()


@pytest.fixture
def store():
    # set_control instantiates the real model; substitute the row class
    # by pre-seeding rows so no database is needed for the unit logic.
    return {key: FakeRow(key) for key in
            ("channel_audit", "historical_intake", "web_personal_reads")}


def _seeded(store):
    session = FakeSession(store)
    return session


def test_toggleable_surfaces_open_to_trader_by_default(store):
    session = _seeded(store)
    for key in ("channel_audit", "historical_intake", "web_personal_reads"):
        assert oc.effective(key, session)["state"] == oc.OPEN
        assert oc.role_allowed(key, "trader", session) is True
    # Identity tier without a workspace role stays out; isolation unchanged.
    assert oc.role_allowed("channel_audit", "user", session) is False
    assert session.reads > 0  # every decision read the store


def test_every_surface_declares_state_and_reason(store):
    for control in oc.list_controls(_seeded(store)):
        assert control["state"] in oc.STATES
        assert control["label"] and control["reason"]


def test_restriction_is_read_from_db_by_other_worker_and_after_restart(store):
    writer, other_worker = _seeded(store), _seeded(store)
    oc.set_control(writer, "channel_audit", oc.RESTRICTED, "صيانة مؤقتة", 1)
    writer.commit()
    # A different worker, and a fresh session (restarted worker), decide
    # from the persisted row alone.
    for session in (other_worker, _seeded(store)):
        assert oc.role_allowed("channel_audit", "trader", session) is False
        assert oc.role_allowed("channel_audit", "analyst", session) is True
        assert "صيانة" in oc.effective("channel_audit", session)["reason"]
    oc.set_control(writer, "channel_audit", oc.OPEN, "", 1)
    writer.commit()
    assert oc.role_allowed("channel_audit", "trader", _seeded(store)) is True


def test_failed_save_leaves_no_restriction_anywhere(store):
    writer = _seeded(store)
    oc.set_control(writer, "historical_intake", oc.RESTRICTED, "لن يحفظ", 1)
    writer.rollback()  # the save failed; nothing was persisted
    assert not hasattr(oc, "_cache")  # and no process memory remembers it
    assert oc.role_allowed("historical_intake", "trader", _seeded(store)) is True


def test_paused_is_the_only_global_stop_and_personal_reads_owner_exception(store):
    session = _seeded(store)
    oc.set_control(session, "channel_audit", oc.RESTRICTED, "للمحلل فقط", 1)
    session.commit()
    assert oc.globally_paused("channel_audit", _seeded(store)) is False
    oc.set_control(session, "channel_audit", oc.PAUSED, "إيقاف عام", 1)
    session.commit()
    assert oc.globally_paused("channel_audit", _seeded(store)) is True
    for role in ("trader", "analyst", "admin"):
        assert oc.role_allowed("channel_audit", role, _seeded(store)) is False
    # Personal reads restricted: owner exception; paused: nobody.
    oc.set_control(session, "web_personal_reads", oc.RESTRICTED, "صيانة", 1)
    session.commit()
    assert oc.role_allowed("web_personal_reads", "admin", _seeded(store)) is True
    assert oc.role_allowed("web_personal_reads", "analyst", _seeded(store)) is False
    oc.set_control(session, "web_personal_reads", oc.PAUSED, "إيقاف عام", 1)
    session.commit()
    assert oc.role_allowed("web_personal_reads", "admin", _seeded(store)) is False


def test_no_session_no_decision_and_unreadable_policy_fails_closed(store):
    with pytest.raises(oc.OwnerControlUnavailable):
        oc.effective("channel_audit")
    with pytest.raises(oc.OwnerControlUnavailable):
        oc.role_allowed("channel_audit", "trader", None)

    class BrokenSession(FakeSession):
        def get(self, model, key, populate_existing=False):
            raise RuntimeError("connection lost")

    with pytest.raises(oc.OwnerControlUnavailable):
        oc.effective("channel_audit", BrokenSession(store))

    class PreMigrationSession(FakeSession):
        def get(self, model, key, populate_existing=False):
            raise RuntimeError('relation "owner_surface_controls" does not exist')

        def execute(self, statement, params=None):
            raise RuntimeError(
                'relation "owner_surface_controls_archive" does not exist')

    # Main table AND archive absent: the schema is incompatible with
    # this version. Refuse declared (503 Arabic), never guess open --
    # an incompatible app/schema pair must not serve restricted
    # surfaces as if unrestricted.
    with pytest.raises(oc.OwnerControlSchemaIncompatible) as refused:
        oc.effective("channel_audit", PreMigrationSession(store))
    assert refused.value.code == "OWNER_CONTROL_SCHEMA_INCOMPATIBLE"
    assert "غير متوافق" in refused.value.message
    with pytest.raises(oc.OwnerControlSchemaIncompatible):
        oc.role_allowed("channel_audit", "trader", PreMigrationSession(store))


def test_downgraded_worker_enforces_archived_restriction_not_open(store):
    # Reviewer blocker: after a DB downgrade the restriction survives in
    # the archive, but a new worker read the missing main table as
    # "pre-migration, therefore open" and let the trader through. The
    # archived state must stay in force until re-upgrade.
    class _Result:
        def __init__(self, row):
            self._row = row

        def first(self):
            return self._row

    class DowngradedSession(FakeSession):
        archived = {
            "channel_audit": (oc.RESTRICTED, "صيانة مؤقتة بقرار المالك"),
            "web_personal_reads": (oc.PAUSED, "إيقاف عام بقرار المالك"),
        }

        def get(self, model, key, populate_existing=False):
            raise RuntimeError('relation "owner_surface_controls" does not exist')

        def execute(self, statement, params=None):
            return _Result(self.archived.get((params or {}).get("key")))

    worker = DowngradedSession(store)  # a fresh worker, post-downgrade
    control = oc.effective("channel_audit", worker)
    assert control["state"] == oc.RESTRICTED  # never silently open
    assert "صيانة مؤقتة" in control["reason"]  # declared reason survives
    assert oc.role_allowed("channel_audit", "trader", DowngradedSession(store)) is False
    assert oc.role_allowed("channel_audit", "analyst", DowngradedSession(store)) is True
    assert oc.role_allowed("channel_audit", "admin", DowngradedSession(store)) is True
    assert oc.globally_paused("channel_audit", DowngradedSession(store)) is False
    # Archived global pause blocks everyone, owner included.
    assert oc.globally_paused("web_personal_reads", DowngradedSession(store)) is True
    for role in ("trader", "analyst", "admin"):
        assert oc.role_allowed("web_personal_reads", role, DowngradedSession(store)) is False
    # A surface with no archived row: the main schema is still absent,
    # so the version cannot prove it was open -- declared refusal,
    # not a guessed open.
    with pytest.raises(oc.OwnerControlSchemaIncompatible):
        oc.role_allowed("historical_intake", "trader", DowngradedSession(store))
    # Changing a control while downgraded is refused with a declared
    # reason; the archived restriction cannot be silently lifted.
    with pytest.raises(oc.OwnerControlSchemaIncompatible):
        oc.set_control(DowngradedSession(store), "channel_audit", oc.OPEN, "", 1)

    class BrokenArchiveSession(DowngradedSession):
        def execute(self, statement, params=None):
            raise RuntimeError("connection lost")

    # An unreadable archive fails closed, never open.
    with pytest.raises(oc.OwnerControlUnavailable):
        oc.effective("channel_audit", BrokenArchiveSession(store))

    class UnknownArchivedStateSession(DowngradedSession):
        archived = {"channel_audit": ("surprise", "حالة غريبة")}

    # A corrupt archived state is paused, not an open door.
    assert oc.effective(
        "channel_audit", UnknownArchivedStateSession(store))["state"] == oc.PAUSED
    assert oc.role_allowed(
        "channel_audit", "trader", UnknownArchivedStateSession(store)) is False


def test_restriction_requires_declared_reason_and_toggleable_surface(store):
    session = _seeded(store)
    with pytest.raises(ValueError):
        oc.set_control(session, "channel_audit", oc.RESTRICTED, "  ", 1)
    with pytest.raises(ValueError):
        oc.set_control(session, "channel_audit", oc.PAUSED, "", 1)
    with pytest.raises(ValueError):
        oc.set_control(session, "billing_and_execution", oc.OPEN, "", 1)
    with pytest.raises(ValueError):
        oc.effective("nope", session)


def test_concurrent_first_saves_upsert_atomically(tmp_path):
    """Two workers saving the same surface for the first time at once:
    no unhandled IntegrityError, exactly one row, and the final state
    is one of the two declared saves (never a torn mix)."""
    import threading

    import sqlalchemy as sa
    from sqlalchemy.orm import sessionmaker

    from capitalguard.infrastructure.db.models.base import Base
    from capitalguard.infrastructure.db.models.owner_surface_control import (
        OwnerSurfaceControl,
    )

    engine = sa.create_engine(
        f"sqlite:///{tmp_path}/controls.db",
        connect_args={"check_same_thread": False, "timeout": 30})
    with engine.begin() as conn:
        conn.execute(sa.text("PRAGMA journal_mode=WAL"))
        conn.execute(sa.text("PRAGMA busy_timeout=30000"))
    OwnerSurfaceControl.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    barrier = threading.Barrier(2)
    errors = []

    def save(state, reason):
        session = factory()
        try:
            barrier.wait(timeout=10)
            oc.set_control(session, "channel_audit", state, reason, 1)
            session.commit()
        except Exception as exc:  # collected, asserted below
            errors.append(exc)
            session.rollback()
        finally:
            session.close()

    threads = [
        threading.Thread(target=save, args=(oc.RESTRICTED, "قيد أول")),
        threading.Thread(target=save, args=(oc.PAUSED, "إيقاف أول")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors, errors
    session = factory()
    rows = session.query(OwnerSurfaceControl).all()
    assert len(rows) == 1
    assert (rows[0].state, rows[0].reason) in {
        (oc.RESTRICTED, "قيد أول"), (oc.PAUSED, "إيقاف أول")}
    session.close()
    engine.dispose()


def test_failed_upsert_preserves_previous_state(tmp_path):
    """A save that fails mid-transaction leaves the previous persisted
    state exactly as it was -- no half-applied restriction."""
    import sqlalchemy as sa
    from sqlalchemy.orm import sessionmaker

    from capitalguard.infrastructure.db.models.owner_surface_control import (
        OwnerSurfaceControl,
    )

    engine = sa.create_engine(f"sqlite:///{tmp_path}/controls.db")
    OwnerSurfaceControl.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    session = factory()
    oc.set_control(session, "channel_audit", oc.RESTRICTED, "القيد السابق", 1)
    session.commit()
    oc.set_control(session, "channel_audit", oc.PAUSED, "لن يحفظ", 1)
    session.rollback()
    fresh = factory()
    control = oc.effective("channel_audit", fresh)
    assert control["state"] == oc.RESTRICTED
    assert control["reason"] == "القيد السابق"
    session.close()
    fresh.close()
    engine.dispose()
