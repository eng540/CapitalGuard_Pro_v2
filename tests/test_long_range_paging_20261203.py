from datetime import datetime, timezone
import pytest
import tests.test_fresh_post_replay_20261203 as m

UTC = timezone.utc


@pytest.mark.parametrize("decision", [
    datetime(2024, 10, 20, 22, 0, 51, tzinfo=UTC),  # ICP post, ~2 years old: daily macro spans several 365-day chunks
    datetime(2024, 11, 5, 8, 11, 14, tzinfo=UTC),
    datetime(2025, 12, 3, 0, 0, 0, tzinfo=UTC),     # exactly one chunk
])
def test_long_range_paging_does_not_request_start_equals_end(db_session, decision, monkeypatch):
    m.END = datetime(2026, 12, 3, 14, 44, 0, 344655, tzinfo=UTC)
    res = m._run(db_session, decision, monkeypatch)
    assert res.get("status") in {"COMPLETED", "REPLAY_PARTIAL"}
