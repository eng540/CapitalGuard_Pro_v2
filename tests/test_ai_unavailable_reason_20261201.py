from types import SimpleNamespace
from contextlib import contextmanager

from capitalguard.interfaces.telegram import historical_forwarding_handler as h


def _reasons(monkeypatch, record):
    receipt = SimpleNamespace(metadata_json={"ai_routing": record})

    @contextmanager
    def scope():
        yield SimpleNamespace(get=lambda model, i: receipt)

    return h._receipt_review_reasons(scope().__enter__() and None, 1) if False else _call(h, monkeypatch, receipt)


def _call(mod, monkeypatch, receipt):
    session = SimpleNamespace(get=lambda model, i: receipt)
    return mod._receipt_review_reasons(session, 1)


def test_provider_failure_gets_honest_reason(monkeypatch):
    out = _reasons(monkeypatch, {"mode": "SHADOW", "failure_class": "AI_PROVIDER_UNAVAILABLE"})
    assert out == [h.AI_UNAVAILABLE_REASON_AR]


def test_other_records_keep_old_behaviour(monkeypatch):
    assert _reasons(monkeypatch, {"mode": "SHADOW", "failure_class": None}) == []
    assert _reasons(monkeypatch, None) == []
