"""B14 (F-74/F-43): admin commands gated by numeric user id in a private chat."""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import capitalguard.interfaces.telegram.admin_commands as ac
import capitalguard.interfaces.telegram.historical_forwarding_handler as hfh
from capitalguard.config import settings


def _update(chat_id, user_id, chat_type="private", text_args=None):
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        effective_user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )


@pytest.fixture
def admin_id(monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "555000", raising=False)
    return 555000


def test_grant_access_rejects_non_admin_chat(admin_id):
    update = _update(chat_id=999, user_id=999)
    context = SimpleNamespace(args=["12345"])
    asyncio.run(ac.grant_access_cmd.__wrapped__(update, context, MagicMock()))
    update.message.reply_text.assert_not_called()


def test_grant_access_admin_proceeds(admin_id):
    update = _update(chat_id=555000, user_id=555000)
    context = SimpleNamespace(args=["12345"])
    session = MagicMock()
    asyncio.run(ac.grant_access_cmd.__wrapped__(update, context, session))
    # Reached the handler body: looked up the target user and reported not found.
    update.message.reply_text.assert_awaited_once()
    assert any(w in update.message.reply_text.await_args.args[0] for w in ("غير موجود", "مفعّل أصلاً", "مُنح الوصول"))


def test_make_analyst_and_revoke_reject_non_admin(admin_id):
    for cmd in (ac.make_analyst_cmd, ac.revoke_access_cmd):
        update = _update(chat_id=999, user_id=999)
        asyncio.run(cmd.__wrapped__(update, SimpleNamespace(args=["12345"]), MagicMock()))
        update.message.reply_text.assert_not_called()


def test_admin_private_user_group_chat_never_admin(admin_id):
    # F-43: even if the admin chat id were a group, issuing from inside it grants nothing.
    update = _update(chat_id=555000, user_id=555000, chat_type="group")
    assert ac._is_admin_private_user(update) is False


def test_admin_private_user_numeric_id_in_private(admin_id):
    assert ac._is_admin_private_user(_update(chat_id=555000, user_id=555000)) is True
    assert ac._is_admin_private_user(_update(chat_id=555000, user_id=999)) is False


def test_historical_review_rejects_group_admin_chat(admin_id):
    update = _update(chat_id=555000, user_id=555000, chat_type="group")
    update.message = SimpleNamespace(reply_text=AsyncMock())
    context = SimpleNamespace(args=["1", "approve"])
    raw = hfh.historical_forward_review_cmd.__wrapped__.__wrapped__
    asyncio.run(raw(update, context, MagicMock(), SimpleNamespace(id=1)))
    assert update.message.reply_text.await_args.args[0] == "🚫 مراجعة الدفعة التاريخية مقصورة على الإدارة."


def test_historical_ingest_rejects_group_admin_chat(admin_id):
    update = _update(chat_id=555000, user_id=555000, chat_type="group")
    raw = hfh.historical_forward_ingest_cmd.__wrapped__.__wrapped__
    asyncio.run(raw(update, SimpleNamespace(args=["1"]), MagicMock(), SimpleNamespace(id=1)))
    assert update.message.reply_text.await_args.args[0] == "🚫 إدخال الأدلة مقصور على الإدارة."


def test_allowed_admin_only_in_private_chat(admin_id):
    analyst = SimpleNamespace(user_type=hfh.UserType.ANALYST)
    plain = SimpleNamespace(user_type=hfh.UserType.TRADER)
    assert hfh._allowed(None, _update(555000, 555000)) is True
    assert hfh._allowed(None, _update(555000, 555000, chat_type="group")) is False
    assert hfh._allowed(None, _update(555000, 999)) is False
    assert hfh._allowed(analyst, _update(1, 1, chat_type="group")) is True
    assert hfh._allowed(plain, _update(1, 1)) is False


def test_admin_filter_is_private_only():
    """The admin handler filter must include ChatType.PRIVATE and it must reject a group message."""
    import datetime
    from telegram import Chat, Message, Update, User
    from telegram.ext import filters

    parts = []
    stack = [ac.admin_filter]
    while stack:
        f = stack.pop()
        sub = [getattr(f, a, None) for a in ("base_filter", "and_filter")]
        sub = [x for x in sub if x is not None]
        if sub:
            stack.extend(sub)
        else:
            parts.append(f)
    assert any(p is filters.ChatType.PRIVATE for p in parts)

    def upd(chat_type):
        chat = Chat(id=1, type=chat_type)
        msg = Message(1, datetime.datetime.now(datetime.timezone.utc), chat, from_user=User(1, "a", False))
        return Update(1, message=msg)

    assert filters.ChatType.PRIVATE.check_update(upd("private"))
    assert not filters.ChatType.PRIVATE.check_update(upd("group"))


def test_three_commands_use_private_user_helper_not_chat_id(admin_id):
    """Waffar #502 note: pin the wiring. Admin numeric id inside a GROUP chat whose chat id is the
    admin id must be rejected by grant/make_analyst/revoke (a chat-id check would let it through)."""
    for cmd in (ac.grant_access_cmd, ac.make_analyst_cmd, ac.revoke_access_cmd):
        update = _update(chat_id=555000, user_id=555000, chat_type="group")
        asyncio.run(cmd.__wrapped__(update, SimpleNamespace(args=["12345"]), MagicMock()))
        update.message.reply_text.assert_not_called()


# ---- F-47: restore upload name and escaping
def _doc_update(chat_id, user_id, name, chat_type="private"):
    u = _update(chat_id, user_id, chat_type)
    u.message.document = SimpleNamespace(file_name=name, file_id="f1")
    return u


def _ctx(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    saved = {}
    async def dl(path):
        saved["path"] = path
        open(path, "wb").write(b"--\n-- PostgreSQL database dump\n--\n")
    tg_file = SimpleNamespace(download_to_drive=dl)
    bot = SimpleNamespace(get_file=AsyncMock(return_value=tg_file))
    return SimpleNamespace(bot=bot, user_data={}), saved


def test_restore_upload_name_is_server_generated_and_display_name_escaped(admin_id, tmp_path, monkeypatch):
    ctx, saved = _ctx(tmp_path, monkeypatch)
    evil = "../../x<b>y</b>.sql"
    update = _doc_update(555000, 555000, evil)
    asyncio.run(ac.handle_restore_document(update, ctx))
    p = saved["path"]
    assert p.startswith("backups/restore_") and p.endswith(".sql") and ".." not in p and "x<b>" not in p and p.count("/") == 1
    assert ctx.user_data["pending_restore_path"] == p
    shown = update.message.reply_text.await_args_list[-1].args[0]
    assert "<b>y</b>" not in shown.split("<code>")[1] and "&lt;b&gt;y&lt;/b&gt;" in shown


def test_restore_upload_names_do_not_collide(admin_id, tmp_path, monkeypatch):
    paths = []
    for _ in range(2):
        ctx, saved = _ctx(tmp_path, monkeypatch)
        asyncio.run(ac.handle_restore_document(_doc_update(555000, 555000, "same.sql"), ctx))
        paths.append(saved["path"])
    assert paths[0] != paths[1]


def test_restore_confirmation_escapes_the_shown_file_name(admin_id, monkeypatch):
    monkeypatch.setattr(ac.BackupService, "restore_backup", AsyncMock(return_value=None))
    query = SimpleNamespace(
        data=ac._CB_CONFIRM_RESTORE, from_user=SimpleNamespace(id=555000), answer=AsyncMock(),
        edit_message_text=AsyncMock(), message=SimpleNamespace(reply_text=AsyncMock()),
    )
    ctx = SimpleNamespace(user_data={"pending_restore_path": "backups/restore_ab.sql", "pending_restore_file": "<i>n</i>.sql"})
    asyncio.run(ac.handle_restore_confirmation(SimpleNamespace(callback_query=query), ctx))
    shown = query.message.reply_text.await_args.args[0]
    assert "&lt;i&gt;n&lt;/i&gt;.sql" in shown and "<i>n</i>" not in shown


# ---- F-47 review notes: refusals leave no trace
def test_restore_upload_from_non_admin_is_refused_before_any_download(admin_id, tmp_path, monkeypatch):
    ctx, saved = _ctx(tmp_path, monkeypatch)
    update = _doc_update(chat_id=777000, user_id=777000, name="x.sql")  # not the admin id
    asyncio.run(ac.handle_restore_document(update, ctx))
    ctx.bot.get_file.assert_not_called()
    assert "path" not in saved and ctx.user_data == {}
    update.message.reply_text.assert_not_called()
    assert not (tmp_path / "backups").exists()


@pytest.mark.parametrize("name", ["backup.txt", "backup.sql.exe", "backup", "backup.SQL", None])
def test_restore_upload_that_is_not_a_dot_sql_file_is_ignored(admin_id, tmp_path, monkeypatch, name):
    ctx, saved = _ctx(tmp_path, monkeypatch)
    update = _doc_update(555000, 555000, name)
    asyncio.run(ac.handle_restore_document(update, ctx))
    ctx.bot.get_file.assert_not_called()
    assert "path" not in saved and ctx.user_data == {}
    assert not (tmp_path / "backups").exists()


def test_restore_upload_from_group_chat_with_admin_id_is_refused(admin_id, tmp_path, monkeypatch):
    # F-47 follow-up: admin by user id in a private chat only (as #502 did for the other admin commands).
    ctx, saved = _ctx(tmp_path, monkeypatch)
    update = _doc_update(chat_id=555000, user_id=999, name="x.sql", chat_type="group")  # chat id == admin id, group
    asyncio.run(ac.handle_restore_document(update, ctx))
    ctx.bot.get_file.assert_not_called()
    assert "path" not in saved and ctx.user_data == {}


def test_restore_upload_from_other_user_in_private_chat_is_refused(admin_id, tmp_path, monkeypatch):
    ctx, saved = _ctx(tmp_path, monkeypatch)
    update = _doc_update(chat_id=555000, user_id=999, name="x.sql")  # chat id matches, user does not
    asyncio.run(ac.handle_restore_document(update, ctx))
    ctx.bot.get_file.assert_not_called()
    assert "path" not in saved


def test_restore_upload_group_chat_with_admin_user_id_is_refused(admin_id, tmp_path, monkeypatch):
    # Waffar #533 note 1: a user-id-only guard would let this through (user is the admin, chat is a group).
    ctx, saved = _ctx(tmp_path, monkeypatch)
    update = _doc_update(chat_id=-100123, user_id=555000, name="x.sql", chat_type="group")
    asyncio.run(ac.handle_restore_document(update, ctx))
    ctx.bot.get_file.assert_not_called()
    assert "path" not in saved and ctx.user_data == {}


def test_every_admin_message_and_command_handler_is_registered_with_the_private_admin_filter(monkeypatch):
    # Waffar #533 note 2: handlers that still compare chat id are reachable only through admin_filter
    # (numeric admin id AND private chat). Pin that wiring so a new registration cannot skip it.
    from telegram.ext import CallbackQueryHandler
    monkeypatch.setattr(ac.settings, "TELEGRAM_ADMIN_CHAT_ID", "555000", raising=False)
    handlers = []
    app = SimpleNamespace(add_handler=lambda h, *a, **k: handlers.append(h))
    ac.register_admin_commands(app)
    plain = [h for h in handlers if not isinstance(h, CallbackQueryHandler)]
    # the only handler without the admin filter is the refusal-only fallback for non-admins (registered after the admin one)
    fallbacks = [h for h in plain if h.callback is ac._admin_only_reply]
    assert len(fallbacks) == 1
    plain = [h for h in plain if h.callback is not ac._admin_only_reply]
    assert len(plain) >= 15
    for h in plain:
        assert ac.admin_filter is h.filters or _contains(h.filters, ac.admin_filter), h.callback.__name__
    assert [h for h in handlers if isinstance(h, CallbackQueryHandler)][0].callback is ac.handle_restore_confirmation


def _contains(f, target):
    if f is target:
        return True
    return any(_contains(x, target) for x in (getattr(f, a, None) for a in ("base_filter", "and_filter")) if x is not None)


# ---- admin filter by numeric user id (owner-approved; usernames can change hands)
def _real_update(user_id, username, chat_type="private"):
    import datetime
    from telegram import Chat, Message, Update, User
    chat = Chat(id=user_id if chat_type == "private" else -100, type=chat_type)
    msg = Message(1, datetime.datetime.now(datetime.timezone.utc), chat, from_user=User(user_id, "n", False, username=username), text="/admin")
    return Update(1, message=msg)


def test_admin_filter_matches_numeric_id_in_private_chat_whatever_the_username(admin_id):
    assert ac.admin_filter.check_update(_real_update(555000, "renamed_admin"))
    assert ac.admin_filter.check_update(_real_update(555000, None))  # no username at all


def test_admin_filter_rejects_a_user_who_took_the_admins_old_username(admin_id, monkeypatch):
    monkeypatch.setattr(ac, "ADMIN_USERNAMES", ["old_admin_name"])
    assert not ac.admin_filter.check_update(_real_update(999, "old_admin_name"))


def test_admin_filter_rejects_admin_id_in_a_group(admin_id):
    assert not ac.admin_filter.check_update(_real_update(555000, "x", chat_type="group"))


def test_admin_filter_fails_closed_when_admin_id_is_unset(monkeypatch):
    monkeypatch.setattr(ac.settings, "TELEGRAM_ADMIN_CHAT_ID", None, raising=False)
    assert not ac.admin_filter.check_update(_real_update(555000, "x"))
    assert not ac.admin_filter.check_update(_real_update(0, "x"))


def test_nothing_is_registered_without_an_admin_id(monkeypatch):
    monkeypatch.setattr(ac.settings, "TELEGRAM_ADMIN_CHAT_ID", None, raising=False)
    handlers = []
    ac.register_admin_commands(SimpleNamespace(add_handler=lambda h, *a, **k: handlers.append(h)))
    # no admin command is registered; only the refusal-only fallback exists
    assert [h.callback for h in handlers] == [ac._admin_only_reply]


# ---- F-47 note 3: the uploaded restore file is deleted once used, failed, cancelled or replaced
_GOOD = "backups/restore_" + "a" * 32 + ".sql"


def _pending_file(tmp_path, monkeypatch, name=_GOOD):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "backups").mkdir(exist_ok=True)
    (tmp_path / name).write_bytes(b"-- sql")
    return name


def _query(data):
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=555000), answer=AsyncMock(),
                           edit_message_text=AsyncMock(), message=SimpleNamespace(reply_text=AsyncMock()))


@pytest.mark.parametrize("outcome", ["ok", "fail"])
def test_confirm_restore_deletes_the_temp_file_whether_restore_succeeds_or_fails(admin_id, tmp_path, monkeypatch, outcome):
    p = _pending_file(tmp_path, monkeypatch)
    monkeypatch.setattr(ac.BackupService, "restore_backup",
                        AsyncMock(return_value=None) if outcome == "ok" else AsyncMock(side_effect=RuntimeError("x")))
    ctx = SimpleNamespace(user_data={"pending_restore_path": p, "pending_restore_file": "n.sql"})
    asyncio.run(ac.handle_restore_confirmation(SimpleNamespace(callback_query=_query(ac._CB_CONFIRM_RESTORE)), ctx))
    ac.BackupService.restore_backup.assert_awaited_once_with(p)  # the file existed when the restore ran
    assert not (tmp_path / p).exists()


def test_cancel_restore_deletes_the_temp_file(admin_id, tmp_path, monkeypatch):
    p = _pending_file(tmp_path, monkeypatch)
    ctx = SimpleNamespace(user_data={"pending_restore_path": p, "pending_restore_file": "n.sql"})
    asyncio.run(ac.handle_restore_confirmation(SimpleNamespace(callback_query=_query(ac._CB_CANCEL_RESTORE)), ctx))
    assert not (tmp_path / p).exists() and ctx.user_data == {}


def test_a_newer_upload_deletes_the_older_pending_file(admin_id, tmp_path, monkeypatch):
    ctx, saved = _ctx(tmp_path, monkeypatch)
    asyncio.run(ac.handle_restore_document(_doc_update(555000, 555000, "one.sql"), ctx))
    first = saved["path"]
    asyncio.run(ac.handle_restore_document(_doc_update(555000, 555000, "two.sql"), ctx))
    assert saved["path"] != first and not (tmp_path / first).exists() and (tmp_path / saved["path"]).exists()


def test_failed_download_removes_the_partial_file(admin_id, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seen = {}
    async def dl(path):
        seen["path"] = path
        open(path, "wb").write(b"par")
        raise OSError("cut")
    ctx = SimpleNamespace(bot=SimpleNamespace(get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=dl))), user_data={})
    asyncio.run(ac.handle_restore_document(_doc_update(555000, 555000, "x.sql"), ctx))
    assert "path" in seen and not (tmp_path / seen["path"]).exists() and ctx.user_data == {}


@pytest.mark.parametrize("name", ["backups/keep.sql", "backups/restore_x.sql", "backups/../outside.sql", "other/restore_" + "b" * 32 + ".sql"])
def test_only_server_generated_restore_names_are_ever_deleted(tmp_path, monkeypatch, name):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "backups").mkdir()
    (tmp_path / "other").mkdir()
    (tmp_path / name).write_bytes(b"x")
    ac._remove_restore_temp(name)
    assert (tmp_path / name).exists()


@pytest.mark.parametrize("name", [
    "backups/restore_" + "a" * 32 + ".sql.bak",   # extra suffix: the $ anchor
    "backups/restore_" + "a" * 32 + ".sqlx",
    "xbackups/restore_" + "a" * 32 + ".sql",      # extra prefix: the ^ anchor
    "backups/restore_" + "g" * 32 + ".sql",       # non-hex letter: [0-9a-f], not [0-9a-z]
    "backups/restore_" + "A" * 32 + ".sql",       # upper-case hex is not what uuid4().hex produces
    "backups/restore_" + "a" * 31 + ".sql",       # too short
    "backups/restore_" + "a" * 33 + ".sql",       # too long
])
def test_restore_temp_pattern_rejects_near_misses(tmp_path, monkeypatch, name):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "backups").mkdir()
    (tmp_path / "xbackups").mkdir()
    (tmp_path / name).write_bytes(b"x")
    ac._remove_restore_temp(name)
    assert (tmp_path / name).exists(), name


def test_restore_temp_pattern_accepts_what_the_upload_handler_generates(admin_id, tmp_path, monkeypatch):
    ctx, saved = _ctx(tmp_path, monkeypatch)
    asyncio.run(ac.handle_restore_document(_doc_update(555000, 555000, "x.sql"), ctx))
    assert (tmp_path / saved["path"]).exists()
    ac._remove_restore_temp(saved["path"])
    assert not (tmp_path / saved["path"]).exists()


def test_the_temp_file_still_exists_while_the_restore_runs(admin_id, tmp_path, monkeypatch):
    # #539 follow-up: the file must be deleted AFTER restore_backup used it, not before.
    p = _pending_file(tmp_path, monkeypatch)
    seen = {}

    async def fake_restore(path):
        seen["existed"] = os.path.exists(path)

    monkeypatch.setattr(ac.BackupService, "restore_backup", fake_restore)
    ctx = SimpleNamespace(user_data={"pending_restore_path": p, "pending_restore_file": "n.sql"})
    asyncio.run(ac.handle_restore_confirmation(SimpleNamespace(callback_query=_query(ac._CB_CONFIRM_RESTORE)), ctx))
    assert seen == {"existed": True} and not (tmp_path / p).exists()
