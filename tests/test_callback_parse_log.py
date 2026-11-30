"""CallbackBuilder.parse failure log carries the exception type only (no callback data, no exception text)."""
import logging

from capitalguard.interfaces.telegram import keyboards
from capitalguard.interfaces.telegram.keyboards import CallbackBuilder

SECRET = "SECRET-cb-ABC123"


class _Boom:
    def split(self, sep):
        raise RuntimeError("detail " + SECRET)

    def __str__(self):
        return "data " + SECRET

    __repr__ = __str__


def test_parse_failure_logs_type_only_and_still_returns_error_dict():
    records = []

    class H(logging.Handler):
        def emit(self, record):
            records.append(record)

    h = H(level=logging.DEBUG)
    lg = keyboards.logger
    old = (lg.level, lg.disabled)
    lg.addHandler(h)
    lg.setLevel(logging.DEBUG)
    lg.disabled = False
    try:
        out = CallbackBuilder.parse(_Boom())
    finally:
        lg.removeHandler(h)
        lg.setLevel(old[0])
        lg.disabled = old[1]
    assert out["error"] == "Parsing failed"
    assert records, "the failure sink was not reached"
    text = "\n".join(r.getMessage() + repr(r.args) + str(r.exc_info) for r in records)
    assert SECRET not in text
    assert "RuntimeError" in text


def test_normal_parse_unchanged():
    assert CallbackBuilder.parse("a:b:c:d") == {"raw": "a:b:c:d", "namespace": "a", "action": "b", "params": ["c", "d"]}
