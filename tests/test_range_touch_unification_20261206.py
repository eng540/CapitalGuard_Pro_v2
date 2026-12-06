"""Range-touch unification (ج): one shared rule for the candle shape and the high/low shape.

Equivalence proof by oracle: the two pre-unification local implementations (macro-replay ~L703 and
hour-pruning ~L1248) are kept here verbatim as references, and the shared statics must agree with them
on every side x is_stop x level placement, including the boundary touches (level == low / == high).
"""
from datetime import datetime, timezone
from decimal import Decimal

from capitalguard.application.services.historical_market_replay_service import (
    HistoricalMarketReplayService as S,
    MarketCandle,
)


def candle(high, low):
    return MarketCandle(asset="BTCUSDT", market="FUTURES", open_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
                        open=Decimal(100), high=Decimal(high), low=Decimal(low), close=Decimal(100),
                        volume=Decimal(1), data_source="t")


def old_macro_range_touches(side, c, level, *, is_stop):       # oracle: pre-unification ~L703
    side = str(side or "").upper()
    if side == "LONG":
        return c.low <= level if is_stop else c.high >= level
    return c.high >= level if is_stop else c.low <= level


def old_prune_range_touches(direction, high, low, level, *, is_stop):   # oracle: pre-unification ~L1248
    if direction == "LONG":
        return low <= level if is_stop else high >= level
    return high >= level if is_stop else low <= level


def test_shared_statics_equal_both_pre_unification_implementations_on_every_placement():
    for side in ("LONG", "SHORT"):
        for is_stop in (True, False):
            for level in (80, 90, 100, 110, 120):              # below low / == low / inside / == high / above high
                c = candle(110, 90)
                level_d = Decimal(level)
                expected_candle = old_macro_range_touches(side, c, level_d, is_stop=is_stop)
                expected_scalars = old_prune_range_touches(side, c.high, c.low, level_d, is_stop=is_stop)
                if is_stop:
                    assert S._candle_stop_hit(side, c, level_d) == expected_candle
                    assert S._range_stop_hit(side, c.high, c.low, level_d) == expected_scalars
                else:
                    assert S._candle_target_hit(side, c, level_d) == expected_candle
                    assert S._range_target_hit(side, c.high, c.low, level_d) == expected_scalars
                assert expected_candle == expected_scalars     # the two old implementations agreed already


def test_shared_statics_normalize_the_side_like_the_old_macro_implementation():
    c = candle(110, 90)
    # Levels 85/115 sit OUTSIDE the range, where the LONG and SHORT branches disagree (e.g. target 115:
    # LONG high>=115 is False, SHORT low<=115 is True) — so a dropped str().upper() flips the answer.
    for side in ("long", "Long", None, ""):                    # the old ~L703 normalized with str().upper()
        for is_stop in (True, False):
            for level in (85, 115):
                expected = old_macro_range_touches(side, c, Decimal(level), is_stop=is_stop)
                got = (S._candle_stop_hit(side, c, Decimal(level)) if is_stop
                       else S._candle_target_hit(side, c, Decimal(level)))
                assert got == expected
