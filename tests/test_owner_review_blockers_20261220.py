"""Exact failures identified in the review of d8d03d2d; test real boundaries."""
from decimal import Decimal
import inspect

from telegram.ext import ApplicationBuilder, CommandHandler


def test_incomplete_basis_is_projected_and_kept_separate(db_session):
    from capitalguard.application.services.performance_service import PerformanceService
    from capitalguard.domain.entities import UserType
    from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum
    from capitalguard.infrastructure.db.performance_repository import PerformanceRepository
    from capitalguard.infrastructure.db.repository import UserRepository
    from tests.test_my_trades_view_20261210 import _mk, _press

    user = UserRepository(db_session).find_or_create(telegram_id=9101012, user_type=UserType.TRADER, first_name="Fixture")
    for ref, pnl, basis in (("RV-1", "1.25", "EXITS_INCOMPLETE"), ("RV-2", "-0.25", "EXITS_INCOMPLETE"),
                            ("RV-3", "2.10", "WEIGHTED_EXITS"), ("RV-4", "4.00", None)):
        _mk(db_session, user.id, ref, UserTradeStatusEnum.CLOSED, pnl=Decimal(pnl))
        db_session.flush()
        db_session.query(UserTrade).filter_by(public_ref=ref).one().pnl_basis = basis
    db_session.flush()
    rows = PerformanceRepository(db_session).get_activated_portfolio_summary(user.id)
    assert rows['incomplete_sum'] == Decimal('1.00')
    service = PerformanceService(PerformanceRepository)
    report = service.get_trader_performance_report(db_session, user.id)
    assert report['basis_groups'] == [
        {'basis': 'WEIGHTED_EXITS', 'count': 1, 'sum': '2.10%'},
        {'basis': 'LEGACY_LAST_EXIT', 'count': 1, 'sum': '4.00%'},
        {'basis': 'EXITS_INCOMPLETE', 'count': 2, 'sum': '1.00%'},
    ]
    text = _press(db_session, user, service)
    assert 'مخارج غير مكتملة Incomplete Exits: 1.00%' in text and 'ليس عائداً كاملاً' in text
    assert '7.10%' not in text


def test_card_discloses_verified_source_scope():
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    data = {'asset': 'BTCUSDT', 'side': 'LONG', 'entry': '100', 'stop_loss': '95', 'targets': [{'price': '110'}]}
    # A reading_source alone never proves DIRECT_AUTO channel+message
    # attribution (paste/batch/image paths carry one too): without
    # intake_scope the card must not claim a verified channel post.
    for source in ('ai', 'local_fallback', 'single_truth', None):
        card = build_single_result_card(data, temporal_route='HISTORICAL_CANDIDATE',
            provenance={'reading_source': source}).text
        assert 'التحقق الخاص بمنشور القناة المباشر لا ينطبق هنا' in card
        assert 'منشور قناة موثّق' not in card
        assert 'DIRECT_AUTO' not in card
    for source, expected in [('ai', 'قراءة الذكاء الاصطناعي لمنشور قناة موثّق'),
                             ('local_fallback', 'بديل محلي لمنشور قناة موثّق')]:
        card = build_single_result_card(data, temporal_route='HISTORICAL_CANDIDATE',
            provenance={'intake_scope': 'VERIFIED_DIRECT_CHANNEL_TEXT',
                        'reading_source': source}).text
        assert expected in card
    scoped = {'intake_scope': 'VERIFIED_DIRECT_CHANNEL_TEXT', 'reading_source': 'single_truth'}
    reading = build_single_result_card(data, temporal_route='HISTORICAL_CANDIDATE', provenance=scoped).text
    unavailable = build_single_result_card(data, temporal_route='HISTORICAL_CANDIDATE',
        provenance={**scoped, 'intake_read_available': False}).text
    assert 'قراءة الذكاء الاصطناعي لمنشور قناة موثّق' in reading
    assert 'لم تتوفر قراءة قابلة للاعتماد' in unavailable
    assert 'قراءة الذكاء الاصطناعي لمنشور قناة موثّق' not in unavailable


def test_mytrades_keeps_its_original_command_handler_not_the_hub():
    from capitalguard.interfaces.telegram import commands, management_handlers as mh
    app = ApplicationBuilder().token('123:FakeForTests').build()
    commands.register_commands(app)
    handlers = [handler for group in app.handlers.values() for handler in group
                if isinstance(handler, CommandHandler) and 'mytrades' in handler.commands]
    assert len(handlers) == 1
    assert inspect.unwrap(handlers[0].callback) is inspect.unwrap(mh.my_trades_command_entry)
    assert inspect.unwrap(handlers[0].callback) is not inspect.unwrap(mh.portfolio_command_entry)


def test_interrupted_and_failed_backup_get_bounded_retry(monkeypatch, tmp_path):
    from sqlalchemy import create_engine, insert, select
    from sqlalchemy.orm import sessionmaker
    from capitalguard.infrastructure.db import backup_service as bs
    from capitalguard.infrastructure.db.models import base
    from capitalguard.infrastructure.db.models.backup_schedule import BackupSchedule
    engine = create_engine(f"sqlite:///{tmp_path / 'backup-schedule.db'}")
    with engine.begin() as db:
        BackupSchedule.__table__.create(db)
        db.execute(insert(BackupSchedule).values(id=1, due_epoch=0))
    monkeypatch.setattr(base, 'SessionLocal', sessionmaker(engine))
    t0 = 1_700_000_000
    due = t0 + 1800
    assert bs._next_backup(t0) == (due, None, None)
    assert bs._next_backup(t0 + 23) == (due, None, None)
    expiry, stale_token, _ = bs._next_backup(due)
    assert stale_token and expiry - due == 1800
    with base.SessionLocal.begin() as db:
        assert db.scalar(select(BackupSchedule.due_epoch)) == due
        assert db.scalar(select(BackupSchedule.delivered_epoch)) is None
    assert bs._next_backup(due + 17) == (expiry, None, None)
    _, token, _ = bs._next_backup(expiry)
    assert token and token != stale_token
    assert bs._finish_backup(stale_token, expiry, None) is None
    retry_at = bs._finish_backup(token, expiry + 65, 'DELIVERY_FAILED')
    assert retry_at == expiry + 65 + 1800
    assert bs._next_backup(retry_at - 1) == (retry_at, None, None)
    _, new_token, prior_notice = bs._next_backup(retry_at)
    assert prior_notice == 'DELIVERY_FAILED'
    assert bs._finish_backup(new_token, retry_at + 8, None) == retry_at + 8 + 43200
    assert bs._next_backup(retry_at + 9) == (retry_at + 8 + 43200, None, None)
    with base.SessionLocal.begin() as db:
        assert db.scalar(select(BackupSchedule.delivered_epoch)) == retry_at + 8


def test_historical_card_leverage_label_is_bilingual():
    from capitalguard.interfaces.telegram.presentation_adapter import (
        build_single_result_card, structured_review_card_lines)
    data = {'asset': 'BTCUSDT', 'side': 'SHORT', 'entry': '100', 'stop_loss': '105',
            'targets': [{'price': '90'}], 'leverage': '20x', 'market': 'FUTURES'}
    card = build_single_result_card(data, temporal_route='HISTORICAL_CANDIDATE').text
    assert 'الرافعة \u2066Leverage\u2069: <code>20x</code>' in card
    lines = structured_review_card_lines({'source_leverage': '20'})
    assert any('الرافعة \u2066Leverage\u2069 المكتوبة' in line for line in lines)
