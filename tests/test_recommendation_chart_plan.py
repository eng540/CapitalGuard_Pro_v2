from capitalguard.domain.recommendation_chart import chart_plan


def test_long_distances_planned_risk_shares_and_only_recorded_events():
    event = {'event_type': 'ACTIVATED', 'event_timestamp': '2026-12-18T11:00:00+00:00'}
    result = chart_plan(entry='100', stop='95', side='LONG', targets=[
        {'price': '110', 'close_percent': 60}, {'price': '125', 'close_percent': 40},
    ], events=[event])
    assert result['events'] == [event]
    entry, stop, first, second = result['levels']
    assert entry['distance_pct'] == '0'
    assert stop['distance_pct'] == '-5'
    assert (first['number'], first['price'], first['share_pct'], first['distance_pct'], first['reward_risk']) == (1, '110', '60', '10', '2')
    assert (second['number'], second['share_pct'], second['reward_risk']) == (2, '40', '5')


def test_short_legacy_missing_share_differs_from_explicit_zero():
    plan = chart_plan(entry=100, stop=110, side='SHORT', targets=[80, {'price': 70, 'percent': 0}])
    assert plan['levels'][1]['distance_pct'] == '-10'
    assert plan['levels'][2]['distance_pct'] == '20'
    assert plan['levels'][2]['reward_risk'] == '2'
    assert plan['levels'][2]['share_pct'] is None
    assert plan['levels'][3]['share_pct'] == '0'
    assert plan['events'] == []


def test_stop_at_entry_or_in_profit_and_invalid_values_are_not_planned_risk():
    for stop in [100, 101, 'NaN', 'Infinity', 0]:
        target = chart_plan(entry=100, stop=stop, side='LONG', targets=[110])['levels'][2]
        assert target['reward_risk'] is None
        assert target['distance_pct'] == '10'
    bad = chart_plan(entry='1e-900000000', stop=False, side='LONG', targets=['---'])['levels']
    assert all(row['price'] is None and row['distance_pct'] is None for row in bad)
