from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from capitalguard.application.services.historical_market_replay_service import MarketCandle
from capitalguard.application.services.stale_recommendation_closure_service import verified_closure_window

START = datetime(2026, 12, 15, 1, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)
C0 = MarketCandle('BTCUSDT', 'Spot', START, D('95'), D('103'), D('90'), D('100'), D('1'), 'fixture')
C1 = replace(C0, open_time=START + MINUTE)


def _window(rows, **kw):
    bounds = dict(symbol='BTCUSDT', market='Spot', start=START, end=START + 2 * MINUTE)
    bounds.update(kw)
    return verified_closure_window(candles=rows, **bounds)


def test_complete_window_may_arrive_out_of_order():
    assert _window([C1, C0]) == (C0, C1)


@pytest.mark.parametrize('rows', [[C1], [C0], [C0, C0], [C0, replace(C1, market='Futures')],
                                  [C0, replace(C1, asset='ETHUSDT')], [C0, replace(C1, high=D('97'))],
                                  [C0, replace(C1, open_time=START + 2 * MINUTE)]])
def test_gap_duplicate_wrong_series_or_ohlc_refuses_the_whole_window(rows):
    assert _window(rows) is None


def test_no_inference_for_a_partial_boundary_or_a_forming_last_candle():
    assert _window([C0, C1], start=START + timedelta(seconds=1)) is None
    assert _window([C0, C1], end=START + MINUTE + timedelta(seconds=59)) is None
    assert _window([C0, C1], market=None) is None


def test_shared_recommendation_evaluator_refuses_historical_ambiguity_without_effects():
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.infrastructure.db.models import RecommendationStatusEnum as Status

    owner = AlertService.__new__(AlertService)
    trigger = dict(side='LONG', entry=D('100'), stop_loss=D('90'), order_type='LIMIT',
                   targets=[{'price': '110'}, {'price': '120'}], status=Status.PENDING)
    decide = owner.recommendation_window_effects
    assert list(decide(trigger, D('112'), D('89'), historical=True)) == [('AMBIGUOUS', None, None, False)]
    assert list(decide(trigger, D('112'), D('89'))) == [('INVALIDATE', None, None, False)]
    assert list(decide(trigger, D('102'), D('99'), historical=True)) == [('ACTIVATE', None, None, False)]
    active = dict(trigger, status=Status.ACTIVE)
    assert list(decide(active, D('112'), D('89'), historical=True)) == [('AMBIGUOUS', None, None, False)]
    assert list(decide(active, D('121'), D('99'), historical=True)) == [('AMBIGUOUS', None, None, False)]
    assert list(decide(active, D('112'), D('99'), historical=True)) == [('TARGET', D('110'), 1, False)]
    assert list(decide(dict(active, native_order_kind='BREAKOUT'), D('112'), D('89'), historical=True)) == []


def test_verified_market_window_uses_exact_endpoint_and_price_source():
    from capitalguard.application.services.stale_recommendation_closure_service import verified_market_window
    from capitalguard.infrastructure.market.binance_client import FUTURES_KLINES, SPOT_KLINES

    rows = tuple(replace(c, data_source='BINANCE_SPOT') for c in (C0, C1))
    args = dict(symbol='BTCUSDT', market='Spot', start=START, end=START + 2 * MINUTE)
    assert verified_market_window(candles=rows, endpoint=SPOT_KLINES, **args) == rows
    assert verified_market_window(candles=rows, endpoint=FUTURES_KLINES, **args) is None
    assert verified_market_window(candles=(rows[0], C1), endpoint=SPOT_KLINES, **args) is None


def test_plan_discards_prefix_when_later_candle_order_is_ambiguous():
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.services.stale_recommendation_closure_service import terminal_replay_plan
    from capitalguard.infrastructure.db.models import RecommendationStatusEnum as Status

    alert = AlertService.__new__(AlertService)
    levels = [{'price': '110', 'close_percent': '40'}, {'price': '120', 'close_percent': '60'}]
    trigger = dict(side='LONG', entry=D(100), stop_loss=D(90), order_type='LIMIT', targets=levels,
                   status=Status.PENDING, processed_events=set())
    terms = dict(order_type='LIMIT', exit_strategy='CLOSE_AT_FINAL_TP', targets=levels, profit_stop_active=False)
    enter = replace(C0, low=D(99), high=D(101))
    partial = replace(C1, low=D(100), high=D(111))
    last = replace(partial, open_time=START + 2 * MINUTE, high=D(121), low=D(100))
    plan, refusal = terminal_replay_plan(alert, trigger, terms, (enter, partial, last), D(100))
    assert refusal is None
    assert [effect[0] for effect in plan] == ['ACTIVATE', 'TARGET', 'TARGET', 'FINAL_TARGET']
    plan, refusal = terminal_replay_plan(alert, trigger, terms, (enter, partial, replace(last, low=D(89))), D(100))
    assert plan is None and refusal == 'AMBIGUOUS_INTRACANDLE_ORDER'
    assert not trigger['processed_events'] and trigger['status'] == Status.PENDING


def test_partial_first_candle_is_usable_only_when_it_proves_no_effect_at_all():
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.services.stale_recommendation_closure_service import verified_replay_plan
    from capitalguard.infrastructure.db.models import RecommendationStatusEnum as Status

    alert = AlertService.__new__(AlertService)
    targets = [{'price': '110', 'close_percent': '100'}]
    trigger = dict(side='LONG', entry=D(100), stop_loss=D(90), order_type='LIMIT', targets=targets,
                   status=Status.ACTIVE, processed_events=set())
    terms = dict(order_type='LIMIT', exit_strategy='CLOSE_AT_FINAL_TP', targets=targets, profit_stop_active=False)
    start = START + timedelta(seconds=17)
    no_touch = replace(C0, low=D(96), high=D(104))
    final = replace(C1, low=D(96), high=D(113))
    plan, refusal = verified_replay_plan(alert, trigger, terms, (no_touch, final), D(100), start)
    assert refusal is None and all(effect[3] == final.open_time for effect in plan)
    plan, refusal = verified_replay_plan(alert, trigger, terms, (replace(no_touch, high=D(111)), final), D(100), start)
    assert plan is None and refusal == 'INITIAL_PARTIAL_CANDLE_REQUIRES_ORDERED_POINTS'


def test_stop_uses_the_proven_open_price_not_a_later_close():
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.services.stale_recommendation_closure_service import terminal_replay_plan
    from capitalguard.infrastructure.db.models import RecommendationStatusEnum as Status

    alert = AlertService.__new__(AlertService)
    trigger = dict(side='LONG', entry=D(100), stop_loss=D(90), order_type='LIMIT', targets=[],
                   status=Status.ACTIVE, processed_events=set())
    terms = dict(order_type='LIMIT', stop_loss='90', exit_strategy='CLOSE_AT_FINAL_TP', profit_stop_active=False)
    candle = replace(C0, open=D(88), low=D(80), high=D(99), close=D(83))
    plan, refusal = terminal_replay_plan(alert, trigger, terms, (candle,), D(100))
    assert refusal is None and plan == (('STOP', D(88), None, START),)
    plan, refusal = terminal_replay_plan(alert, trigger, terms, (replace(candle, open=D(95)),), D(100))
    assert plan is None and refusal == 'STOP_OBSERVATION_PRICE_UNPROVEN'
