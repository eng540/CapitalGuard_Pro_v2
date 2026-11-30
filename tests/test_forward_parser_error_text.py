"""Forward review/edit validation errors show only static text; other exception text is never echoed."""
import re
from pathlib import Path

import pytest

from capitalguard.interfaces.telegram import forward_parsing_handler as fh

DSN = "postgresql://user:pw@10.0.0.5:5432/db"


@pytest.mark.parametrize("msg", sorted(fh._SAFE_FORWARD_VALIDATION) + ["Target 2 invalid format.", "Target 12 price invalid."])
def test_known_static_messages_pass_through(msg):
    assert fh._forward_error_text(ValueError(msg)) == msg


@pytest.mark.parametrize("exc", [
    ValueError(DSN), ValueError("could not connect to " + DSN), ValueError("Target x price invalid."),
    ValueError("LONG SL must be < Entry. " + DSN), ValueError(""),
    ValueError("Target 2 invalid format. " + DSN), ValueError("Target 2 price invalid.\n" + DSN), ValueError("x Target 2 invalid format."),
    ValueError("Target 1234 price invalid."), RuntimeError("Asset symbol cannot be empty."),
    type("Sub", (ValueError,), {})("Asset symbol cannot be empty."), KeyError(DSN),
])
def test_other_text_is_replaced_by_fixed_line(exc):
    out = fh._forward_error_text(exc)
    assert out == fh._GENERIC_FORWARD_ERROR and "postgresql" not in out and "pw" not in out


def test_handler_source_never_echoes_raw_exception_or_ai_url():
    src = Path(fh.__file__).read_text()
    assert "_h(e)" not in src and "{AI_SERVICE_URL}" not in src
    assert src.count("_forward_error_text(e)") == 2
