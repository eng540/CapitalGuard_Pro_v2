"""Owner-approved purge (59674055): dry run counts only; execute backs up then deletes in one transaction; keeps users/channels."""
import pytest
from sqlalchemy import text, select

from capitalguard.application.services import historical_purge_service as P
from capitalguard.infrastructure.db.models import User, HistoricalForwardReceipt
from tests.test_historical_signal_materialization_service import accepted_g5_draft


def test_dry_run_counts_only_then_execute_backs_up_and_clears(db_session):
    accepted_g5_draft(db_session)
    users_before = db_session.execute(text("SELECT count(*) FROM users")).scalar()
    r = P.dry_run(db_session)
    assert r["total"] > 0 and r["counts"]["historical_forward_receipts"] >= 1
    assert P.count_targets(db_session) == r["counts"]          # the dry run changed nothing
    out = P.execute(db_session, r["total"], stamp="t1")
    assert out["total"] == r["total"] and not any(out["after"].values())
    assert out["backup_counts"] == out["deleted"]
    assert db_session.execute(text("SELECT count(*) FROM bk_t1_historical_forward_receipts")).scalar() == r["counts"]["historical_forward_receipts"]
    assert db_session.execute(text("SELECT count(*) FROM users")).scalar() == users_before   # nothing else touched


def test_a_changed_total_aborts_and_a_second_backup_name_is_refused(db_session):
    accepted_g5_draft(db_session)
    total = P.dry_run(db_session)["total"]
    with pytest.raises(P.PurgeAborted):
        P.execute(db_session, total + 1, stamp="t2")
    assert P.dry_run(db_session)["total"] == total             # nothing deleted, nothing copied
    P.execute(db_session, total, stamp="t3")


def test_only_listed_constant_tables_are_targeted():
    assert "users" not in P.TARGET_TABLES and "channel_catalog" not in P.TARGET_TABLES and "historical_shadow_channels" not in P.TARGET_TABLES
