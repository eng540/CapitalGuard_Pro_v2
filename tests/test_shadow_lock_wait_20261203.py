from types import SimpleNamespace

from capitalguard.application.services import frictionless_ingestion_service as f


class _Sess:
    def __init__(self, name):
        self.stmts = []
        self._name = name

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name=self._name))

    def execute(self, stmt):
        self.stmts.append(str(stmt))


def test_postgres_sets_and_restores_short_lock_wait():
    s = _Sess("postgresql")
    f._short_lock_wait(s)
    f._restore_lock_wait(s)
    assert s.stmts == ["SET LOCAL lock_timeout = 3000", "RESET lock_timeout"]


def test_other_dialects_untouched():
    s = _Sess("sqlite")
    f._short_lock_wait(s)
    f._restore_lock_wait(s)
    assert s.stmts == []
