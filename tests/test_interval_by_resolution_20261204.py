"""P0-1: the replay resolution is 1m (adaptive) for every post age; it is never chosen by how old the post is."""
from datetime import datetime, timedelta, timezone

import pytest

from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService

END = datetime(2026, 12, 4, 8, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("days", [0, 1, 2, 3, 10, 11, 45, 46, 120, 180, 181, 400])
def test_interval_is_one_minute_for_every_post_age(days):
    assert HistoricalForwardingService._auto_replay_interval(END - timedelta(days=days), END) == "1m"
