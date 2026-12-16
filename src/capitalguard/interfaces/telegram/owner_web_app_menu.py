"""Configure the existing Telegram Mini App entry for one private owner chat."""

import asyncio
import ipaddress
import logging
import re
from urllib.parse import urlsplit

from telegram import Bot, MenuButtonWebApp, WebAppInfo

_log = logging.getLogger(__name__)
_LABEL = "Open CapitalGuard Web"
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\Z", re.ASCII)


def _https_origin(value: str) -> str:
    """Accept only a bare HTTPS DNS origin, never a webhook or signed URL."""
    url = urlsplit(value)
    host = url.hostname or ""
    if (
        url.scheme != "https" or not _HOST.fullmatch(host)
        or url.netloc != host or url.path not in ("", "/")
        or any(c in value for c in ("?", "#", "\\"))
        or any(ord(c) <= 32 for c in value)
    ):
        raise ValueError("invalid Web application origin")
    if host.endswith((".local", ".internal", ".localhost")):
        raise ValueError("invalid Web application origin")
    # Restrict configuration to DNS names, not addresses.
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return f"https://{host}"
    raise ValueError("invalid Web application origin")


def _matches(entry: object, origin: str) -> bool:
    return (
        isinstance(entry, MenuButtonWebApp)
        and entry.text == _LABEL
        and entry.web_app.url in (origin, origin + "/")
    )


async def _set_private_menu(bot: Bot, chat_id: int, origin: str) -> None:
    chat = await bot.get_chat(chat_id)
    if chat.type != "private" or chat.id != chat_id:
        raise ValueError("owner chat could not be verified")
    current = await bot.get_chat_menu_button(chat_id=chat_id)
    if _matches(current, origin):
        return
    if not await bot.set_chat_menu_button(
        chat_id=chat_id,
        menu_button=MenuButtonWebApp(text=_LABEL, web_app=WebAppInfo(url=origin)),
    ):
        raise RuntimeError("Telegram rejected the owner menu update")
    if not _matches(await bot.get_chat_menu_button(chat_id=chat_id), origin):
        raise RuntimeError("Telegram owner menu did not match readback")


async def configure_owner_web_app_menu(bot: Bot, web_url: str | None, chat_id: int | None) -> bool:
    if not web_url and chat_id is None:
        return False
    try:
        if not web_url or chat_id is None or chat_id <= 0:
            raise ValueError("owner Web menu needs two settings")
        await asyncio.wait_for(_set_private_menu(bot, chat_id, _https_origin(web_url)), timeout=6)
    except Exception:
        # Bot API exceptions can contain request metadata. Log no values or exception text.
        _log.warning("telegram_owner_web_app_menu verification_failed")
        return False
    _log.info("telegram_owner_web_app_menu verified")
    return True
