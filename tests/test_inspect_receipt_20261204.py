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


def test_command_is_registered_for_admin_only():
    import inspect
    from capitalguard.interfaces.telegram import admin_commands as a
    src = inspect.getsource(a)
    assert 'CommandHandler("inspect_receipt", inspect_receipt_cmd, filters=admin_filter)' in src
