from decimal import Decimal as D
from capitalguard.application.services.alert_service import AlertService
a = AlertService.__new__(AlertService)
# Market at 100. Tick candle low=99.9 high=100.1.
low, high = D('99.9'), D('100.1')
print('LONG LIMIT entry 95  (buy below market) activates now?', a._is_price_condition_met('LONG', low, high, D('95'), 'ENTRY'))
print('LONG STOP_MARKET entry 105 (buy above market) activates now?', a._is_price_condition_met('LONG', low, high, D('105'), 'ENTRY'), '<- order_type is not an input')
print('SHORT STOP_MARKET entry 95 (sell below market) activates now?', a._is_price_condition_met('SHORT', low, high, D('95'), 'ENTRY'), '<- order_type is not an input')
print('SHORT LIMIT entry 105 (sell above market) activates now?', a._is_price_condition_met('SHORT', low, high, D('105'), 'ENTRY'))
