import re
import pytest
from capitalguard.application.services import parsing_service as ps


def _targets(text):
    src = open(ps.__file__, encoding="utf-8").read()
    m = re.search(r"tpat = r'(.*)'\n", src)
    tm = re.search(m.group(1), text, re.IGNORECASE)
    return tm.group("t").split() if tm else []  # m is None -> AttributeError, fails loudly


@pytest.mark.parametrize("text", ["Tp2 11:54", "11:54 Tp2 hit", "Tp2 15:20\nnext", "TP2:11:54", "TP2 11:54 TP3 12:30"])
def test_update_line_clock_hour_is_not_a_target(text):
    assert _targets(text) == []


@pytest.mark.parametrize("text,expected", [
    ("Targets 100 110 120", ["100", "110", "120"]),
    ("TP1 100 110", ["100", "110"]),
    ("TP2 100", ["100"]),
    ("TP1: 100 TP2: 110", ["100"]),
    ("TP100 110", ["100", "110"]),
    ("TP 100 110@50", ["100", "110@50"]),
    ("targets 1.5K 2K", ["1.5K", "2K"]),
    ("TP1:100 TP2:110", ["100"]),
    ("TP1:89,000", ["89,000"]),
    ("Target1:100", ["100"]),
    ("TARGET 1:100", ["100"]),
    ("TP1 :100", ["100"]),
    ("tp1:100\ntp2:110", ["100"]),
    ("TP1 100 11:54", ["100"]),
    ("TP3 120 11:54", ["120"]),
    ("11:54 Tp2 hit\nTargets 100 110", ["100", "110"]),
])
def test_real_targets_still_parse(text, expected):
    assert _targets(text) == expected
