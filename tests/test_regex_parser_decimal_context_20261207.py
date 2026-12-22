"""Stage 8: regex_parser is deleted; importing the AI parsing manager
must not change the process-wide Decimal precision."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parents[1]
AI = ROOT / "ai_service"


def test_regex_parser_deleted_and_precision_untouched():
    code = (
        "import sys; sys.path.insert(0, %r)\n"
        "from decimal import getcontext\n"
        "before = getcontext().prec\n"
        "import importlib.util\n"
        "assert importlib.util.find_spec('services.regex_parser') is None\n"
        "from services import parsing_manager\n"
        "assert getcontext().prec == before == 28\n" % str(AI)
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=str(AI))
    assert r.returncode == 0, r.stderr[-500:]
