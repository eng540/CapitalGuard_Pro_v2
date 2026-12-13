from types import SimpleNamespace
from decimal import Decimal

from capitalguard.domain.entities import RecommendationStatus
from capitalguard.interfaces.telegram.ui_texts import calculate_real_pnl


def test_user_trade_history_uses_stored_pnl():
    user_trade_entity = SimpleNamespace(
        entry=Decimal("76.900"),
        side=SimpleNamespace(value="SHORT"),
        status=RecommendationStatus.CLOSED,
        events=[],
        exit_price=Decimal("77.000"),
        final_pnl_percentage=Decimal("-0.13"),
    )

    result = calculate_real_pnl(user_trade_entity)

    assert result["total_pnl"] == -0.13
    assert result["weighted_exit_price"] == 77.0


def test_native_card_uses_stored_weighted_return_and_margin_not_last_exit():
    from capitalguard.interfaces.telegram.ui_texts import _margin_return_line

    close = SimpleNamespace(event_type='FINAL_CLOSE', event_data={
        'mode': 'NATIVE_BREAKOUT', 'revision': 'r1', 'result_basis': 'WEIGHTED_EXITS', 'weighted_price_return_pct': '0.5',
    })
    native = SimpleNamespace(entry=Decimal(100), exit_price=Decimal(90), side='LONG', leverage_x=10,
                             status=RecommendationStatus.CLOSED, events=[close],
                             native_order_kind='BREAKOUT', native_acceptance_revision='r1')
    assert calculate_real_pnl(native)['total_pnl'] == 0.5
    assert '+5.00%' in _margin_return_line(native)
    close.event_data['weighted_price_return_pct'] = '1e-400'
    assert calculate_real_pnl(native)['total_pnl'] is None
    assert _margin_return_line(native) == ''
    close.event_data['weighted_price_return_pct'] = '0.0001'
    native.leverage_x = 125
    assert '+0.01%' in _margin_return_line(native)
    del close.event_data['weighted_price_return_pct']
    assert calculate_real_pnl(native)['total_pnl'] is None
    assert _margin_return_line(native) == ''

    native.events = []
    assert calculate_real_pnl(native)['total_pnl'] is None
    assert _margin_return_line(native) == ''
