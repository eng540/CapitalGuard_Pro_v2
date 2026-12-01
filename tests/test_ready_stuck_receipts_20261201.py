from capitalguard.interfaces.api import main as m


def test_stuck_receipt_count_never_raises_and_is_none_on_failure(monkeypatch):
    import capitalguard.infrastructure.db.uow as uow

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(uow, "session_scope", boom)
    assert m._stuck_receipt_count() is None
