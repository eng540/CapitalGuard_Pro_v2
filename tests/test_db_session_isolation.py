"""Regression guard for the db_session fixture's transaction isolation.

The dedup-ledger flake (test_first_signal_is_accepted_and_recorded failing only under some
pytest-randomly orders) came from the fixture joining an external transaction whose BEGIN was
never emitted: the pysqlite dialect defers lazy autobegin until the first DML, so the session's
first SAVEPOINT became the outermost statement and releasing it committed the transaction for
real. Any test that committed after service code used begin_nested() (e.g.
DedupLedgerService.check_and_record) leaked its rows into later tests.

The fixture now opens an explicit driver-level BEGIN. This test fails on the old fixture and
passes on the fixed one, in any execution order.
"""


def test_db_session_runs_inside_a_real_driver_transaction(db_session):
    raw = db_session.connection().connection.driver_connection
    assert raw.in_transaction is True, (
        "db_session is not wrapped in a real driver transaction: a commit after a savepoint "
        "would leak rows into later tests"
    )
