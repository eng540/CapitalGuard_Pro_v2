# tests/test_f63_nested_session_scope_guard_20261206.py
"""F-63: a session_scope nested in the same task scope must be refused.

The repro (docs/engineering-takeover/repro/repro_f63_nested_session_scope.py)
shows the nested scope reused the outer scoped Session and its exit committed
and removed it: the outer unit of work lost rollback and its uncommitted
changes leaked to other connections. A nested scope now yields the existing
session and exits without commit or remove; the outer scope keeps sole
ownership. Reverting to the old behavior fails tests 1 and 4.
"""
import pytest
from sqlalchemy import text

from capitalguard.infrastructure.db import uow

from tests.test_reconcile_independent_session import registry  # noqa: F401  (real registry fixture + DB cleanup)


def test_nested_scope_shares_session_and_never_closes_outer(registry):  # noqa: F811
    with uow.session_scope() as outer:
        with uow.session_scope() as nested:
            assert nested is outer
        # the nested exit must not commit, close or remove the outer session
        outer.execute(text("SELECT 1"))
        assert uow.SessionScoped.registry.has()


def test_sequential_scopes_are_fine(registry):  # noqa: F811
    with uow.session_scope():
        pass
    with uow.session_scope():
        pass


def test_independent_read_session_allowed_inside_scope(registry):  # noqa: F811
    with uow.session_scope():
        with uow.independent_read_session() as reader:
            reader.execute(text("SELECT 1"))


def test_guard_covers_uow_transaction_pattern(registry):  # noqa: F811
    # What uow_transaction does: a session is registered in the task scope
    # before any service runs. A service opening session_scope() in that state
    # gets the same session, and the nested exit must leave it alive and
    # registered (the exact shape of the F-63 repro).
    handler_session = uow.SessionScoped()
    try:
        with uow.session_scope() as nested:
            assert nested is handler_session
        handler_session.execute(text("SELECT 1"))
        assert uow.SessionScoped.registry.has()
    finally:
        uow.SessionScoped.remove()


from capitalguard.infrastructure.db.models import User  # noqa: E402
from capitalguard.infrastructure.db.repository import UserRepository  # noqa: E402


def test_nested_exit_commits_nothing_and_outer_rollback_holds(registry):  # noqa: F811
    # Outer writes a row uncommitted, the nested scope runs and exits, then the
    # outer unit fails. An independent read must see NOTHING: the nested exit
    # may not have committed, and the outer rollback must still work.
    with pytest.raises(RuntimeError, match="outer fails"):
        with uow.session_scope() as outer:
            UserRepository(outer).find_or_create(telegram_id=4231, first_name="F63B")
            outer.flush()
            with uow.session_scope() as nested:
                nested.execute(text("SELECT 1"))
            raise RuntimeError("outer fails after the nested scope")
    with uow.independent_read_session() as reader:
        assert reader.query(User).filter_by(telegram_user_id=4231).count() == 0


def test_nested_exit_calls_neither_commit_nor_rollback(registry):  # noqa: F811
    # Spy on the shared session: the nested branch must not call commit or
    # rollback at any point. (Mutations that add a commit before or after the
    # nested yield both fail this.)
    calls = []
    with uow.session_scope() as outer:
        outer.commit = lambda: calls.append("commit")  # instance shadow, removed below
        outer.rollback = lambda: calls.append("rollback")
        with uow.session_scope():
            pass
        del outer.commit, outer.rollback  # restore real methods for a clean outer exit
    assert calls == [], calls
