"""regex_parser must not change the process-wide Decimal precision (it used to set prec=18 at import,
which made test_price_validity_accepts_fresh_price_inside_risk_envelope fail intermittently)."""
import subprocess
import sys
from decimal import getcontext
from pathlib import Path

ROOT = Path(__file__).parents[1]
AI = ROOT / "ai_service"


def test_import_does_not_change_global_precision():
    code = (
        "import sys; sys.path.insert(0, %r)\n"
        "from decimal import getcontext\n"
        "before = getcontext().prec\n"
        "from services import regex_parser\n"
        "assert getcontext().prec == before, (before, getcontext().prec)\n"
        "assert before == 28\n" % str(AI)
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=str(AI))
    assert r.returncode == 0, r.stderr[-500:]


def test_parse_runs_in_18_digit_context_and_restores_global():
    sys.path.insert(0, str(AI))
    from services import regex_parser

    seen = {}

    def spy(*a, **k):
        seen["prec"] = getcontext().prec
        return None

    orig = regex_parser._parse_with_regex_impl
    regex_parser._parse_with_regex_impl = spy
    try:
        before = getcontext().prec
        regex_parser.parse_with_regex("x")
    finally:
        regex_parser._parse_with_regex_impl = orig
    assert seen["prec"] == 18
    assert getcontext().prec == before
