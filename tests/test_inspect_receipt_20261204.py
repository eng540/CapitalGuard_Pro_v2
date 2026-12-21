"""/inspect_receipt is read-only and prints the stored reading and events of one receipt."""
from capitalguard.application.services.historical_inspect_service import inspect_receipt


class _Q:
    def __init__(self, rows): self.rows = rows
    def filter(self, *a, **k): return self
    def order_by(self, *a, **k): return self
    def limit(self, *a, **k): return self
    def all(self): return self.rows


class _S:
    def query(self, model): return _Q([])


def test_unknown_receipt_is_reported_without_writes():
    assert "لا إيصال" in inspect_receipt(_S(), 1)


def test_retry_state_and_initial_read_failure_are_printed():
    from types import SimpleNamespace
    row = SimpleNamespace(id=5, source_chat_id=-1, source_message_id=7, source_message_timestamp=None,
                          validation_status="STAGED", evidence_id=None,
                          metadata_json={"ai_retry": {"n": 6, "last_at": "2026-12-05T05:03:00+00:00", "notified": "TEXT"},
                                         "ai_read_failure": {"class": "provider_unavailable", "kind": "TEXT"}})

    class S(_S):
        def query(self, model): return _Q([row])

    out = inspect_receipt(S(), 7)
    # The stored failure class is named in Arabic, never printed raw.
    assert "provider_unavailable" not in out and "خدمة قراءة الذكاء الاصطناعي غير متاحة" in out
    assert '"n": 6' in out and "notified" in out


def test_command_is_registered_for_admin_only():
    import inspect
    from capitalguard.interfaces.telegram import admin_commands as a
    src = inspect.getsource(a)
    assert 'CommandHandler("inspect_receipt", inspect_receipt_cmd, filters=admin_filter)' in src
