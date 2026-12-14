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


@pytest.mark.asyncio
@pytest.mark.parametrize('entry', ['subscription-success','subscription-denied','post-commit-refresh'])
async def test_current_role_read_from_command_entry_with_injected_async_lease(factory, monkeypatch, entry):
    import asyncio
    from contextlib import asynccontextmanager
    import inspect
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock, Mock

    from capitalguard.interfaces.telegram import commands, role_menu
    from capitalguard.interfaces.telegram.shared_display_lease import display_lease

    with factory.begin() as s:
        UserRepository(s).find_or_create(telegram_id=777, first_name='Fixture', is_active=True, user_type='ANALYST')
    sync = factory.kw['bind']
    pg = create_async_engine(sync.url.set(drivername='postgresql+psycopg'),pool_size=1,max_overflow=0)
    order = []
    event_read = asyncio.Event()
    sent = []
    account = NS(is_active=False)

    @asynccontextmanager
    async def orderer(user):
        async with display_lease(pg,user,seconds=1.5) as c:
            order.append(user)
            yield c

    async def fake_send(*,chat_id,text,reply_markup,**kwargs):
        assert chat_id == 777 and pg.pool.checkedout() == 1
        sent.append(reply_markup)
        event_read.set()

    async def fake_native(*a):
        assert pg.pool.checkedout() == 1
        return True

    bot = NS(send_message=fake_send)
    monkeypatch.setattr(role_menu,'_display_order',orderer)
    monkeypatch.setattr(role_menu,'persisted_menu',lambda *a: pytest.fail('unexpected synchronous account read'))
    monkeypatch.setattr(role_menu,'_set_native',fake_native)
    try:
        if entry == 'post-commit-refresh':
            with factory.begin() as s:
                s.execute(text("update users set user_type='TRADER' where telegram_user_id=777"))
                role_menu.queue_after_commit(s,bot,777)
                assert not sent
            await asyncio.wait_for(event_read.wait(), timeout=2)
            await asyncio.gather(*list(role_menu._MENU_TASKS))
            labels = {b.text for line in sent[0].keyboard for b in line}
            assert '/mytrades' in labels and '/channels' not in labels
        else:
            monkeypatch.setattr(commands,'_check_channel_membership',AsyncMock(return_value=entry=='subscription-success'))
            monkeypatch.setattr(commands,'UserRepository',lambda s:NS(find_or_create=lambda **kw: account))
            u=NS(id=777,first_name='Fixture')
            q=NS(from_user=u,answer=AsyncMock(),delete_message=AsyncMock(), edit_message_text=AsyncMock(),
                 message=NS(reply_markup=None))
            update=NS(effective_user=u,effective_chat=NS(type='private',id=777),callback_query=q)
            session=Mock()
            await inspect.unwrap(commands.verify_subscription_callback)(update,NS(bot=bot),db_session=session)
            if entry == 'subscription-success':
                labels = {b.text for line in sent[0].keyboard for b in line}
                assert '/channels' in labels and '/mytrades' not in labels
                session.commit.assert_called_once()
            else:
                assert isinstance(sent[0],ReplyKeyboardRemove) and not session.commit.called
                q.edit_message_text.assert_awaited_once()
        assert len(sent)==1 and order==[777] and pg.pool.checkedout()==0
    finally:
        await pg.dispose()


@pytest.fixture(autouse=True)
def _explicit_test_actor(monkeypatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', 777)
