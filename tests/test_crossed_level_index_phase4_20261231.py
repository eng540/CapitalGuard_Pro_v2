"""Architecture phase 4 acceptance: crossed-level index (blueprint 6.5).

The six level-index scenarios with literal expected outcomes, plus the
fixed reference result set reduced through the governing entry-plan
reducer so results match the current engine exactly.
"""
from decimal import Decimal

import pytest

from capitalguard.domain.crossed_level_index import (
    CrossedLevelIndex, IndexedLevel, levels_for_plan, to_plan_effects)
from capitalguard.domain.entry_plan import EntryPlan, ordered_entry_plan

D = Decimal


def level(rec, kind, price, side='LONG', market='Futures', symbol='BTCUSDT', **kw):
    return IndexedLevel(rec, market, symbol, side, kind, D(price), **kw)


def weighted_plan():
    return EntryPlan.from_terms([
        {'price': '48600', 'weight': '60'},
        {'price': '48200', 'weight': '40'},
    ])


# -- Scenario 1: one jump over two targets and a stop ---------------------
def test_jump_over_two_targets_and_stop_extracts_in_crossing_order():
    # One upward jump crosses TP1, the trailing stop ratcheted between the
    # targets, then TP2.  Raw extraction returns all three in crossing
    # order; directional hits are the two targets, because a LONG stop is
    # hit on the way down, and it stays indexed for the return.
    index = CrossedLevelIndex()
    index.add(level('r1', 'TARGET', '52000', share=D(50), target=2))
    index.add(level('r1', 'TRAILING_STOP', '51500'))
    index.add(level('r1', 'TARGET', '51000', share=D(50), target=1))
    raw = index.crossed(market='Futures', symbol='BTCUSDT',
                        previous_price=D('50000'), new_price=D('53000'))
    assert [(c.level.kind, str(c.execution_price)) for c in raw] == [
        ('TARGET', '51000'), ('TRAILING_STOP', '51500'), ('TARGET', '52000')]
    result = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                               previous_price=D('50000'), new_price=D('53000'))
    assert [(c.level.kind, str(c.execution_price)) for c in result.crossings] == [
        ('TARGET', '51000'), ('TARGET', '52000')]
    back = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                             previous_price=D('53000'), new_price=D('51400'))
    assert [(c.level.kind, str(c.execution_price)) for c in back.crossings] == [
        ('TRAILING_STOP', '51500')]  # consumed targets never cross twice


# -- Scenario 2: multiple targets with shares -----------------------------
def test_targets_close_only_declared_shares_denominator_unchanged():
    plan = EntryPlan.from_terms([{'price': '48600', 'weight': '100'}])
    index = CrossedLevelIndex()
    index.bulk_add(levels_for_plan(
        recommendation_id='r1', market='Futures', symbol='BTCUSDT', side='LONG',
        plan=plan, targets=[(D('49400'), D('50')), (D('49900'), D('50'))],
        stop_price=D('47800'), filled_legs={0}))
    first = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                              previous_price=D('49000'), new_price=D('49500'))
    assert [c.level.target for c in first.crossings] == [1]
    effects = to_plan_effects(
        [type(first.crossings[0])(level('r1', 'ENTRY', '48600', state='PENDING', leg=0), D('48600'), 'DOWN')]
        + list(first.crossings), evidence_prefix='e1')
    state = ordered_entry_plan(plan, effects)
    assert state.closed_share == D('50') and state.remaining_planned_share == D('50')
    assert state.funded_share == D('100')  # denominator never changes


# -- Scenario 3: fixed stop jumped, then price returns --------------------
def test_fixed_stop_jump_then_return_closes_at_written_stop():
    plan = EntryPlan.from_terms([{'price': '48600', 'weight': '100'}])
    index = CrossedLevelIndex()
    index.bulk_add(levels_for_plan(
        recommendation_id='r1', market='Futures', symbol='BTCUSDT', side='LONG',
        plan=plan, targets=[(D('49400'), D('100'))], stop_price=D('47800'),
        filled_legs={0}))
    jump = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                             previous_price=D('48500'), new_price=D('47000'))
    assert [(c.level.kind, str(c.execution_price)) for c in jump.crossings] == [
        ('STOP', '47800')]  # written stop, not the post-jump 47000
    effects = to_plan_effects(
        [type(jump.crossings[0])(level('r1', 'ENTRY', '48600', state='PENDING', leg=0), D('48600'), 'DOWN')]
        + list(jump.crossings), evidence_prefix='e3')
    state = ordered_entry_plan(plan, effects)
    assert state.exits == ((D('47800'), D('100')),)
    assert round(state.planned_return_pct(plan, 'LONG'), 4) == D('-1.6461')


# -- Scenario 4: trailing stop and break-even -----------------------------
def test_trailing_and_break_even_move_without_closing_until_crossed():
    index = CrossedLevelIndex()
    index.add(level('r1', 'STOP', '47800'))
    index.add(level('r1', 'TARGET', '49400', share=D(50), target=1))
    # TP1 crossed; stop ratchets to break-even at entry. Moving is no event.
    with pytest.raises(ValueError):
        index.move_stop('r1', market='Futures', symbol='BTCUSDT',
                        new_price=D('47000'), kind='TRAILING_STOP')  # never loosens
    moved = index.move_stop('r1', market='Futures', symbol='BTCUSDT',
                            new_price=D('48600'), kind='BREAK_EVEN')
    assert moved.kind == 'BREAK_EVEN'
    above = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                              previous_price=D('49200'), new_price=D('48800'))
    assert above.crossings == ()  # not closed before the moved stop is crossed
    crossed = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                                previous_price=D('48800'), new_price=D('48500'))
    assert [(c.level.kind, str(c.execution_price)) for c in crossed.crossings] == [
        ('BREAK_EVEN', '48600')]
    # The crossed stop was consumed; it cannot be moved or crossed again.
    with pytest.raises(KeyError):
        index.move_stop('r1', market='Futures', symbol='BTCUSDT',
                        new_price=D('49000'), kind='TRAILING_STOP')


# -- Scenario 5: pending LIMIT, zone, weighted (literal sub-scenarios) ----
def test_zone_first_edge_fills_100_far_edge_does_nothing():
    plan = EntryPlan.from_terms([{'price': '48600', 'price_to': '48200', 'weight': '100'}])
    index = CrossedLevelIndex()
    index.bulk_add(levels_for_plan(
        recommendation_id='zone', market='Futures', symbol='BTCUSDT', side='LONG',
        plan=plan, targets=[(D('49400'), D('100'))], stop_price=D('47800')))
    touch = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                              previous_price=D('49000'), new_price=D('48500'))
    assert [str(c.execution_price) for c in touch.crossings] == ['48600']
    state = ordered_entry_plan(plan, to_plan_effects(touch.crossings, evidence_prefix='z'))
    assert state.funded_share == D('100') and state.entry_basis == D('48600')
    # Both edges in one jump still fill once, at the first touched edge.
    index2 = CrossedLevelIndex()
    index2.bulk_add(levels_for_plan(
        recommendation_id='zone', market='Futures', symbol='BTCUSDT', side='LONG',
        plan=plan, targets=[(D('49400'), D('100'))], stop_price=D('47800')))
    both = index2.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                              previous_price=D('49000'), new_price=D('48000'))
    effects = to_plan_effects(both.crossings, evidence_prefix='z2')
    assert len(effects) == 1 and effects[0].price == D('48600')


def test_zone_untouched_no_entry():
    plan = EntryPlan.from_terms([{'price': '48600', 'price_to': '48200', 'weight': '100'}])
    index = CrossedLevelIndex()
    index.bulk_add(levels_for_plan(
        recommendation_id='zone', market='Futures', symbol='BTCUSDT', side='LONG',
        plan=plan, targets=[(D('49400'), D('100'))], stop_price=D('47800')))
    result = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                               previous_price=D('49500'), new_price=D('48800'))
    assert result.crossings == ()


def test_weighted_legs_fund_declared_shares():
    plan = weighted_plan()
    index = CrossedLevelIndex()
    index.bulk_add(levels_for_plan(
        recommendation_id='w', market='Futures', symbol='BTCUSDT', side='LONG',
        plan=plan, targets=[(D('49400'), D('50')), (D('49900'), D('50'))],
        stop_price=D('47800')))
    first = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                              previous_price=D('49000'), new_price=D('48500'))
    state = ordered_entry_plan(plan, to_plan_effects(first.crossings, evidence_prefix='w1'))
    assert state.funded_share == D('60')  # 40% declared unfunded, not normalized
    second = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                               previous_price=D('48500'), new_price=D('48100'))
    effects = to_plan_effects(first.crossings, evidence_prefix='w1') + \
        to_plan_effects(second.crossings, evidence_prefix='w2', start_position=1)
    state = ordered_entry_plan(plan, effects)
    assert state.funded_share == D('100') and state.entry_basis == D('48440')


def test_stop_below_second_leg_fills_it_first_then_closes_full():
    plan = weighted_plan()
    index = CrossedLevelIndex()
    index.bulk_add(levels_for_plan(
        recommendation_id='w', market='Futures', symbol='BTCUSDT', side='LONG',
        plan=plan, targets=[(D('49400'), D('100'))], stop_price=D('47800')))
    fill1 = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                              previous_price=D('49000'), new_price=D('48500'))
    drop = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                             previous_price=D('48500'), new_price=D('47700'))
    assert [(c.level.kind, str(c.execution_price)) for c in drop.crossings] == [
        ('ENTRY', '48200'), ('STOP', '47800')]  # second leg fills before the stop
    effects = to_plan_effects(fill1.crossings, evidence_prefix='s1') + \
        to_plan_effects(drop.crossings, evidence_prefix='s2', start_position=1)
    state = ordered_entry_plan(plan, effects)
    assert state.funded_share == D('100') and state.cancelled == ()
    assert state.exits == ((D('47800'), D('100')),)
    assert round(state.planned_return_pct(plan, 'LONG'), 4) == D('-1.3196')


def test_target_before_second_leg_cancels_it_result_on_funded_only():
    plan = weighted_plan()
    index = CrossedLevelIndex()
    index.bulk_add(levels_for_plan(
        recommendation_id='w', market='Futures', symbol='BTCUSDT', side='LONG',
        plan=plan, targets=[(D('49400'), D('100'))], stop_price=D('47800')))
    fill1 = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                              previous_price=D('49000'), new_price=D('48500'))
    target = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                               previous_price=D('48500'), new_price=D('49500'))
    effects = to_plan_effects(fill1.crossings, evidence_prefix='t1') + \
        to_plan_effects(target.crossings, evidence_prefix='t2', start_position=1)
    state = ordered_entry_plan(plan, effects)
    assert state.cancelled == (1,) and state.funded_share == D('60')
    assert round(state.planned_return_pct(plan, 'LONG'), 4) == D('0.9877')


def test_unproven_gap_crossing_second_leg_and_stop_is_held():
    plan = weighted_plan()
    index = CrossedLevelIndex()
    index.bulk_add(levels_for_plan(
        recommendation_id='w', market='Futures', symbol='BTCUSDT', side='LONG',
        plan=plan, targets=[(D('49400'), D('100'))], stop_price=D('47800')))
    index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                      previous_price=D('49000'), new_price=D('48500'))
    gap = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                            previous_price=D('48500'), new_price=D('47700'),
                            proven_continuous=False)
    assert gap.crossings == ()  # no invented order, no invented result
    assert gap.held == (('w', 'UNPROVEN_ORDER_STOP_VS_ENTRY_OR_TARGET'),)
    # Finer aggTrades evidence proves the order: the same event releases
    # exactly the held crossings, second leg first, then the written stop.
    released = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                                 previous_price=D('48500'), new_price=D('47700'),
                                 proven_continuous=True)
    assert [(c.level.kind, str(c.execution_price)) for c in released.crossings] == [
        ('ENTRY', '48200'), ('STOP', '47800')]


# -- Scenario 6: duplicate event / log re-read ----------------------------
def test_duplicate_event_has_no_second_effect():
    index = CrossedLevelIndex()
    index.add(level('r1', 'TARGET', '49400', share=D(100), target=1))
    first = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=7,
                              previous_price=D('49000'), new_price=D('49500'))
    again = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=7,
                              previous_price=D('49000'), new_price=D('49500'))
    older = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=3,
                              previous_price=D('49000'), new_price=D('49500'))
    assert len(first.crossings) == 1
    assert again.duplicate and again.crossings == ()
    assert older.duplicate and older.crossings == ()


# -- Fixed reference set ---------------------------------------------------
def test_reference_weighted_result_matches_governing_reducer():
    plan = weighted_plan()
    index = CrossedLevelIndex()
    index.bulk_add(levels_for_plan(
        recommendation_id='w', market='Futures', symbol='BTCUSDT', side='LONG',
        plan=plan, targets=[(D('49400'), D('50')), (D('49900'), D('50'))],
        stop_price=D('47800')))
    effects, position = [], 0
    for event_id, prev, new in [(1, '49000', '48100'), (2, '48100', '50000')]:
        result = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=event_id,
                                   previous_price=D(prev), new_price=D(new))
        batch = to_plan_effects(result.crossings, evidence_prefix=f'r{event_id}',
                                start_position=position)
        effects.extend(batch)
        position += len(batch)
    state = ordered_entry_plan(plan, tuple(effects))
    assert state.entry_basis == D('48440')
    assert round(state.planned_return_pct(plan, 'LONG'), 4) == D('2.4996')


def test_reference_web_weighted_average_1528():
    plan = EntryPlan.from_terms([
        {'price': '1530', 'weight': '60'}, {'price': '1525', 'weight': '40'}])
    index = CrossedLevelIndex()
    index.bulk_add(levels_for_plan(
        recommendation_id='web', market='Futures', symbol='ETHUSDT', side='LONG',
        plan=plan, targets=[(D('1600'), D('100'))], stop_price=D('1500')))
    result = index.apply_event(market='Futures', symbol='ETHUSDT', event_id=1,
                               previous_price=D('1550'), new_price=D('1520'))
    state = ordered_entry_plan(plan, to_plan_effects(result.crossings, evidence_prefix='web'))
    assert state.entry_basis == D('1528') and state.funded_share == D('100')


def test_short_and_market_isolation():
    index = CrossedLevelIndex()
    index.add(level('s1', 'TARGET', '46000', side='SHORT', share=D(100), target=1))
    index.add(level('s1', 'STOP', '49500', side='SHORT'))
    index.add(level('spot', 'TARGET', '49400', market='Spot', share=D(100), target=1))
    futures = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                                previous_price=D('48000'), new_price=D('45500'))
    assert [(c.level.recommendation_id, c.level.kind) for c in futures.crossings] == [
        ('s1', 'TARGET')]  # a Spot level is never crossed by a Futures price
    spot = index.apply_event(market='Spot', symbol='BTCUSDT', event_id=1,
                             previous_price=D('49000'), new_price=D('49500'))
    assert [c.level.recommendation_id for c in spot.crossings] == ['spot']


def test_held_bucket_never_returned_live_and_closed_consumes_nothing():
    index = CrossedLevelIndex()
    index.add(level('held', 'STOP', '47800', state='HELD'))
    index.add(level('live', 'STOP', '47800'))
    result = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                               previous_price=D('48500'), new_price=D('47700'))
    assert [c.level.recommendation_id for c in result.crossings] == ['live']
    assert index.remove_recommendation('live') == 0  # crossed stop already consumed
    assert index.remove_recommendation('held') == 1
    assert len(index) == 0


def test_query_touches_only_crossed_levels_at_scale():
    index = CrossedLevelIndex()
    index.bulk_add(
        level(f'r{i}', 'TARGET', str(10000 + i), share=D(100), target=1)
        for i in range(50000))
    result = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                               previous_price=D('30000'), new_price=D('30010'))
    assert [str(c.execution_price) for c in result.crossings] == [
        str(30001 + i) for i in range(10)]


# -- Reviewer blockers: held-event fencing --------------------------------
def _held_weighted_index():
    plan = weighted_plan()
    index = CrossedLevelIndex()
    index.bulk_add(levels_for_plan(
        recommendation_id='w', market='Futures', symbol='BTCUSDT', side='LONG',
        plan=plan, targets=[(D('49400'), D('100'))], stop_price=D('47800')))
    index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                      previous_price=D('49000'), new_price=D('48500'))
    gap = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                            previous_price=D('48500'), new_price=D('47700'),
                            proven_continuous=False)
    assert gap.held and gap.crossings == ()
    return index


def test_held_recommendation_is_fenced_from_next_event():
    # Event N+1 must not affect a recommendation held by event N: its
    # target crossing is deferred behind the held event, not returned,
    # and releases only after N is proven, in event order.
    index = _held_weighted_index()
    nxt = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=3,
                            previous_price=D('47700'), new_price=D('49500'))
    assert nxt.crossings == ()
    assert nxt.held == (('w', 'HELD_PENDING_EARLIER_EVENT'),)
    released = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                                 previous_price=D('48500'), new_price=D('47700'),
                                 proven_continuous=True)
    assert [(c.level.kind, str(c.execution_price)) for c in released.crossings] == [
        ('ENTRY', '48200'), ('STOP', '47800'), ('TARGET', '49400')]


def test_second_held_event_never_overwrites_first():
    index = _held_weighted_index()
    # Another recommendation is held by a later unproven event in the
    # same scope; the first held event must survive intact.
    plan = weighted_plan()
    index.bulk_add(levels_for_plan(
        recommendation_id='x', market='Futures', symbol='BTCUSDT', side='LONG',
        plan=plan, targets=[(D('49400'), D('100'))], stop_price=D('47800'),
        filled_legs={0}))
    gap2 = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=3,
                             previous_price=D('48500'), new_price=D('47700'),
                             proven_continuous=False)
    assert ('x', 'UNPROVEN_ORDER_STOP_VS_ENTRY_OR_TARGET') in gap2.held
    first = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                              previous_price=D('48500'), new_price=D('47700'),
                              proven_continuous=True)
    assert [c.level.recommendation_id for c in first.crossings] == ['w', 'w']
    second = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=3,
                               previous_price=D('48500'), new_price=D('47700'),
                               proven_continuous=True)
    assert [c.level.recommendation_id for c in second.crossings] == ['x', 'x']


def test_replay_held_after_next_event_releases_in_order_only():
    index = _held_weighted_index()
    # N+1 crosses only another recommendation and proceeds; replaying
    # the held N afterwards releases exactly N, once, and a second
    # replay is a duplicate with no effect.
    index.add(level('other', 'TARGET', '49400', share=D(100), target=1))
    nxt = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=3,
                            previous_price=D('49000'), new_price=D('49500'))
    assert [c.level.recommendation_id for c in nxt.crossings] == ['other']
    released = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                                 previous_price=D('48500'), new_price=D('47700'),
                                 proven_continuous=True)
    # The deferred target from event 3 follows the held event in order.
    assert [(c.level.kind, str(c.execution_price)) for c in released.crossings] == [
        ('ENTRY', '48200'), ('STOP', '47800'), ('TARGET', '49400')]
    again = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                              previous_price=D('48500'), new_price=D('47700'),
                              proven_continuous=True)
    assert again.duplicate and again.crossings == ()


def test_remove_recommendation_cleans_held_and_deferred():
    index = _held_weighted_index()
    index.apply_event(market='Futures', symbol='BTCUSDT', event_id=3,
                      previous_price=D('47700'), new_price=D('49500'))
    removed = index.remove_recommendation('w')
    assert removed >= 1
    assert len(index) == 0
    replay = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                               previous_price=D('48500'), new_price=D('47700'),
                               proven_continuous=True)
    assert replay.crossings == () and replay.held == ()


def test_range_query_is_binary_search_over_parallel_keys():
    class CountingList(list):
        def __init__(self, rows=()):
            super().__init__(rows)
            self.accesses = 0

        def __getitem__(self, item):
            self.accesses += 1
            return super().__getitem__(item)

    index = CrossedLevelIndex()
    index.bulk_add(
        level(f'r{i}', 'TARGET', str(10000 + i), share=D(100), target=1)
        for i in range(50000))
    bucket = index._buckets[('Futures', 'BTCUSDT', 'ACTIVE')]
    assert len(bucket.keys) == len(bucket.levels) == 50000
    assert bucket.keys == sorted(bucket.keys)
    assert all(key[0] == lvl.price for key, lvl in zip(bucket.keys, bucket.levels))
    bucket.keys = CountingList(bucket.keys)
    result = index.crossed(market='Futures', symbol='BTCUSDT',
                           previous_price=D('30000'), new_price=D('30010'),
                           state='ACTIVE')
    assert [str(c.execution_price) for c in result] == [
        str(30001 + i) for i in range(10)]
    # Two binary searches over 50k keys touch O(log n) entries, never a
    # linear scan or a rebuilt price list.
    assert bucket.keys.accesses < 100



def test_deferred_unproven_ambiguous_becomes_held_not_released():
    index = CrossedLevelIndex()
    index.add(level('w', 'ENTRY', '48200', state='PENDING', share=D(40), leg=1))
    index.add(level('w', 'STOP', '47800'))
    index.add(level('w', 'BREAK_EVEN', '47200'))
    index.add(level('w', 'ENTRY', '47000', state='PENDING', share=D(10), leg=2))
    gap = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                            previous_price=D('48500'), new_price=D('47700'),
                            proven_continuous=False)
    assert gap.held and gap.crossings == ()
    with pytest.raises(ValueError):
        index.move_stop('w', market='Futures', symbol='BTCUSDT',
                        new_price=D('49000'), kind='TRAILING_STOP')
    index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                      previous_price=D('47700'), new_price=D('46900'),
                      proven_continuous=False)
    released = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                                 previous_price=D('48500'), new_price=D('47700'),
                                 proven_continuous=True)
    assert [c.level.kind for c in released.crossings] == ['ENTRY', 'STOP']
    assert released.held == (('w', 'UNPROVEN_ORDER_STOP_VS_ENTRY_OR_TARGET'),)
    second = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                               previous_price=D('47700'), new_price=D('46900'),
                               proven_continuous=True)
    assert [(c.level.kind, str(c.execution_price)) for c in second.crossings] == [
        ('BREAK_EVEN', '47200'), ('ENTRY', '47000')]


def test_zone_deferred_far_edge_never_fills_after_held_near_edge_consumed():
    # N: unproven jump crosses the near zone edge and a stop inside the
    # zone, so the recommendation is held/frozen.  N+1 crosses the far
    # edge, which defers behind the held event.  Replaying N proven
    # consumes the near edge and removes its far-edge sibling; the stale
    # deferred far edge must be filtered, never fill the leg a second
    # 100%.
    plan = EntryPlan.from_terms([{'price': '48600', 'price_to': '48200', 'weight': '100'}])
    index = CrossedLevelIndex()
    index.bulk_add(levels_for_plan(
        recommendation_id='zone', market='Futures', symbol='BTCUSDT', side='LONG',
        plan=plan, targets=[(D('49400'), D('100'))], stop_price=D('48400')))
    held = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                             previous_price=D('49000'), new_price=D('48300'),
                             proven_continuous=False)
    assert held.crossings == ()
    assert held.held == (('zone', 'UNPROVEN_ORDER_STOP_VS_ENTRY_OR_TARGET'),)
    deferred = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                                 previous_price=D('48300'), new_price=D('48100'))
    assert deferred.crossings == ()
    assert deferred.held == (('zone', 'HELD_PENDING_EARLIER_EVENT'),)
    released = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                                 previous_price=D('49000'), new_price=D('48300'),
                                 proven_continuous=True)
    assert [(c.level.kind, str(c.execution_price)) for c in released.crossings] == [
        ('ENTRY', '48600'), ('STOP', '48400')]
    effects = to_plan_effects(released.crossings, evidence_prefix='zone-n')
    assert [e.kind for e in effects] == ['FILL', 'STOP']
    state = ordered_entry_plan(plan, effects)
    assert state.funded_share == D('100') and state.entry_basis == D('48600')


def test_zone_deferred_edges_across_n1_n2_fill_leg_once():
    # N holds the recommendation (target vs stop unproven); N+1 defers
    # the near zone edge and N+2 defers the far edge.  When N is proven,
    # the drain releases the near edge first and must filter the stale
    # far edge in N+2 instead of filling the same leg again.
    plan = EntryPlan.from_terms([{'price': '48600', 'price_to': '48200', 'weight': '100'}])
    index = CrossedLevelIndex()
    index.bulk_add(levels_for_plan(
        recommendation_id='zone', market='Futures', symbol='BTCUSDT', side='LONG',
        plan=plan, targets=[(D('49400'), D('50'))], stop_price=D('47800')))
    index.add(level('zone', 'ENTRY', '49500', state='PENDING', share=D(10), leg=1))
    index.add(level('zone', 'STOP', '49300'))
    held = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                             previous_price=D('49600'), new_price=D('49200'),
                             proven_continuous=False)
    assert held.crossings == () and held.held
    near = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=2,
                             previous_price=D('49000'), new_price=D('48500'))
    far = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=3,
                            previous_price=D('48500'), new_price=D('48100'))
    assert near.crossings == () and far.crossings == ()
    released = index.apply_event(market='Futures', symbol='BTCUSDT', event_id=1,
                                 previous_price=D('49600'), new_price=D('49200'),
                                 proven_continuous=True)
    entries = [c for c in released.crossings
               if c.level.kind == 'ENTRY' and c.level.leg == 0]
    assert [(str(c.execution_price), str(c.level.share)) for c in entries] == [
        ('48600', '100')]
    effects = to_plan_effects(entries, evidence_prefix='zone-n12')
    state = ordered_entry_plan(plan, effects)
    assert state.funded_share == D('100') and state.entry_basis == D('48600')
