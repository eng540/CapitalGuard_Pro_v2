import pytest
from capitalguard.interfaces.telegram import management_handlers as mh


@pytest.mark.parametrize("lt,expected", [
    ("activated", "📋 <b>🚀 Active Trades</b>"),
    ("tracked", "📋 <b>📡 Tracked Analyst Signals</b>"),
])
def test_known_list_types_keep_titles(lt, expected):
    assert mh._list_header(lt) == expected


def test_unknown_list_type_is_escaped_not_raw_html():
    out = mh._list_header("<b>x</b>&<a href=\"u\">")
    assert "<a" not in out and "</b>x" not in out and "&amp;" in out and "&lt;" in out
    assert out.startswith("📋 <b>") and out.endswith("</b>") and out.count("<b>") == 1
