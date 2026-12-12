"""Real handlers and independent processes; PostgreSQL order is injected by the fixture only."""
import asyncio
from contextlib import asynccontextmanager
import multiprocessing as mp
import os
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from telegram import ReplyKeyboardRemove
from telegram.ext import ConversationHandler

from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401


@pytest.fixture
def sink(factory):
    with factory.begin() as db:
        assert db.scalar(text("select inet_server_addr() is null and current_setting('listen_addresses')=''"))
        db.execute(text('create table if not exists fixture_menu_sink '
                        '(seq bigint generated always as identity,label text,pid int)'))
        db.execute(text('truncate fixture_menu_sink'))
    return factory.kw['bind']


def _run(url, operation, style, pipe):
    from capitalguard.boot import build_services  # noqa: F401
    from capitalguard.interfaces.telegram import conversation_handlers as conv, role_menu

    pg = create_engine(url)

    @asynccontextmanager
    async def shared_order(uid):
        with pg.begin() as db:
            backend = db.scalar(text('select pg_backend_pid()'))
            first = True
            while True:
                acquired = db.scalar(text('select pg_try_advisory_xact_lock(551902,:uid)'), {'uid':uid})
                if first:
                    pipe.send(('attempt', os.getpid(),backend,acquired))
                    first = False
                if acquired:
                    break
                await asyncio.sleep(.01)
            yield

    def log(label):
        with pg.begin() as db:
            db.execute(text('insert into fixture_menu_sink(label,pid) values (:label,:pid)'),
                       {'label':label, 'pid':os.getpid()})

    async def refresh(menu, markup):
        if style == 'hold':
            pipe.send('refresh-entered')
            assert pipe.poll(10) and pipe.recv() == 'release'
        log('refresh')

    async def send(message, *, reply_markup):
        assert isinstance(reply_markup, ReplyKeyboardRemove)
        log(operation)
        if style == 'uncertain':
            await asyncio.Event().wait()

    async def fake_slash(*args):
        return True

    async def execute():
        cap = .4 if style in ('uncertain','wait-timeout') else 6
        with (patch.object(role_menu, '_display_order', shared_order),
              patch.object(role_menu, '_set_native', fake_slash),
              patch.object(role_menu, 'persisted_menu', lambda uid: (role_menu.Menu(), True)),
              patch.object(role_menu, '_CANCEL_DISPLAY_TIMEOUT_SECONDS', cap)):
            if operation == 'refresh':
                await role_menu.refresh_display(None,777,dispatch=refresh)
                pipe.send('done')
                return
            update = NS(message=NS(reply_text=send),effective_chat=NS(type='private',id=777),
                        effective_user=NS(id=777),callback_query=None)
            ctx = NS(user_data={conv.LAST_INPUT_STATE_KEY:'stale','unrelated':'keep'})
            func = conv.cancel_creation_handler if operation == 'creation' else conv.cancel_management_conversation
            ended = await func(update,ctx)
            pipe.send((ended == ConversationHandler.END, ctx.user_data))

    try:
        asyncio.run(execute())
    finally:
        pg.dispose(); pipe.close()


@pytest.fixture
def launch(sink):
    ctx = mp.get_context('spawn')
    children = []

    def begin(operation, style='normal'):
        parent, child = ctx.Pipe()
        proc = ctx.Process(target=_run,args=(sink.url,operation,style,child))
        proc.start(); child.close()
        children.append((proc,parent))
        return parent

    yield begin
    for proc, conn in children:
        proc.join(1)
        if proc.is_alive():
            proc.kill(); proc.join(3)
        conn.close()


def _next(pipe):
    assert pipe.poll(12)
    return pipe.recv()


def _logs(sink):
    with sink.connect() as db:
        return db.execute(text('select label from fixture_menu_sink order by seq')).scalars().all()


@pytest.mark.parametrize('operation', ['creation','management'])
def test_text_cancel_and_refresh_follow_shared_order_in_different_processes(sink,launch,operation):
    earlier = launch('refresh','hold')
    tag, p1, b1, got = _next(earlier)
    assert tag == 'attempt' and got is True and _next(earlier) == 'refresh-entered'
    wait = launch(operation)
    tag, p2, b2, got = _next(wait)
    assert tag == 'attempt' and p1 != p2 and b1 != b2 and got is False
    assert _logs(sink) == []
    earlier.send('release')
    assert _next(earlier) == 'done' and _next(wait) == (True,{'unrelated':'keep'})
    later = launch('refresh')
    assert _next(later)[3] is True and _next(later) == 'done'
    assert _logs(sink) == ['refresh',operation,'refresh']


@pytest.mark.parametrize('operation', ['creation','management'])
@pytest.mark.parametrize('style', ['wait-timeout','uncertain'])
def test_bounded_cancel_leaves_clean_state_and_never_retries(sink,launch,operation,style):
    if style == 'wait-timeout':
        earlier = launch('refresh','hold')
        assert _next(earlier)[3] is True and _next(earlier) == 'refresh-entered'
    cancel = launch(operation,style)
    assert _next(cancel)[3] is (style == 'uncertain')
    assert _next(cancel) == (True,{'unrelated':'keep'})
    if style == 'wait-timeout':
        assert _logs(sink) == []
        earlier.send('release')
        assert _next(earlier) == 'done'
        assert _logs(sink) == ['refresh']
    else:
        assert _logs(sink) == [operation]
    later = launch('refresh')
    assert _next(later)[3] is True and _next(later) == 'done'
    assert _logs(sink)[-1] == 'refresh'
    assert _logs(sink).count(operation) == int(style == 'uncertain')
