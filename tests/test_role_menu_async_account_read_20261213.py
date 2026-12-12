"""Actual ORM columns, pinned async lease and fake transport only."""

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import create_async_engine
from telegram import ReplyKeyboardRemove

from capitalguard.infrastructure.db.repository import UserRepository
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize('mutation', ['role-switch','revoke','absent'])
async def test_async_role_read_reuses_lease_and_uses_newly_committed_state(factory, monkeypatch, mutation):
    from capitalguard.interfaces.telegram import role_menu
    from capitalguard.interfaces.telegram.shared_display_lease import display_lease

    if mutation != 'absent':
        with factory.begin() as setup:
            UserRepository(setup).find_or_create(telegram_id=777, first_name='Fixture',
                                                 is_active=True, user_type='ANALYST')
    sync = factory.kw['bind']
    pg = create_async_engine(sync.url.set(drivername='postgresql+psycopg'), pool_size=1, max_overflow=0)
    reads, notices, natives = [], [], []
    monkeypatch.setattr(role_menu, 'persisted_menu', lambda *args: pytest.fail('sync read used'))

    async def native(bot, key, menu, language):
        natives.append(menu)
        if len(natives)==1 and mutation != 'absent':
            with sync.begin() as editing:
                arg = 'user_type=\'TRADER\'' if mutation == 'role-switch' else 'is_active=false'
                editing.execute(text(f'update users set {arg} where telegram_user_id=777'))
        return True

    async def fake_send(menu, markup):
        notices.append((menu,markup))
        assert pg.pool.checkedout()==1

    def observe(conn, cursor, sql, params, context, many):
        if 'FROM users' in sql and 'users.is_active' in sql:
            reads.append(id(conn.connection.driver_connection))

    monkeypatch.setattr(role_menu, '_set_native', native)
    event.listen(pg.sync_engine, 'before_cursor_execute', observe)
    try:
        async with display_lease(pg,777,seconds=2) as pinned:
            expected = id(pinned.sync_connection.connection.driver_connection)
            end, markup = await role_menu.refresh_display_on_connection(pinned,None,777,dispatch=fake_send)
        assert set(reads)=={expected} and pg.pool.checkedout()==0 and len(notices)==1
        if mutation=='role-switch':
            assert natives[0].analyst and end.trader and not end.analyst and not isinstance(markup,ReplyKeyboardRemove)
        elif mutation=='revoke':
            assert natives[0].analyst and not end.active and isinstance(markup,ReplyKeyboardRemove)
        else:
            assert len(natives)==1 and not end.active and isinstance(markup,ReplyKeyboardRemove)
    finally:
        await pg.dispose()
