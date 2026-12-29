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
    assert rows['incomplete_sum'] is None and rows['incomplete_trades'] == 2  # outside denominator
    service = PerformanceService(PerformanceRepository)
    report = service.get_trader_performance_report(db_session, user.id)
    assert report['basis_groups'] == [
        {'basis': 'WEIGHTED_EXITS', 'count': 1, 'sum': '2.10%'},
        {'basis': 'LEGACY_LAST_EXIT', 'count': 1, 'sum': '4.00%'},
        {'basis': 'EXITS_INCOMPLETE', 'count': 2, 'sum': None},
    ]
    text = _press(db_session, user, service)
    assert 'مخارج غير مكتملة Incomplete Exits' in text and 'لا نتيجة قابلة للجمع' in text
    assert '7.10%' not in text


def test_card_discloses_verified_source_scope():
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    data = {'asset': 'BTCUSDT', 'side': 'LONG', 'entry': '100', 'stop_loss': '95', 'targets': [{'price': '110'}]}
    # Clean result card: reading provenance (incl. a declared local fallback)
    # and intake scope are announced only on the private preview/confirm
    # surfaces, never here, and never as a verified-channel claim.
    for provenance in ({'reading_source': source}
                       for source in ('ai', 'local_fallback', 'single_truth', None)):
        card = build_single_result_card(data, temporal_route='HISTORICAL_CANDIDATE',
            provenance=provenance).text
        assert 'منشور قناة موثّق' not in card
        assert 'بديل محلي' not in card
        assert 'DIRECT_AUTO' not in card
    scoped = {'intake_scope': 'VERIFIED_DIRECT_CHANNEL_TEXT'}
    for source in ('ai', 'local_fallback', 'single_truth'):
        card = build_single_result_card(data, temporal_route='HISTORICAL_CANDIDATE',
            provenance={**scoped, 'reading_source': source}).text
        assert 'منشور قناة موثّق' not in card and 'بديل محلي' not in card
    unavailable = build_single_result_card(data, temporal_route='HISTORICAL_CANDIDATE',
        provenance={**scoped, 'reading_source': 'single_truth',
                    'intake_read_available': False}).text
    assert 'منشور قناة موثّق' not in unavailable and 'بديل محلي' not in unavailable


def test_mytrades_keeps_its_original_command_handler_not_the_hub():
    from capitalguard.interfaces.telegram import commands, management_handlers as mh
    app = ApplicationBuilder().token('123:FakeForTests').build()
    commands.register_commands(app)
    handlers = [handler for group in app.handlers.values() for handler in group
                if isinstance(handler, CommandHandler) and 'mytrades' in handler.commands]
    assert len(handlers) == 1
    assert inspect.unwrap(handlers[0].callback) is inspect.unwrap(mh.my_trades_command_entry)
    assert inspect.unwrap(handlers[0].callback) is not inspect.unwrap(mh.portfolio_command_entry)



def test_historical_card_leverage_label_is_bilingual():
    from capitalguard.interfaces.telegram.presentation_adapter import (
        build_single_result_card, structured_review_card_lines)
    data = {'asset': 'BTCUSDT', 'side': 'SHORT', 'entry': '100', 'stop_loss': '105',
            'targets': [{'price': '90'}], 'leverage': '20x', 'market': 'FUTURES'}
    card = build_single_result_card(data, temporal_route='HISTORICAL_CANDIDATE').text
    assert 'الرافعة \u2066Leverage\u2069: <code>20x</code>' in card
    lines = structured_review_card_lines({'source_leverage': '20'})
    assert any('الرافعة \u2066Leverage\u2069 المكتوبة' in line for line in lines)
