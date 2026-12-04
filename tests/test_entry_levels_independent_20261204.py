"""Owner decision 57319353: two entries = two independent levels (no range, no equal weights, no full-size assumption)."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from capitalguard.application.services.entry_levels import UNSPECIFIED, entry_levels, independent_levels
from capitalguard.interfaces.telegram.zones_card import zones_lines

T = datetime(2026, 8, 20, 5, 6, 24, tzinfo=timezone.utc)


def cs(rows):
    return [SimpleNamespace(open_time=T.replace(second=0) + timedelta(minutes=i + 1), low=Decimal(l), high=Decimal(h)) for i, (l, h) in enumerate(rows)]


def test_weights_are_unspecified_unless_the_post_states_them():
    lv = entry_levels("0.00723", "0.0067")
    assert [x["weight"] for x in lv] == [UNSPECIFIED, UNSPECIFIED] and [x["price"] for x in lv] == ["0.00723", "0.0067"]
    assert [x["weight"] for x in entry_levels("0.00723", "0.0067", ["60", "40"])] == ["60", "40"]
    assert [x["weight"] for x in entry_levels("0.00723", "0.0067", ["60"])] == [UNSPECIFIED, UNSPECIFIED]   # partial weights are not used


def test_xai_acceptance_first_level_touched_second_not_and_no_financial_result():
    # XAI LONG: level 1 0.00723 is touched, level 2 0.0067 never is; nothing weighted is produced.
    res = independent_levels("LONG", "0.00723", "0.0067", cs([("0.0075", "0.0078"), ("0.00720", "0.0076"), ("0.0071", "0.0074")]), T)
    assert res["mode"] == "INDEPENDENT_LEVELS" and res["touched_count"] == 1 and res["level_count"] == 2
    assert res["levels"][0]["touched"] and not res["levels"][1]["touched"]
    assert res["weights"] == UNSPECIFIED and res["full_size_assumed"] is False
    assert res["financial_result"] == "UNRESOLVED_WEIGHTS_UNSPECIFIED"
    assert "r_multiple" not in res and "average_entry" not in res


def test_card_says_independent_levels_and_unresolved_result_not_three_zones():
    res = independent_levels("LONG", "0.00723", "0.0067", cs([("0.00720", "0.0076")]), T)
    text = "\n".join(zones_lines(res))
    assert "مستقلة" in text and "غير محسومة" in text and "ثلاث مناطق" not in text and "متساوية" not in text
