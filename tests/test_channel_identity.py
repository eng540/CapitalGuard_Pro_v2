from capitalguard.application.services.identity_service import IdentityService
from capitalguard.infrastructure.db.models import ChannelCatalog


def test_channel_catalog_is_canonical_and_stable(db_session):
    first = IdentityService.ensure_channel_catalog(db_session, -100123456789, "Primary")
    second = IdentityService.ensure_channel_catalog(db_session, -100123456789, "Renamed")
    other = IdentityService.ensure_channel_catalog(db_session, -100987654321, "Secondary")

    assert first.id == second.id
    assert first.channel_code == second.channel_code
    assert first.public_ref == second.public_ref
    assert first.title == "Primary"
    assert other.channel_code != first.channel_code
    # Contract: exactly one canonical row per telegram_channel_id. Scope the
    # count to this test's channels: the shared session-scoped test DB can
    # hold committed rows from other tests that use their own sessions, and
    # an absolute table count is not part of IdentityService's contract
    # (CI #8274 flaked on 3 == 2 under pytest-randomly ordering).
    for telegram_channel_id in (-100123456789, -100987654321):
        assert db_session.query(ChannelCatalog).filter(
            ChannelCatalog.telegram_channel_id == telegram_channel_id).count() == 1
    assert db_session.query(ChannelCatalog).filter(
        ChannelCatalog.telegram_channel_id.in_((-100123456789, -100987654321))).count() == 2
