"""The ONE definition of an unconfirmed WATCH item (owner item 1, v4.1 line 205: a market that was not stated is not tracked).

A WATCH item (tracking_kind 'WATCH') whose market was ASSUMED (market_assumed is True) has no price subscription and no tracking
until the owner confirms the market. Every place that decides "does this row enter the price index" calls this function; nothing
else in the code base may spell the condition (a test greps for it)."""
from typing import Any


def is_unconfirmed_watch(item: Any) -> bool:
    return getattr(item, "tracking_kind", None) == "WATCH" and getattr(item, "market_assumed", None) is True
