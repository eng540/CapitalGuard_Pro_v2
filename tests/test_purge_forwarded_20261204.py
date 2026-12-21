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
    # The standalone G5 fixture has no verified receipt/study owner. Partial purge must refuse it until both agree.
    with pytest.raises(P.PurgeAborted, match="AMBIGUOUS_STUDY_SCOPE"):
        P.partial_dry_run(db_session, [sid])
    from capitalguard.infrastructure.db.repository import UserRepository
    owner = UserRepository(db_session).find_or_create(telegram_id=999903, first_name="Synthetic owned study")
    rec.forwarding_user_id = rec.batch.requested_by_user_id = owner.id
    db_session.flush()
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


@pytest.mark.parametrize("same_owner", [True, False])
def test_admin_exact_preview_deletes_only_one_channel_across_colliding_message_numbers(tmp_path, monkeypatch, same_owner):
    import asyncio
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from sqlalchemy import create_engine
    from sqlalchemy.orm import scoped_session, sessionmaker
    from capitalguard.application.services.frictionless_ingestion_service import FrictionlessIngestionService
    from capitalguard.application.services.historical_forwarding_service import ForwardedMessageInput, HistoricalForwardingService
    from capitalguard.infrastructure.db import uow
    from capitalguard.infrastructure.db.models import Channel, ChannelCatalog
    from capitalguard.infrastructure.db.models.base import Base
    from capitalguard.infrastructure.db.repository import UserRepository
    from capitalguard.interfaces.telegram import admin_commands

    engine = create_engine(f"sqlite:///{tmp_path / 'purge_collision.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(uow, "SessionScoped", scoped_session(sessions))
    monkeypatch.setattr(admin_commands, "_is_admin", lambda _: True)
    intake = FrictionlessIngestionService()
    forwarding = HistoricalForwardingService()
    posted = datetime(2025, 1, 1, tzinfo=timezone.utc)
    try:
        with sessions.begin() as session:
            first = UserRepository(session).find_or_create(telegram_id=999901, first_name="Fixture")
            second = first if same_owner else UserRepository(session).find_or_create(telegram_id=999902, first_name="Fixture")
            found = []
            first_owner_id, second_owner_id = first.id, second.id
            for i, owner in enumerate((first, second)):
                cid = -100999900 - i
                ref = f"FIXTURE{i}"
                catalog = ChannelCatalog(telegram_channel_id=cid, channel_code=ref, public_ref=ref, title=ref)
                session.add(catalog)
                session.flush()
                session.add(Channel(analyst_id=owner.id, channel_catalog_id=catalog.id, telegram_channel_id=cid, is_active=True))
                session.flush()
                message = ForwardedMessageInput(receiver_chat_id=owner.telegram_user_id, receiver_message_id=11+i,
                                                forwarding_user_id=owner.id, source_chat_id=cid, source_message_id=77,
                                                source_origin_type="CHANNEL", source_message_timestamp=posted,
                                                raw_text="Market analysis: uncertainty")
                if i:
                    assert forwarding.stage_clean_analysis(session, batch_id=found[0][0], message=message) is None
                receipt = intake.stage_preauthorized_clean_analysis(session, message=message)
                assert receipt is not None and receipt.raw_text is None and receipt.validation_status == "CLASSIFIED_ONLY"
                found.append((receipt.batch_id, receipt.id, cid, catalog.id))
                assert forwarding.preview_batch(session, batch_id=receipt.batch_id).channel_message_cohort["observed_messages"] == 1
            assert found[0][0] != found[1][0]
        out = AsyncMock()
        update = SimpleNamespace(effective_chat=SimpleNamespace(id=999910, type="private"),
                                 effective_user=SimpleNamespace(id=999910), message=SimpleNamespace(reply_text=out))
        update.effective_chat.type = "group"
        asyncio.run(admin_commands.purge_forwarded_cmd(update, SimpleNamespace(args=["ids", "77"])))
        out.assert_not_awaited()
        update.effective_chat.type = "private"

        def admin(*args):
            asyncio.run(admin_commands.purge_forwarded_cmd(update, SimpleNamespace(args=list(args))))
            return out.await_args.args[0]

        ambiguous = admin("ids", "77")
        assert "لم يُحذف شيء" in ambiguous and "ids execute" not in ambiguous
        with sessions() as session, pytest.raises(P.PurgeAborted, match="AMBIGUOUS_SOURCE_MESSAGE_ID"):
            P.partial_execute(session, [77], 2, stamp="forbidden_bare")
        first_post, second_post = [f"{cid}:77" for _, _, cid, _ in found]
        across = admin("ids", first_post, second_post)
        assert "دراسة واحدة" in across and "ids execute" not in across
        exact = admin("ids", first_post)
        assert f"{found[0][1]}:{found[0][2]}/77" in exact and f"{found[1][1]}:{found[1][2]}/77" not in exact
        command = exact.split("/purge_forwarded ")[-1].split()
        assert command[:3] == ["ids", "execute", "1"] and command[-1] == first_post
        scope_reply = admin(*command[:-1], second_post)  # same count, different rows
        assert "تغيّر نطاق الحذف منذ الجرد" in scope_reply and "SCOPE_CHANGED" not in scope_reply
        assert "الاستخدام" in admin(*command[:-1], "77")           # bare execute is never accepted
        with sessions() as session:
            assert len(session.scalars(select(HistoricalForwardReceipt)).all()) == 2
        # The same exact pair can also enter a separately authorized existing study.
        # Neither that second study nor a change of ownership may be inferred by the purge.
        with sessions.begin() as session:
            catalog_id = found[0][3]
            second_owner = session.get(User, second_owner_id)
            extra = forwarding.start_batch(session, channel_catalog_id=catalog_id, requested_by_user_id=second_owner_id,
                                           expected_source_chat_id=found[0][2])
            extra_receipt = forwarding.stage_clean_analysis(session, batch_id=extra.id, message=ForwardedMessageInput(
                receiver_chat_id=second_owner.telegram_user_id, receiver_message_id=15, forwarding_user_id=second_owner_id,
                source_chat_id=found[0][2], source_message_id=77, source_origin_type="CHANNEL",
                source_message_timestamp=posted, raw_text="Market analysis: uncertainty"))
            assert extra_receipt is not None and extra_receipt.batch_id != found[0][0]
            extra_id, extra_batch_id = extra_receipt.id, extra.id
        refused = admin("ids", first_post)
        assert "دراسة واحدة" in refused and "ids execute" not in refused
        execute_reply = admin(*command)
        assert "دراسة واحدة موثّقة" in execute_reply and "AMBIGUOUS_STUDY_SCOPE" not in execute_reply
        with sessions.begin() as session:
            assert len(session.scalars(select(HistoricalForwardReceipt)).all()) == 3
            # Remove the synthetic conflicting receipt only to exercise the previously verified single-study case.
            session.delete(session.get(HistoricalForwardReceipt, extra_id))
            assert session.get(type(extra), extra_batch_id).requested_by_user_id == second_owner_id
        # Even a second retained revision of the exact post in the same study cannot be silently removed.
        with sessions.begin() as session:
            first_owner = session.get(User, first_owner_id)
            original = session.get(HistoricalForwardReceipt, found[0][1])
            duplicate = HistoricalForwardReceipt(
                batch_id=original.batch_id, forwarding_user_id=first_owner_id, receiver_chat_id=first_owner.telegram_user_id,
                receiver_message_id=16, source_chat_id=original.source_chat_id, source_message_id=77, source_origin_type="CHANNEL",
                source_message_timestamp=posted, source_message_revision=1, validation_status="CLASSIFIED_ONLY",
                content_hash=original.content_hash, metadata_json=original.metadata_json,
            )
            session.add(duplicate)
            session.flush()
            assert duplicate.id != found[0][1]
            duplicate_id = duplicate.id
        assert "أكثر من إيصال" in admin("ids", first_post)
        execute_reply = admin(*command)
        assert "أكثر من إيصال" in execute_reply and "MULTIPLE_RECEIPTS_FOR_SOURCE_POST" not in execute_reply
        with sessions.begin() as session:
            assert len(session.scalars(select(HistoricalForwardReceipt)).all()) == 3
            session.delete(session.get(HistoricalForwardReceipt, duplicate_id))
        assert "تم الحذف الجزئي" in admin(*command)
        with sessions() as session:
            assert session.get(User, first_owner_id) is not None
            assert [r.id for r in session.scalars(select(HistoricalForwardReceipt))] == [found[1][1]]
            assert [forwarding.preview_batch(session, batch_id=bid).channel_message_cohort["observed_messages"]
                    for bid, _, _, _ in found] == [0, 1]
        stale_reply = admin(*command)  # cannot reuse a stale preview after a successful delete
        assert "تغيّر نطاق الحذف منذ الجرد" in stale_reply and "SCOPE_CHANGED" not in stale_reply
        unique = admin("ids", "77")
        assert unique.split("/purge_forwarded ")[-1].split()[-1] == second_post
    finally:
        engine.dispose()
