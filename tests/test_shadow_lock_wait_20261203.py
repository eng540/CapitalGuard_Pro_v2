from types import SimpleNamespace

from capitalguard.application.services import frictionless_ingestion_service as f


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar(self):
        return self._value


class _Sess:
    """Fake session: SHOW lock_timeout answers the transaction's current
    value (the bounded 10s set at transaction begin)."""

    def __init__(self, name, current="10s"):
        self.stmts = []
        self._name = name
        self._current = current

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name=self._name))

    def execute(self, stmt):
        self.stmts.append(str(stmt))
        return _Result(self._current)


def test_postgres_restores_previous_lock_wait_not_reset():
    # RESET lock_timeout would restore the session default (0 = no
    # limit), discarding the bounded 10s the transaction began with and
    # letting a later lock wait run to statement_timeout (30s). The
    # previous value must be captured and restored exactly.
    s = _Sess("postgresql", current="10s")
    previous = f._short_lock_wait(s)
    f._restore_lock_wait(s, previous)
    assert s.stmts == [
        "SHOW lock_timeout",
        "SET LOCAL lock_timeout = 3000",
        "SET LOCAL lock_timeout = '10s'",
    ]
    assert not any("RESET" in stmt for stmt in s.stmts)


def test_postgres_unprovable_previous_restores_bounded_default():
    s = _Sess("postgresql", current=None)
    previous = f._short_lock_wait(s)
    f._restore_lock_wait(s, previous)
    assert s.stmts[-1] == "SET LOCAL lock_timeout = 10000"
    assert not any("RESET" in stmt for stmt in s.stmts)


def test_other_dialects_untouched():
    s = _Sess("sqlite")
    assert f._short_lock_wait(s) is None
    f._restore_lock_wait(s, None)
    assert s.stmts == []


def test_restore_skips_aborted_transaction_so_original_error_surfaces():
    # After a failed flush the session is inactive until rollback; a
    # SET LOCAL there raises PendingRollbackError and masks the lock
    # timeout (proven on real PostgreSQL: test_shadow_lock_wait_pg).
    s = _Sess("postgresql", current="10s")
    s.is_active = False
    f._restore_lock_wait(s, "10s")
    assert s.stmts == []
