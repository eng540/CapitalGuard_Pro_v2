"""Legacy publish path: notifier exception text must not enter the report."""
import types

import pytest

SECRET = "s3cr3t-publish-report-DO-NOT-LEAK-7c1d"


@pytest.mark.asyncio
async def test_publish_report_failure_has_type_only_no_exception_text(monkeypatch):
    """Legacy publish path: notifier exception text must not enter the report."""
    from capitalguard.application.services import creation_service as cs

    class _Q:
        def filter(self, *a, **k):
            return self

        def all(self):
            return []

    class _Sess:
        def query(self, *a, **k):
            return _Q()

        def flush(self):
            pass

        def add(self, *a, **k):
            pass

    class _Repo:
        def __init__(self, session):
            pass

        def list_by_analyst(self, uid, only_active=True):
            return [types.SimpleNamespace(telegram_channel_id=-100)]

    class _Notifier:
        bot_username = "b"

        async def post_to_channel(self, *a, **k):
            raise RuntimeError(SECRET)

    monkeypatch.setattr(cs, "ChannelRepository", _Repo)
    svc = cs.CreationService.__new__(cs.CreationService)
    svc.repo = types.SimpleNamespace(get=lambda session, rec_id: types.SimpleNamespace(native_acceptance_revision=None))
    svc.notifier = _Notifier()
    svc.outbox_service = None
    import asyncio
    svc._publication_lock = asyncio.Lock()
    rec = types.SimpleNamespace(id=1)
    _, report = await svc._publish_recommendation(_Sess(), rec, 1, None)
    assert report["failed"] and report["failed"][0]["error"] == "RuntimeError"
    assert SECRET not in str(report)
