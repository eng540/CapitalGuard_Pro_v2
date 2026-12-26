"""Forward review/edit validation errors show only static Arabic text; other exception text is never echoed."""
import re
from pathlib import Path

import pytest

from capitalguard.interfaces.telegram import forward_parsing_handler as fh

DSN = "postgresql://user:pw@10.0.0.5:5432/db"


@pytest.mark.parametrize("msg,expected", [
    ("Asset symbol cannot be empty.", "أدخل رمز الأصل."),
    ("Side must be LONG or SHORT.", "اختر الاتجاه LONG أو SHORT."),
    ("Invalid price format (must be > 0).", "أدخل سعراً رقمياً أكبر من صفر."),
    ("Invalid targets format or no valid targets found.",
     "أدخل أهدافاً صالحة بصيغة سعر أو سعر@حصة."),
    ("Entry and SL must be positive finite Decimals.",
     "أدخل سعر دخول ووقفاً رقميين أكبر من صفر."),
    ("Targets must be a non-empty list.", "أضف هدفاً واحداً على الأقل."),
    ("No valid target prices found.", "لم يُعثر على أسعار أهداف صالحة."),
    ("Targets close percentages must total at most 100.",
     "اضبط حصص الأهداف بين 0% و100% لكل هدف، ومجموعها لا يتجاوز 100%."),
    ("LONG SL must be < Entry.", "ضع وقف LONG تحت سعر الدخول."),
    ("SHORT SL must be > Entry.", "ضع وقف SHORT فوق سعر الدخول."),
    ("LONG targets must be > Entry.", "ضع كل أهداف LONG فوق سعر الدخول."),
    ("SHORT targets must be < Entry.", "ضع كل أهداف SHORT تحت سعر الدخول."),
    ("Target 2 invalid format.", "أدخل سعراً أكبر من صفر لكل هدف."),
    ("Target 12 price invalid.", "أدخل سعراً أكبر من صفر لكل هدف."),
])
def test_known_static_messages_pass_through(msg, expected):
    assert fh._forward_error_text(ValueError(msg)) == expected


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
