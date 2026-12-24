from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.infrastructure.db import uow
from capitalguard.infrastructure.db.models import RoleMenuScope
from pydantic import ValidationError

from capitalguard.config import Settings, settings
from capitalguard.interfaces.telegram import role_menu as role


@pytest.mark.parametrize('bad', ['[0]', '[-1]', '[true]', '["777"]', '{"777": true}'])
def test_allowlist_rejects_non_positive_or_non_integer_chat_ids(monkeypatch, bad):
    monkeypatch.setenv('TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS', bad)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_allowlist_defaults_empty_and_adds_only_explicit_positive_ids(monkeypatch):
    monkeypatch.delenv('TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS', raising=False)
    assert Settings(_env_file=None).TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS == frozenset()
    monkeypatch.setenv('TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS', '[777,888,777]')
    parsed = Settings(_env_file=None)
    assert parsed.TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS == {777, 888}
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', 666)
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS', parsed.TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS)
    assert [uid for uid in (666, 777, 888, 999, -777, '777', True) if role.is_test_menu_actor(uid)] == [666, 777, 888]
    assert not role.is_test_menu_update(NS(effective_user=NS(id=777), effective_chat=NS(type='group', id=777)))
    assert not role.is_test_menu_update(NS(effective_user=NS(id=777), effective_chat=NS(type='private', id=888)))


@pytest.fixture
def journal(monkeypatch, tmp_path):
    # File-backed SQLite models a new session after restart without a network/account.
    engine = create_engine(f'sqlite:///{tmp_path / "scope-journal.db"}')
    RoleMenuScope.__table__.create(engine)
    monkeypatch.setattr(uow, '_session_factory', sessionmaker(engine))
    yield engine
    engine.dispose()


@pytest.mark.asyncio
async def test_provider_commands_target_every_private_user_by_role(monkeypatch, journal):  # D generalized
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', 666)
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS', frozenset({777, 888}))
    monkeypatch.setattr(role, 'read_committed_account', lambda uid: NS(is_active=True, user_type='ANALYST'))
    bot = NS(id=101, set_my_commands=AsyncMock(return_value=True),
             get_my_commands=AsyncMock(return_value=[]), send_message=AsyncMock())
    for uid in (666, 777, 888, 999, -777):
        await role.refresh_display(bot, uid, notify=True)
    assert [call.kwargs['scope'].chat_id for call in bot.set_my_commands.await_args_list] == [666, 777, 888, 999]
    assert [call.kwargs['chat_id'] for call in bot.send_message.await_args_list] == [666, 777, 888, 999]


def _provider(bot_id=101, overrides=None):
    remote = {} if overrides is None else overrides
    defaults = ('ordinary-default',)

    def key(scope, language_code=None):
        return scope.chat_id, language_code or ''

    async def set_menu(commands, *, scope, language_code=None):
        remote[key(scope, language_code)] = tuple(cmd.command for cmd in commands)
        return True

    async def get_menu(*, scope, language_code=None):
        return remote.get(key(scope, language_code), ())

    async def delete_menu(*, scope, language_code=None):
        remote.pop(key(scope, language_code), None)
        return True

    return NS(id=bot_id, set_my_commands=AsyncMock(side_effect=set_menu),
              get_my_commands=AsyncMock(side_effect=get_menu),
              delete_my_commands=AsyncMock(side_effect=delete_menu), send_message=AsyncMock(),
              effective=lambda uid, lang='': remote.get((uid, lang), remote.get((uid, ''), defaults)))


@pytest.mark.asyncio
async def test_leaving_test_list_keeps_generalized_role_menu(monkeypatch, journal):
    # D: menus are generalized to every private user; leaving the legacy
    # test list must not delete a live role menu or its journal record.
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', 666)
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS', frozenset({777, 888}))
    bot = _provider()
    analyst = role.Menu(private=True, active=True, analyst=True)
    assert await role._set_native(bot, 777, analyst, 'fr')
    assert await role._set_native(bot, 888, analyst, 'en')
    assert set(role._stored_scopes(101)) == {(777, ''), (888, '')}
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS', frozenset())
    await role._reconcile_test_menu_job(NS(bot=bot))
    assert 'newrec' in bot.effective(777) and 'newrec' in bot.effective(888)
    assert set(role._stored_scopes(101)) == {(777, ''), (888, '')}
    bot.delete_my_commands.assert_not_awaited()


@pytest.mark.asyncio
async def test_ambiguous_provider_ack_keeps_journal_record(monkeypatch, journal):
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', None)
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS', frozenset({777}))
    bot = _provider()
    bot.set_my_commands.side_effect = TimeoutError
    assert not await role._set_native(bot, 777, role.Menu(), None)
    assert role._stored_scopes(101) == [(777, '')]
    await role.reconcile_removed_test_scopes(bot)
    assert role._stored_scopes(101) == [(777, '')]
    bot.delete_my_commands.assert_not_awaited()


@pytest.mark.asyncio
async def test_journal_failure_prevents_additional_write_but_keeps_legacy(monkeypatch, journal):
    def unavailable(*_):
        raise RuntimeError('journal not writable')

    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', 666)
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS', frozenset({777}))
    monkeypatch.setattr(role, '_record_scope', unavailable)
    bot = _provider()
    assert not await role._set_native(bot, 777, role.Menu(), None)
    bot.set_my_commands.assert_not_awaited()
    assert await role._set_native(bot, 666, role.Menu(), None)
    assert bot.set_my_commands.await_args.kwargs['scope'].chat_id == 666


def test_job_is_registered_with_empty_allowlist(monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS', frozenset())
    app = NS(job_queue=NS(run_repeating=Mock()))
    role.register_test_menu_cleanup(app)
    (callback,), options = app.job_queue.run_repeating.call_args
    assert callback is role._reconcile_test_menu_job
    assert options['first'] > 0 and options['interval'] > options['first']
    assert options['job_kwargs']['max_instances'] == 1


def test_migration_refuses_downgrade_until_journal_empty(tmp_path):
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect, text

    path = Path(__file__).resolve().parents[1] / 'alembic/versions/20261221_role_menu_test_scopes.py'
    spec = importlib.util.spec_from_file_location('scopes_migration', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine(f'sqlite:///{tmp_path / "migration.db"}')
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        migration.upgrade()
        conn.execute(text("INSERT INTO role_menu_test_scopes VALUES (101, 777, '')"))
        with pytest.raises(RuntimeError, match='verify Telegram scope cleanup'):
            migration.downgrade()
        assert conn.scalar(text('SELECT count(*) FROM role_menu_test_scopes')) == 1
        conn.execute(text('DELETE FROM role_menu_test_scopes'))
        migration.downgrade()
        assert not inspect(conn).has_table('role_menu_test_scopes')
    engine.dispose()
