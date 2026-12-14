from decimal import Decimal
from types import SimpleNamespace

from capitalguard.domain.entities import RecommendationStatus
from capitalguard.interfaces.telegram.ui_texts import _build_status_dashboard


def test_pending_cancel_card_uses_terminal_event_not_zero_exit():
    row = SimpleNamespace(status=RecommendationStatus.CLOSED, entry=Decimal('100'),
                          exit_price=None, events=[SimpleNamespace(event_type='PENDING_CANCELLED')])
    text = _build_status_dashboard(row)
    assert 'CANCELLED BEFORE ACTIVATION' in text
    assert 'TRADE CLOSED' not in text and 'Exit:' not in text and 'Result:' not in text


def test_closed_card_does_not_infer_cancellation_from_missing_price():
    row = SimpleNamespace(status=RecommendationStatus.CLOSED, entry=Decimal('100'),
                          exit_price=None, events=[], side='LONG')
    assert 'TRADE CLOSED' in _build_status_dashboard(row)
