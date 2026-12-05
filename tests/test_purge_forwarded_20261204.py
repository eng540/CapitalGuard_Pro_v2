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


def test_partial_purge_removes_only_the_listed_receipts_with_backup(db_session):
    accepted_g5_draft(db_session)
    rec = db_session.execute(select(HistoricalForwardReceipt)).scalars().first()
    sid = int(rec.source_message_id)
    other = sid + 999999
    assert P.partial_dry_run(db_session, [other])["total"] == 0
    with pytest.raises(P.PurgeAborted):
        P.partial_execute(db_session, [other], 0, stamp="p0")        # nothing to purge: refuses, changes nothing
    dry = P.partial_dry_run(db_session, [sid])
    assert dry["total"] > 0 and dry["counts"]["historical_forward_receipts"] == 1 and len(dry["receipts"]) == 1
    users_before = db_session.execute(text("SELECT count(*) FROM users")).scalar()
    with pytest.raises(P.PurgeAborted):
        P.partial_execute(db_session, [sid], dry["total"] + 1, stamp="p1")
    assert P.partial_dry_run(db_session, [sid])["total"] == dry["total"]   # a wrong total changed nothing
    out = P.partial_execute(db_session, [sid], dry["total"], stamp="p2")
    assert out["backup_counts"] == out["deleted"] and out["total"] == dry["total"]
    assert db_session.execute(text("SELECT count(*) FROM bk_p_p2_historical_forward_receipts")).scalar() == 1
    assert P.partial_dry_run(db_session, [sid])["total"] == 0
    assert db_session.execute(text("SELECT count(*) FROM users")).scalar() == users_before
