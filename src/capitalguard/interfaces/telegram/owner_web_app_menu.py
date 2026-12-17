"""Configure the inherited and private-owner Telegram Mini App entries."""

import asyncio
import ipaddress
import logging
import re
from urllib.parse import urlsplit

from telegram import Bot, MenuButtonWebApp, WebAppInfo

_log = logging.getLogger("uvicorn.error.capitalguard.telegram_owner_web_app_menu")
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


def configured_web_app_origin(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return _https_origin(value)
    except ValueError:
        return None


def _mismatch(entry: object, origin: str) -> str | None:
    if not isinstance(entry, MenuButtonWebApp):
        return "type_mismatch"
    if entry.text != _LABEL:
        return "title_mismatch"
    if entry.web_app.url not in (origin, origin + "/"):
        return "origin_mismatch"
    return None


async def configure_owner_web_app_menu(bot: Bot, web_url: str | None, chat_id: int | None) -> bool:
    if not web_url and chat_id is None:
        return False
    step = "validate_config"

    def fail(reason: str) -> bool:
        # Only fixed vocabulary, never an exception, identity or request value.
        _log.warning("telegram_owner_web_app_menu verification_failed step=%s reason=%s", step, reason)
        return False

    try:
        if not web_url or chat_id is None or chat_id <= 0:
            return fail("missing_setting")
        origin = _https_origin(web_url)
        async with asyncio.timeout(6):
            step = "get_chat"
            chat = await bot.get_chat(chat_id)
            if chat.type != "private" or chat.id != chat_id:
                return fail("chat_mismatch")
            step = "get_existing_menu"
            current = await bot.get_chat_menu_button(chat_id=chat_id)
            if _mismatch(current, origin) is not None:
                step = "set_owner_menu"
                if not await bot.set_chat_menu_button(
                    chat_id=chat_id,
                    menu_button=MenuButtonWebApp(text=_LABEL, web_app=WebAppInfo(url=origin)),
                ):
                    return fail("rejected")
                step = "get_menu_readback"
                mismatch = _mismatch(await bot.get_chat_menu_button(chat_id=chat_id), origin)
                if mismatch is not None:
                    return fail(mismatch)
    except TimeoutError:
        return fail("timeout")
    except ValueError:
        return fail("invalid_origin" if step == "validate_config" else "invalid_response")
    except Exception:
        return fail("request_failed")
    _log.info("telegram_owner_web_app_menu verified")
    return True


async def configure_default_web_app_menu(bot: Bot, web_url: str | None) -> bool:
    """Set Telegram's inherited private-chat entry without editing any override."""
    if not web_url:
        return False
    step = "validate_config"

    def fail(reason: str) -> bool:
        _log.warning("telegram_default_web_app_menu verification_failed step=%s reason=%s", step, reason)
        return False

    try:
        origin = _https_origin(web_url)
        async with asyncio.timeout(6):
            step = "get_default_menu"
            # Omitting chat_id selects Telegram's default private-chat menu.
            if _mismatch(await bot.get_chat_menu_button(), origin) is not None:
                step = "set_default_menu"
                configured = await bot.set_chat_menu_button(
                    menu_button=MenuButtonWebApp(text=_LABEL, web_app=WebAppInfo(url=origin)),
                )
                if not configured:
                    return fail("rejected")
                step = "get_default_menu_readback"
                mismatch = _mismatch(await bot.get_chat_menu_button(), origin)
                if mismatch is not None:
                    return fail(mismatch)
    except TimeoutError:
        return fail("timeout")
    except ValueError:
        return fail("invalid_origin" if step == "validate_config" else "invalid_response")
    except Exception:
        return fail("request_failed")
    _log.info("telegram_default_web_app_menu verified")
    return True
