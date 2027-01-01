# --- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/infrastructure/notify/telegram.py ---
# File: src/capitalguard/infrastructure/notify/telegram.py
# Version: v11.1.0-HOTFIX (Async Text Build)
# ✅ THE FIX: Added 'await' before build_trade_card_text calls to support Live Price fetching.

import logging
import asyncio
from typing import Optional, Union, Tuple, Dict, Any
from telegram import Bot, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut, NetworkError
from telegram.request import HTTPXRequest

from capitalguard.application.services.channel_post_edit_audit import capture_message
from capitalguard.config import settings
from capitalguard.domain.entities import Recommendation, RecommendationStatus
from capitalguard.domain.ports import (
    TelegramReplyOriginalNotFound, TelegramRetryAfter, TelegramSendRejected,
    TelegramSendUnconfirmed)
from capitalguard.interfaces.telegram.ui_texts import build_trade_card_text
from capitalguard.application.services.plan_source_access import carries_plan
from capitalguard.interfaces.telegram.keyboards import has_channel_analysis, public_channel_keyboard
from capitalguard.infrastructure.market.market_venue import SPOT, canonical_market

log = logging.getLogger(__name__)

class TelegramNotifier:
    def __init__(self, bot_token: str = None):
        self.bot_token = bot_token or settings.TELEGRAM_BOT_TOKEN
        if not self.bot_token:
            raise ValueError("Telegram bot token is required")

        # Robust connection pool
        request = HTTPXRequest(
            connection_pool_size=20,
            read_timeout=10.0,
            write_timeout=10.0,
            connect_timeout=5.0
        )
        self.bot = Bot(token=self.bot_token, request=request)
        self._bot_username: Optional[str] = None
        self.ptb_app = None
        self.card_quote_reader = None
        self.native_spot_card_quote_reader = None

        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                loop.create_task(self._init_bot_info())
            else:
                loop.run_until_complete(self._init_bot_info())
        except Exception as e:
            log.warning("Async init deferred (%s)", type(e).__name__)

    async def _init_bot_info(self):
        try:
            me = await self.bot.get_me()
            self._bot_username = me.username
            log.info(f"TelegramNotifier ready: @{self._bot_username}")
        except Exception as e:
            log.error("Failed to get bot info (%s)", type(e).__name__)

    def set_ptb_app(self, ptb_app: Any):
        self.ptb_app = ptb_app
        if hasattr(ptb_app, 'bot') and ptb_app.bot:
             self._bot_username = ptb_app.bot.username

    @property
    def bot_username(self) -> str:
        if self._bot_username: return self._bot_username
        if self.ptb_app and hasattr(self.ptb_app, 'bot'): return self.ptb_app.bot.username
        return "CapitalGuardBot"

    async def _send_text(self, chat_id: Union[int, str], text: str,
                        keyboard: Optional[InlineKeyboardMarkup] = None,
                        retries: int = 3, *, strict: bool = False) -> Optional[Tuple[int, int]]:
        # strict (durable-outbox sends): no in-process sleep/retry and no
        # swallowed outcome — Retry-After is raised literally for the
        # outbox schedule, an explicit rejection is confirmed-not-sent,
        # and a transport failure is unconfirmed (may have landed).
        try:
            msg = await self.bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=keyboard,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True
            )
            capture_message(msg)
            return (msg.chat.id, msg.message_id)
        except RetryAfter as e:
            if strict:
                raise TelegramRetryAfter(e.retry_after) from None
            retry_delay = e.retry_after
            log.warning(f"Flood limit. Sleeping {retry_delay}s")
            await asyncio.sleep(e.retry_after)
            return await self._send_text(chat_id, text, keyboard, retries)
        except (TimedOut, NetworkError) as e:
            if strict:
                raise TelegramSendUnconfirmed(type(e).__name__) from None
            if retries > 0:
                await asyncio.sleep(1)
                return await self._send_text(chat_id, text, keyboard, retries - 1)
            log.error("Network failed for %s (%s)", chat_id, type(e).__name__)
            return None
        except (BadRequest, Forbidden) as e:
            if strict:
                raise TelegramSendRejected(type(e).__name__) from None
            if isinstance(e, BadRequest):
                log.error("Send rejected for %s (%s)", chat_id, type(e).__name__)
                return None
            # The analyst blocked the bot. Info, not error: there is nothing to fix and the
            # hourly sweep must not log an error per sweep forever.
            log.info("Send skipped for %s: bot blocked (Forbidden)", chat_id)
            return None
        except Exception as e:
            log.error("Send failed for %s (%s)", chat_id, type(e).__name__)
            return None

    async def _edit_text(self, chat_id: Union[int, str], message_id: int,
                        text: str, keyboard: Optional[InlineKeyboardMarkup] = None,
                        *, strict: bool = False) -> bool:
        try:
            edited = await self.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=keyboard,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True
            )
            capture_message(edited)
            return True
        except RetryAfter as e:
            if strict:
                raise TelegramRetryAfter(e.retry_after) from None
            log.warning("Edit flood-limited %s/%s", chat_id, message_id)
            return False
        except (TimedOut, NetworkError) as e:
            if strict:
                raise TelegramSendUnconfirmed(type(e).__name__) from None
            log.warning("Edit failed %s/%s (%s)", chat_id, message_id, type(e).__name__)
            return False
        except Exception as e:
            if "message is not modified" in str(e).lower(): return True
            if strict and isinstance(e, (BadRequest, Forbidden)):
                raise TelegramSendRejected(type(e).__name__) from None
            log.warning("Edit failed %s/%s (%s)", chat_id, message_id, type(e).__name__)
            return False

    # --- Public API ---

    async def send_admin_alert(self, text: str):
        if settings.TELEGRAM_ADMIN_CHAT_ID:
            # G: Arabic operational alarm only — no SYSTEM ALERT, no raw
            # English fields or internal identifiers in the owner chat.
            asyncio.create_task(self._send_text(settings.TELEGRAM_ADMIN_CHAT_ID,
                                                f"🚨 <b>إنذار تشغيلي</b>\n{text}"))

    async def send_private_text(self, chat_id: int, text: str,
                                keyboard: Optional[InlineKeyboardMarkup] = None,
                                *, strict: bool = False):
        return await self._send_text(chat_id, text, keyboard, strict=strict)

    async def delete_channel_message(self, chat_id: int, message_id: int) -> bool:
        """Delete one channel message. True only on Telegram confirmation
        (already-gone counts as success); False on any refusal/failure —
        the caller keeps the message naturally, with no alarm."""
        try:
            await self.bot.delete_message(chat_id=chat_id, message_id=message_id)
            return True
        except BadRequest as e:
            if "message to delete not found" in str(e).lower():
                return True
            log.warning("Delete refused %s/%s (%s)", chat_id, message_id, type(e).__name__)
            return False
        except Exception as e:
            log.warning("Delete failed %s/%s (%s)", chat_id, message_id, type(e).__name__)
            return False

    async def send_private_edit_alert_once(self, chat_id: int, text: str):
        # Ambiguous transport results are terminal for this alert, not a reason to post it again.
        if type(chat_id) is not int or chat_id <= 0:
            return None
        try:
            msg = await self.bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML,
                                              disable_web_page_preview=True)
        except RetryAfter as e:
            raise TelegramRetryAfter(e.retry_after) from None
        except (BadRequest, Forbidden) as e:
            raise TelegramSendRejected(type(e).__name__) from None
        except (TimedOut, NetworkError) as e:
            raise TelegramSendUnconfirmed(type(e).__name__) from None
        return (msg.chat.id, msg.message_id) if msg.chat.id == chat_id else None

    def observed_trade_card_quote(self, rec, *, channel_refresh=False):
        quote = None
        status = getattr(rec, "status", None)
        if status != RecommendationStatus.CLOSED:
            asset = getattr(rec, "asset", None)
            symbol = getattr(asset, "value", asset)
            market = getattr(rec, "market", None)
            if isinstance(symbol, str):
                read = getattr(self, "card_quote_reader", None)
                if read is not None:
                    quote = read(symbol, market)
                if (quote is None and channel_refresh and getattr(status, "value", status) == "ACTIVE"
                        and canonical_market(market) == SPOT):
                    native_read = getattr(self, "native_spot_card_quote_reader", None)
                    if native_read is not None:
                        quote = native_read(symbol)
        return quote

    def _channel_face_identity(self, channel_id, rec, message_id=None, *, ensure=False):
        """Per-channel display number + channel name/link from the record.

        Direct post/edit paths that bypass the outbox resolve the same
        identity here; a lookup failure renders without it rather than
        manufacturing a number or a link.
        """
        try:
            from capitalguard.application.services.identity_service import IdentityService
            from capitalguard.infrastructure.db.uow import session_scope

            with session_scope() as session:
                identity = IdentityService.channel_face_identity(
                    session, rec.id, int(channel_id), message_id=message_id, ensure=ensure)
                if ensure:
                    session.commit()
                return identity
        except Exception as exc:
            log.warning("Channel face identity unavailable (%s)", type(exc).__name__)
            return {}

    async def render_trade_card(self, rec, username, *, is_initial_publish=False, raise_on_error=False,
                                channel_refresh=False, channel_decision=False,
                                include_recorded_close=False, display_number=None,
                                channel_name=None, channel_url=None):
        quote = None if channel_decision else self.observed_trade_card_quote(
            rec, channel_refresh=channel_refresh)
        return await build_trade_card_text(rec, username, is_initial_publish, raise_on_error,
                                           observed_quote=quote, channel_decision=channel_decision,
                                           include_recorded_close=include_recorded_close,
                                           display_number=display_number,
                                           channel_name=channel_name, channel_url=channel_url)

    async def post_to_channel(self, channel_id: Union[int, str], rec: Recommendation,
                            keyboard: Optional[InlineKeyboardMarkup] = None, *, plan_delivery_id: int | None = None,
                            display_number: int | None = None, channel_name: str | None = None,
                            channel_url: str | None = None, strict: bool = False,
                            attempted_text_sink=None) -> Optional[Tuple[int, int]]:
        if carries_plan(rec):
            if type(plan_delivery_id) is not int or plan_delivery_id <= 0:
                return None
            keyboard = public_channel_keyboard(rec.id, self.bot_username, plan_delivery_id=plan_delivery_id, record_ref=getattr(rec, 'public_ref', None))
        if keyboard is None:
            keyboard = public_channel_keyboard(rec.id, self.bot_username,
                                               channel_id=channel_id if type(channel_id) is int else None,
                                               record_ref=getattr(rec, 'public_ref', None))
        # Face 2k: the per-channel number is assigned at first publication
        # and the channel name is a link; result/reason live on the face.
        if display_number is None and channel_name is None:
            identity = self._channel_face_identity(channel_id, rec, ensure=True)
            display_number = identity.get('display_number')
            channel_name = identity.get('channel_name')
            channel_url = channel_url or identity.get('channel_url')
        text = await self.render_trade_card(rec, self.bot_username, is_initial_publish=True, raise_on_error=True,
                                            channel_decision=True, display_number=display_number,
                                            channel_name=channel_name, channel_url=channel_url)
        if attempted_text_sink is not None:
            # Durable exact-text stamp before Telegram contact: an
            # unconfirmed CREATE/REPLACE can then be matched in the
            # channel instead of staying sealed forever.  A sink
            # failure raises before any send, so it is confirmed
            # not-sent and safely retryable by the outbox.
            attempted_text_sink(text)
        return await self._send_text(channel_id, text, keyboard, strict=strict)

    async def edit_recommendation_card_by_ids(self, channel_id: Union[int, str],
                                            message_id: int,
                                            rec: Recommendation,
                                            bot_username: str = None, *, plan_delivery_id: int | None = None, scalar_delivery_id: int | None = None,
                                            display_number: int | None = None, channel_name: str | None = None,
                                            channel_url: str | None = None, strict: bool = False) -> bool:
        is_plan = carries_plan(rec)
        if is_plan and (type(plan_delivery_id) is not int or plan_delivery_id <= 0):
            return False
        uname = bot_username or self.bot_username
        
        keyboard = public_channel_keyboard(rec.id, uname, plan_delivery_id=plan_delivery_id if is_plan else None,
                                           scalar_delivery_id=scalar_delivery_id if not is_plan else None,
                                           channel_id=channel_id if type(channel_id) is int else None,
                                           message_id=message_id,
                                           record_ref=getattr(rec, 'public_ref', None))
        if display_number is None and channel_name is None:
            identity = self._channel_face_identity(channel_id, rec, message_id, ensure=True)
            display_number = identity.get('display_number')
            channel_name = identity.get('channel_name')
            channel_url = channel_url or identity.get('channel_url')
        text = await self.render_trade_card(rec, uname, is_initial_publish=False, raise_on_error=True,
                                            channel_decision=True, display_number=display_number,
                                            channel_name=channel_name, channel_url=channel_url)
        return await self._edit_text(channel_id, message_id, text, keyboard, strict=strict)

    async def post_notification_reply(self, chat_id: int, message_id: int, text: str, *, require_reply: bool = False,
                                      reply_markup: InlineKeyboardMarkup | None = None) -> int | bool:
        """Return the actual Telegram reply ID, not the original anchor or a bool ACK."""
        from telegram import ReplyParameters

        if require_reply and (type(message_id) is not int or message_id <= 0):
            return False
        options = ({'reply_parameters': ReplyParameters(message_id=message_id, allow_sending_without_reply=False)}
                   if require_reply else {'reply_to_message_id': message_id, 'allow_sending_without_reply': True})
        if reply_markup is not None:
            options['reply_markup'] = reply_markup
        try:
            sent = await self.bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, **options)
            reply_id = getattr(sent, 'message_id', None)
            same_chat = getattr(getattr(sent, 'chat', None), 'id', None) == chat_id
            return reply_id if same_chat and type(reply_id) is int and reply_id > 0 and reply_id != message_id else False
        except Exception as e:
            # Only an explicit Telegram rejection proves the anchor is unavailable.
            # Timeouts and other ambiguous transport outcomes remain unconfirmed.
            if require_reply and isinstance(e, BadRequest) and str(e).casefold() in {
                "message to be replied not found", "message to reply not found",
                "reply message not found", "replied message not found",
            }:
                raise TelegramReplyOriginalNotFound() from None
            if require_reply and isinstance(e, RetryAfter):
                raise TelegramRetryAfter(e.retry_after) from None
            if require_reply and isinstance(e, (BadRequest, Forbidden)):
                raise TelegramSendRejected(type(e).__name__) from None
            if require_reply and isinstance(e, (TimedOut, NetworkError)):
                raise TelegramSendUnconfirmed(type(e).__name__) from None
            log.error("Reply failed %s/%s (%s)", chat_id, message_id, type(e).__name__)
            return False
# --- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE ---