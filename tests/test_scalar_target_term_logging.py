"""Invalid target terms stay diagnosable without removing the stop evaluation."""
import logging
from decimal import Decimal
from unittest.mock import MagicMock

from capitalguard.application.services import scalar_target_terms as terms
from capitalguard.application.services.alert_service import AlertService
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum, User


def test_scalar_target_invalid_decimal_logs_field_and_keeps_stop_path(caplog):
    invalid = ('undecodable-price-value', 'undecodable-share-value', 'NaN', 'Infinity')
    targets = [
        {'price': invalid[0], 'close_percent': invalid[1]},
        {'price': invalid[2], 'close_percent': invalid[2]},
        {'price': invalid[3], 'close_percent': invalid[3]},
        {'price': '120', 'close_percent': '25'},
        {'price': '121'},
        {'price': '122', 'close_percent': None},
        {'price': '123', 'close_percent': ''},
    ]
    rec = Recommendation(id=1, analyst=User(telegram_user_id=1), asset='BTCUSDT', market='Futures',
                         side='LONG', entry=Decimal(100), stop_loss=Decimal(95), targets=targets,
                         status=RecommendationStatusEnum.ACTIVE)
    alerts = AlertService(MagicMock(), MagicMock(), MagicMock(), MagicMock())
    with caplog.at_level(logging.WARNING, logger=terms.__name__):
        trigger = alerts.build_trigger_data_from_orm(rec)
    assert trigger['id'] == 1 and trigger['stop_loss'] == Decimal(95)
    levels = trigger['scalar_target_terms'].levels
    assert levels[:3] == ((('INVALID', invalid[0]), ('INVALID', invalid[1])),
                         (('INVALID', 'NaN'), ('INVALID', 'NaN')),
                         (('INVALID', 'Infinity'), ('INVALID', 'Infinity')))
    assert levels[3:] == ((Decimal('120'), Decimal('25')), (Decimal('121'), None), (Decimal('122'), None), (Decimal('123'), ('INVALID', '')))
    assert list(alerts.recommendation_window_effects(trigger, Decimal(94), Decimal(94), Decimal(94))) == [
        ('STOP', Decimal(94), None, False),
    ]

    diagnostics = [record for record in caplog.records if record.name == terms.__name__]
    expected_fields = [f'targets[{index}].{field}' for index in range(1, 4) for field in ('price', 'close_percent')] + ['targets[7].close_percent']
    assert len(diagnostics) == len(expected_fields)
    for record, field in zip(diagnostics, expected_fields):
        message = record.getMessage()
        assert record.levelno == logging.WARNING
        assert f'field={field}; input_type=str' in message
        assert not record.exc_info and not any(value in message for value in invalid)
