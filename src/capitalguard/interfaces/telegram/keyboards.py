# --- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/interfaces/telegram/keyboards.py ---
# File: src/capitalguard/interfaces/telegram/keyboards.py
# Version: v58.0.0-LIVE-CARD (Refresh Button Added)
# ✅ THE FIX: Added 'Refresh' button to public_channel_keyboard
# 🎯 IMPACT: Maintains ALL existing functionality while adding the new refresh feature

import math
import re
from urllib.parse import urlencode
import logging
import asyncio
from decimal import Decimal
from typing import List, Iterable, Set, Optional, Any, Dict, Tuple, Union
from enum import Enum

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from capitalguard.config import settings
from capitalguard.interfaces.telegram.owner_web_app_menu import configured_web_app_origin

from capitalguard.application.display_presentation import display_ref_or_unavailable, source_label_ar
from capitalguard.domain.entities import Recommendation as RecommendationEntity, RecommendationStatus
from capitalguard.domain.entities import UserTradeStatus
from capitalguard.domain.financial_metrics import price_return_pct, effective_entry

# ✅ R2: Import PriceService for type hinting
if False:
    from capitalguard.application.services.price_service import PriceService

logger = logging.getLogger(__name__)

# --- Constants ---
ITEMS_PER_PAGE_HUB = 6 # (Design 2 has 6 items)
ITEMS_PER_PAGE_CHANNELS = 8
MAX_BUTTON_TEXT_LENGTH = 60 # (Increased for card text)
MAX_CALLBACK_DATA_LENGTH = 64

# --- Internal Helpers ---
def _to_decimal(value: Any, default: Decimal = Decimal('0')) -> Decimal:
    while hasattr(value, 'value') and not isinstance(value, (str, bytes)):
        value = value.value
    if isinstance(value, bool):
        return default
    if isinstance(value, Decimal): 
        return value if value.is_finite() else default
    if value is None: 
        return default
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else default
    except Exception: 
        return default

def _format_price(price: Any) -> str:
    price_dec = _to_decimal(price)
    if not price_dec.is_finite() or price_dec == Decimal(0):
        return "غير متاح"
    # Plain decimal with every stored digit: %g rounds to six
    # significant figures (67156.9617 -> 67156.9) and renders small
    # 8-decimal prices in scientific notation (1.234e-05).  The card
    # shows the whole number instead; trailing zeros carry no value.
    return format(price_dec.normalize(), "f")

def _truncate_text(text: str, max_length: int = MAX_BUTTON_TEXT_LENGTH) -> str:
    """Truncates text with ellipsis if too long."""
    text = str(text or "")
    return text if len(text) <= max_length else text[:max_length-3] + "..."

def _get_attr(obj: Any, attr: str, default: Any = None) -> Any:
    """Safely gets attribute, handles domain objects with .value."""
    val = getattr(obj, attr, default)
    return getattr(val, 'value', val)


# --- Core Callback Architecture ---
class CallbackNamespace(Enum):
    POSITION = "pos"
    RECOMMENDATION = "rec"
    EXIT_STRATEGY = "exit"
    NAVIGATION = "nav" # (Legacy)
    PUBLICATION = "pub"
    FORWARD_PARSE = "fwd_parse"
    SAVE_TEMPLATE = "save_template"
    MGMT = "mgmt" # ✅ R2: New namespace for Hub navigation

class CallbackAction(Enum):
    SHOW = "sh"
    UPDATE = "up"
    NAVIGATE = "nv" # (Legacy)
    SHOW_LIST = "show_list" # ✅ R2: New navigation action
    HUB = "hub" # ✅ R2: New hub action
    BACK = "bk"
    CLOSE = "cl"
    PARTIAL = "pt"
    CONFIRM = "cf"
    WATCH_CHANNEL = "watch"
    CANCEL = "cn"
    EDIT_FIELD = "edit_field"
    TOGGLE = "toggle"
    ACTIVATE_TRADE = "activate_trade"
    CONFIRM_MARKET = "mkt"  # one-tap market confirm on a personal trade whose market was assumed (M2)

class CallbackDataTooLongError(ValueError):
    """Fixed-text error; never carries the callback content."""


class CallbackBuilder:
    @staticmethod
    def create(namespace: Union[CallbackNamespace, str], action: Union[CallbackAction, str], *params) -> str:
        """Builds a callback data string, ensuring it fits Telegram limits."""
        ns_val = namespace.value if isinstance(namespace, CallbackNamespace) else namespace
        act_val = action.value if isinstance(action, CallbackAction) else action
        # ✅ R2: Ensure all params are strings
        param_str = ":".join(map(str, params))
        base = f"{ns_val}:{act_val}"
        if param_str: 
            base = f"{base}:{param_str}"

        encoded = base.encode('utf-8')
        if len(encoded) > MAX_CALLBACK_DATA_LENGTH:
            # Telegram's limit is in BYTES. Cutting would silently change an id or action
            # (wrong target or collision), so fail closed. Log sizes only: data can carry ids/user text.
            logger.error("Callback data is %d bytes, over the %d byte limit; refusing to build", len(encoded), MAX_CALLBACK_DATA_LENGTH)
            raise CallbackDataTooLongError("Callback data exceeds the Telegram 64 byte limit.")
        return base

    @staticmethod
    def parse(callback_data: str) -> Dict[str, Any]:
        """Parses a callback data string."""
        try:
            parts = callback_data.split(':')
            return {
                'raw': callback_data,
                'namespace': parts[0] if parts else None,
                'action': parts[1] if len(parts) > 1 else None,
                'params': parts[2:] if len(parts) > 2 else []
            }
        except Exception as e:
            # type only: callback data and exception text can carry ids or user text
            logger.error("Failed to parse callback data (%s)", type(e).__name__)
            return {'raw': callback_data, 'error': 'Parsing failed'}

def parse_cq_parts(callback_data: str) -> List[str]:
    """Legacy helper."""
    parsed = CallbackBuilder.parse(callback_data)
    parts = []
    if parsed.get('namespace'): 
        parts.append(parsed['namespace'])
    if parsed.get('action'): 
        parts.append(parsed['action'])
    if parsed.get('params'): 
        parts.extend(parsed['params'])
    return parts


# --- UI Constants ---
class StatusIcons:
    PENDING = "⏳" # Used for PENDING_ACTIVATION
    ACTIVE = "▶️"
    PROFIT = "🟢"
    LOSS = "🔴"
    CLOSED = "🏁"
    ERROR = "⚠️"
    BREAK_EVEN = "🔵"
    SHADOW = "👻"
    WATCHLIST = "👁️"
    CANCELLED = "🚫"

class ButtonTexts:
    BACK_TO_LIST = "⬅️ العودة للقائمة"
    BACK_TO_MAIN = "🏠 الرئيسية" # ✅ R2: "Home"
    PREVIOUS = "⬅️"
    NEXT = "➡️"
    CONFIRM = "✅ تأكيد"
    CANCEL = "❌ إلغاء"


# --- Status & Navigation Logic ---
class StatusDeterminer:
    @staticmethod
    def determine_icon(item: Any, live_price: Optional[float] = None) -> str:
        """Determines the status icon based on item state and live price."""
        try:
            is_trade = getattr(item, 'is_user_trade', False)
            if is_trade:
                status_value = _get_attr(item, 'orm_status_value')
            else:
                status = _get_attr(item, 'status')
                status_value = status.value if hasattr(status, 'value') else str(status).upper()
            if status_value not in (
                    UserTradeStatus.WATCHLIST.value,
                    UserTradeStatus.PENDING_ACTIVATION.value,
                    UserTradeStatus.ACTIVATED.value,
                    UserTradeStatus.CANCELLED.value,
                    RecommendationStatus.PENDING.value,
                    RecommendationStatus.ACTIVE.value,
                    RecommendationStatus.CLOSED.value):
                # Projections that carry only the unified status still
                # show their real state icon, never a warning triangle
                # on a card whose status text says «مغلقة».
                status_value = {
                    "ACTIVE": RecommendationStatus.ACTIVE.value,
                    "WATCHLIST": RecommendationStatus.PENDING.value,
                    "CLOSED": RecommendationStatus.CLOSED.value,
                }.get(str(getattr(item, 'unified_status', '') or '').upper(),
                      status_value)

            if status_value == UserTradeStatus.WATCHLIST.value: 
                return StatusIcons.WATCHLIST
            if status_value == UserTradeStatus.PENDING_ACTIVATION.value: 
                return StatusIcons.PENDING
            if status_value == RecommendationStatus.PENDING.value: 
                return StatusIcons.PENDING
            
            if status_value == UserTradeStatus.CANCELLED.value:
                return StatusIcons.CANCELLED

            if status_value == RecommendationStatus.CLOSED.value:
                # A recommendation terminated before entry is CLOSED with a PENDING_CANCELLED,
                # INVALIDATED or REVERSED_BEFORE_ENTRY event and no activation/close evidence at
                # all - the same guarded rule the card applies (ui_texts._terminated_before_entry):
                # a genuinely closed trade with an old such event keeps its closed icon.
                from capitalguard.interfaces.telegram.ui_texts import _terminated_before_entry
                return StatusIcons.CANCELLED if _terminated_before_entry(item) else StatusIcons.CLOSED
                
            if status_value in [RecommendationStatus.ACTIVE.value, UserTradeStatus.ACTIVATED.value]:
                entry_dec = _to_decimal(effective_entry(item))
                sl_dec = _to_decimal(_get_attr(item, 'stop_loss'))
                
                if live_price is not None:
                    side = _get_attr(item, 'side')
                    if entry_dec > 0:
                        pnl = price_return_pct(entry_dec, live_price, side, strict=True)
                        if pnl is None:
                            return StatusIcons.ACTIVE  # price not usable: no profit/loss icon
                        if pnl > 0.05:
                            return StatusIcons.PROFIT
                        elif pnl < -0.05:
                            return StatusIcons.LOSS
                        else:
                            return StatusIcons.BREAK_EVEN # PnL is near 0
                return StatusIcons.ACTIVE
        
        except Exception as e:
            logger.warning("Status determination failed: error_type=%s", type(e).__name__)
        return StatusIcons.ERROR

class NavigationBuilder:
    @staticmethod
    def build_pagination(current_page: int, total_pages: int,
                         base_ns: CallbackNamespace = CallbackNamespace.MGMT,
                         base_action: CallbackAction = CallbackAction.SHOW_LIST,
                         extra_params: Tuple = ()
                         ) -> List[InlineKeyboardButton]:
        """Builds pagination buttons using CallbackBuilder."""
        buttons = []
        if current_page > 1: 
            buttons.append(InlineKeyboardButton(ButtonTexts.PREVIOUS, callback_data=CallbackBuilder.create(base_ns, base_action, *(extra_params + (current_page - 1,)))))
        if total_pages > 1: 
            buttons.append(InlineKeyboardButton(f"📄 {current_page}/{total_pages}", callback_data="noop"))
        if current_page < total_pages: 
            buttons.append(InlineKeyboardButton(ButtonTexts.NEXT, callback_data=CallbackBuilder.create(base_ns, base_action, *(extra_params + (current_page + 1,)))))
        
        return buttons

# --- Keyboard Factories (R2 REFACTORED) ---

# One list card is normally one button of at most 140 characters.
# Label tiers compress only labels: no tier may drop, shorten, or
# glue together a required field, and the channel title is whole
# in every tier, so two channels differing anywhere in the title
# can never render the same card.  When the widest supported
# values cannot honestly fit one button (four Numeric(20,8)
# prices, a 24-character asset and a 40-character reference alone
# exceed 140), the same card continues on following buttons with
# the same callback, split only between whole labelled fields --
# or, for an over-long title, between whole words -- so no field,
# number, status, or channel identity is lost and no blind
# truncation ever runs.
CARD_BUTTON_LIMIT = 140
_CHANNEL_SLOT = "\x00channel\x00"


def _card_within_budget(tiers: List[List[str]],
                        channel_text: str) -> Optional[str]:
    """First all-field tier fitting one button whole, else ``None``.

    The channel title is never shortened: a tier counts only when
    its whole text, title included, is within the limit.
    Returning ``None`` is the caller's signal to continue the card
    on further buttons; this function never truncates a field.
    """
    for lines in tiers:
        text = "\n".join(lines).replace(_CHANNEL_SLOT, channel_text)
        if len(text) <= CARD_BUTTON_LIMIT:
            return text
    return None


def _card_button_texts(segments: List[str]) -> List[str]:
    """Pack whole card segments into buttons of at most 140 chars.

    Word boundaries stay word boundaries.  A single over-long word
    is continued with an explicit ``…`` marker on both sides of the
    break, so a title whose 141st character is a space can never
    render byte-identical to the same characters continued as one
    word.  Pieces are capped below the button limit so a short
    label (``القناة:``) always packs with the first piece instead
    of becoming a standalone button.
    """
    pieces: List[str] = []
    for segment in segments:
        # Escape a literal ellipsis (and the escape joiner itself)
        # so neither can be mistaken for an inserted
        # word-continuation marker below: literal «…» renders
        # «…⁠», literal joiner doubles, inserted «…» stands alone.
        rest = segment.replace("\u2060", "\u2060\u2060").replace("…", "…\u2060")
        while len(rest) > CARD_BUTTON_LIMIT:
            cut = rest.rfind(" ", 0, CARD_BUTTON_LIMIT + 1)
            if cut >= 20:
                pieces.append(rest[:cut])
                rest = rest[cut + 1:]
            else:
                # A short label before one over-long word: fill the
                # button with label + word start and mark the break
                # as a word continuation on both sides, never a
                # standalone label or a blind cut.
                pieces.append(rest[:CARD_BUTTON_LIMIT - 1] + "…")
                rest = "…" + rest[CARD_BUTTON_LIMIT - 1:]
        if rest:
            pieces.append(rest)
    buttons: List[str] = []
    current = ""
    for piece in pieces:
        candidate = f"{current}\n{piece}" if current else piece
        if len(candidate) <= CARD_BUTTON_LIMIT:
            current = candidate
        else:
            if current:
                buttons.append(current)
            current = piece
    if current:
        buttons.append(current)
    return buttons or [""]


async def build_open_recs_keyboard(
    items_list: List[Any], 
    current_page: int, 
    price_service: "PriceService",
    list_type: str # ✅ R2: "activated" or "watchlist"
) -> InlineKeyboardMarkup:
    """
    ✅ R2 (Design 2 & 4) Updated Keyboard Builder.
    Builds the paginated "Card UI" keyboard for Activated or Watchlist items.
    """
    try:
        if not items_list:
            return InlineKeyboardMarkup([
                [InlineKeyboardButton("📭 لا عناصر هنا بعد — حوِّل توصية من قناتها لمتابعتها أو أنشئ توصية جديدة.", callback_data="noop")],
                [InlineKeyboardButton("🏠 محفظتي", callback_data=CallbackBuilder.create(CallbackNamespace.MGMT, CallbackAction.HUB))]
            ])

        # --- 2. Paginate the display list ---
        total_items = len(items_list)
        total_pages = math.ceil(total_items / ITEMS_PER_PAGE_HUB) or 1
        current_page = max(1, min(current_page, total_pages))
        start_index = (current_page - 1) * ITEMS_PER_PAGE_HUB
        paginated_items = items_list[start_index : start_index + ITEMS_PER_PAGE_HUB]
        
        # --- 3. Fetch prices only for items on the current page ---
        assets_to_fetch = {
            (_get_attr(item, 'asset'), _get_attr(item, 'market', 'Futures')) 
            for item in paginated_items if _get_attr(item, 'asset')
        }
        
        price_tasks = [price_service.get_cached_price(asset, market) for asset, market in assets_to_fetch]
        price_results = await asyncio.gather(*price_tasks, return_exceptions=True)
        prices_map = {asset_market[0]: price for asset_market, price in zip(assets_to_fetch, price_results) if not isinstance(price, Exception) and price is not None}

        # --- 4. Build keyboard rows (Design 2 & 4) ---
        keyboard_rows = []
        for item in paginated_items:
            if getattr(item, 'plan_monitor_link_only', False):
                cb = CallbackBuilder.create(CallbackNamespace.POSITION, CallbackAction.SHOW, 'trade', item.id, list_type, current_page)
                keyboard_rows.append([InlineKeyboardButton("متابعة خطة · تحقق من الوصول", callback_data=cb)])
                continue
            rec_id, asset, side = _get_attr(item, 'id'), _get_attr(item, 'asset'), _get_attr(item, 'side')
            entry = effective_entry(item)
            live_price = prices_map.get(asset)
            
            status_icon = StatusDeterminer.determine_icon(item, live_price)
            item_type_str = 'trade' if getattr(item, 'is_user_trade', False) else 'rec'

            # Build a compact, source-aware card.  Identity is a qualified
            # reference or «المرجع غير متاح»; the row id stays in callback
            # transport only and is never printed as a reference.
            card_lines = []
            identity_text = display_ref_or_unavailable(
                getattr(item, 'display_ref', None), getattr(item, 'public_ref', None))
            # A channel code/id is an internal identity, never a title
            # substitute: only a real title/name is shown, and an unnamed
            # channel keeps its explicit Arabic label instead of dropping
            # the line (or leaking the internal code in its place).  The
            # first non-blank candidate wins, so a whitespace-only title
            # never blocks a real channel_name behind it; a candidate
            # that is itself the internal code/id is not a name.
            _codes = getattr(item, 'channel_codes', None) or []
            if isinstance(_codes, (str, bytes)):
                _codes = [_codes]
            _internal_channel_ids = {
                str(v).strip() for v in (
                    getattr(item, 'channel_code', None),
                    getattr(item, 'channel_id', None),
                    getattr(item, 'channel_telegram_id', None),
                    *_codes,
                ) if v is not None and str(v).strip()
            }
            channel_text = ""
            for _candidate in (getattr(item, 'channel_title', None),
                               getattr(item, 'channel_name', None)):
                _cleaned = " ".join(str(_candidate).split()) if _candidate is not None else ""
                if not _cleaned or _cleaned in _internal_channel_ids:
                    continue
                if re.fullmatch(r"CH-[0-9]{6,}", _cleaned, re.IGNORECASE):
                    continue
                channel_text = _cleaned
                break
            channel_line = f"القناة: {channel_text}" if channel_text else "قناة غير مسماة"
            # Visible status text on every tier: the unified status
            # first, then the row status, then the list itself (a
            # history row is closed) -- never «حالة غير مصنفة» on a
            # card whose state the list already proves.
            _raw_status = str(
                getattr(item, 'unified_status', '')
                or _get_attr(item, 'orm_status_value')
                or _get_attr(item, 'status')
                or '').upper()
            _effective_status = {
                "ACTIVE": "ACTIVE", "ACTIVATED": "ACTIVE",
                "WATCHLIST": "WATCHLIST", "PENDING": "WATCHLIST",
                "PENDING_ACTIVATION": "WATCHLIST",
                "CLOSED": "CLOSED", "CANCELLED": "CLOSED",
            }.get(_raw_status) or {
                "activated": "ACTIVE", "history": "CLOSED",
            }.get(list_type, "WATCHLIST")
            _status_ar = {"ACTIVE": "مفعّلة", "WATCHLIST": "بانتظار الدخول",
                          "CLOSED": "مغلقة"}[_effective_status]
            _stop = _get_attr(item, 'stop_loss') or _get_attr(item, 'stop')
            # Entity targets are a value object carrying .values; some
            # projections carry a plain list. Iterating the container
            # itself raised TypeError and the whole list degraded to the
            # load-error panel, hiding every row's status icon.
            _targets = _get_attr(item, 'targets')
            _tgts = getattr(_targets, 'values', _targets) or []
            _next = None
            for _t in _tgts:
                _p = _t.get('price') if isinstance(_t, dict) else getattr(_t, 'price', None)
                _p = getattr(_p, 'value', _p)
                _hit = _t.get('hit') if isinstance(_t, dict) else getattr(_t, 'hit', None)
                if _p is not None and not _hit:
                    _next = _p; break
            _detail_line = (f"الحالة: {_status_ar} · وقف الخسارة: {_format_price(_stop) if _stop is not None else 'غير مذكور'}"
                            f" · الهدف التالي: {_format_price(_next) if _next is not None else 'لا هدف تالٍ'}")
            source_type = getattr(item, 'source_type', '') or 'ANALYST_RECOMMENDATION'
            source_icon = {'DIRECT_INPUT': '📝', 'TRACKED_RECOMMENDATION': '📡'}.get(source_type, '🧠')
            source_label = f"{source_icon} {source_label_ar(source_type)}"
            side_label = {'LONG': 'شراء LONG', 'SHORT': 'بيع SHORT'}.get(str(side).upper(), 'الاتجاه غير متاح')

            if list_type == "activated":
                pnl_str = "العائد: غير متاح"
                _pnl_value = "غير متاح"
                if live_price is not None:
                    pnl = price_return_pct(entry, live_price, side, strict=True)
                    if pnl is not None:
                        _pnl_value = f"{pnl:+.2f}%"
                        pnl_str = f"العائد: {_pnl_value}"

                _result_line = f"{pnl_str} · الدخول: {_format_price(entry)}"
            elif list_type == "history":
                # Personal trades carry final_pnl_percentage; a closed
                # analyst recommendation carries the canonical recorded
                # return as pnl_percentage (no return column exists on
                # its table).  Either absent stays «غير متاح».
                pnl = getattr(item, "final_pnl_percentage", None)
                if pnl is None:
                    pnl = getattr(item, "pnl_percentage", None)
                exit_price = _get_attr(item, "exit_price")
                _pnl_value = f"{float(pnl):+.2f}%" if pnl is not None else "غير متاح"
                pnl_str = f"العائد: {_pnl_value}"
                _basis = getattr(item, "pnl_basis", None)
                # Compact basis tag for the tightest tier: a legacy or
                # partial return never reads as a plain return there.
                _basis_tag = "عائد"
                if pnl is not None and _basis == "LEGACY_LAST_EXIT":
                    pnl_str = pnl_str.replace("العائد:", "العائد (سجل قديم بآخر خروج):", 1)
                    _basis_tag = "قديم"
                elif pnl is not None and _basis == "EXITS_INCOMPLETE":
                    pnl_str = pnl_str.replace("العائد:", "العائد (بيانات جزئية):", 1)
                    _basis_tag = "جزئي"
                _result_line = (f"{pnl_str} · الدخول: {_format_price(entry)}"
                                f" | الخروج: {_format_price(exit_price)}")
            else: # Watchlist or source-separated lists.
                status_icon = StatusIcons.ACTIVE if _effective_status == 'ACTIVE' else StatusIcons.WATCHLIST
                price_str = f"السعر الحالي: {_format_price(live_price)}" if live_price else "السعر: غير متاح"
                _result_line = f"{price_str} · الدخول: {_format_price(entry)}"

            # One card, normally one button of 140 characters whole
            # (see _card_within_budget): full labels when they fit,
            # then compact, then terse -- labels compress, fields
            # and the channel title never do.
            _stop_s = _format_price(_stop) if _stop is not None else 'غير مذكور'
            _next_s = _format_price(_next) if _next is not None else 'لا هدف تالٍ'
            _entry_s = _format_price(entry)
            if list_type == "history":
                _result_terse = f"{pnl_str} دخول {_entry_s} خروج {_format_price(exit_price)}"
                # Tightest tiers only: entry and exit stay named in
                # words (never a bare arrow) and the PnL basis stays
                # tagged (قديم/جزئي/عائد), so the status text, every
                # number whole, the channel and the reference all fit
                # the one 140-character card -- the MOG history row
                # (short, long and unnamed channel) included.
                _result_min = (f"دخول:{_entry_s} خروج:{_format_price(exit_price)}"
                               f" {_basis_tag}:{_pnl_value}")
            elif list_type == "activated":
                _result_terse = f"{pnl_str} دخول {_entry_s}"
                _result_min = f"عائد:{_pnl_value} دخول:{_entry_s}"
            else:
                _price_s = _format_price(live_price) if live_price else 'غير متاح'
                _result_terse = f"سعر {_price_s} دخول {_entry_s}"
                _result_min = f"سعر:{_price_s} دخول:{_entry_s}"
            _side_en = str(side).upper() if str(side).upper() in ('LONG', 'SHORT') else 'الاتجاه غير متاح'
            _chan_named = f"القناة: {_CHANNEL_SLOT}" if channel_text else "قناة غير مسماة"
            _chan_bare = _CHANNEL_SLOT if channel_text else "قناة غير مسماة"
            _chan_min = _CHANNEL_SLOT if channel_text else "غير مسماة"
            card_text = _card_within_budget([
                [f"{status_icon} {source_label} \u2022 {asset} ({side_label})",
                 _detail_line, _result_line,
                 f"{_chan_named} \u00b7 المرجع: {identity_text}"],
                [f"{status_icon} {source_label_ar(source_type)} {asset} {side_label} {_status_ar}",
                 f"الوقف: {_stop_s} \u00b7 التالي: {_next_s}",
                 _result_line.replace(' | ', ' \u00b7 '),
                 f"{_chan_named} \u00b7 المرجع: {identity_text}"],
                [f"{status_icon}{source_icon} {asset} {_side_en} {_status_ar}",
                 f"وقف {_stop_s} تالٍ {_next_s}", _result_terse,
                 f"{_chan_bare} {identity_text}"],
                [f"{status_icon}{source_icon} {asset} {_side_en} {_status_ar}",
                 f"وقف:{_stop_s} تالٍ:{_next_s}", _result_min,
                 f"{_chan_bare} {identity_text}"],
                # Tightest one-button tier: SL/TP stay separate and
                # labelled, entry/exit stay named in words, the
                # status text, whole asset, whole channel title (or
                # the unnamed marker) and whole reference survive.
                # Beyond this tier the card continues labelled on
                # following buttons instead of dropping or gluing
                # any field.
                [f"{status_icon} {asset} {_side_en} {_status_ar}",
                 f"SL:{_stop_s} TP:{_next_s}", _result_min,
                 f"{_chan_min} {identity_text}"],
            ], channel_text)

            if card_text is None:
                # Widest values cannot fit one honest button: the
                # card continues whole on following buttons, every
                # required field present and labelled.
                card_texts = _card_button_texts([
                    f"{status_icon} {asset} {_side_en} {_status_ar}",
                    f"SL:{_stop_s} TP:{_next_s}",
                    _result_min,
                    f"القناة: {channel_text}" if channel_text else "قناة غير مسماة",
                    f"المرجع: {identity_text}",
                ])
            else:
                card_texts = [card_text]

            # Add separator
            keyboard_rows.append([InlineKeyboardButton("━━━━━━━━━━━━━━━━━━", callback_data="noop")])

            callback_data = CallbackBuilder.create(
                CallbackNamespace.POSITION, CallbackAction.SHOW,
                item_type_str, rec_id,
                list_type, current_page # Pass context for "Back" button
            )
            for _text in card_texts:
                keyboard_rows.append([InlineKeyboardButton(_text, callback_data=callback_data)])
        
        # --- 5. Add navigation ---
        keyboard_rows.append([InlineKeyboardButton("━━━━━━━━━━━━━━━━━━", callback_data="noop")])
        
        nav_buttons = NavigationBuilder.build_pagination(
            current_page, 
            total_pages,
            base_ns=CallbackNamespace.MGMT,
            base_action=CallbackAction.SHOW_LIST,
            extra_params=(list_type,) # Pass list_type in navigation
        )
        if nav_buttons:
            keyboard_rows.append(nav_buttons)
            
        keyboard_rows.append([InlineKeyboardButton(ButtonTexts.BACK_TO_MAIN, callback_data=CallbackBuilder.create(CallbackNamespace.MGMT, CallbackAction.HUB))])
        return InlineKeyboardMarkup(keyboard_rows)
    
    except Exception as e:
        logger.error("Open recs keyboard build failed: error_type=%s", type(e).__name__)
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("⚠️ تعذّر تحميل البيانات", callback_data="noop")],
            [InlineKeyboardButton(ButtonTexts.BACK_TO_MAIN, callback_data=CallbackBuilder.create(CallbackNamespace.MGMT, CallbackAction.HUB))]
        ])

# ✅ R2 (Design 5): New keyboard for showing channel list
def build_channels_list_keyboard(
    channels_summary: List[Dict[str, Any]], 
    current_page: int, 
    list_type: str = "channels"
) -> InlineKeyboardMarkup:
    """
    Builds the paginated "Card UI" keyboard for Watched Channels list (Design 5).
    """
    try:
        if not channels_summary:
            return InlineKeyboardMarkup([
                [InlineKeyboardButton("📭 لا توجد قنوات للمتابعة.", callback_data="noop")],
                [InlineKeyboardButton(ButtonTexts.BACK_TO_MAIN, callback_data=CallbackBuilder.create(CallbackNamespace.MGMT, CallbackAction.HUB))]
            ])

        # --- Paginate ---
        total_items = len(channels_summary)
        total_pages = math.ceil(total_items / ITEMS_PER_PAGE_CHANNELS) or 1
        current_page = max(1, min(current_page, total_pages))
        start_index = (current_page - 1) * ITEMS_PER_PAGE_CHANNELS
        paginated_items = channels_summary[start_index : start_index + ITEMS_PER_PAGE_CHANNELS]
        
        keyboard_rows = []
        for item in paginated_items:
            channel_id = item.get("id") # This is WatchedChannel ID or "direct"
            title = item.get("title") or "قناة غير معروفة"
            count = item.get("count", 0)
            
            card_text = f"📡 {title} — {count} صفقات"
            
            keyboard_rows.append([InlineKeyboardButton("━━━━━━━━━━━━━━━━━━", callback_data="noop")])
            
            callback_data = CallbackBuilder.create(
                CallbackNamespace.MGMT, CallbackAction.SHOW_LIST, 
                f"channel_detail_{channel_id}", 1 # Go to page 1 of this channel's list
            )
            keyboard_rows.append([InlineKeyboardButton(_truncate_text(card_text, 60), callback_data=callback_data)])
        
        # --- Navigation ---
        keyboard_rows.append([InlineKeyboardButton("━━━━━━━━━━━━━━━━━━", callback_data="noop")])
        
        nav_buttons = NavigationBuilder.build_pagination(
            current_page, 
            total_pages,
            base_ns=CallbackNamespace.MGMT,
            base_action=CallbackAction.SHOW_LIST,
            extra_params=(list_type,)
        )
        if nav_buttons:
            keyboard_rows.append(nav_buttons)
            
        keyboard_rows.append([InlineKeyboardButton(ButtonTexts.BACK_TO_MAIN, callback_data=CallbackBuilder.create(CallbackNamespace.MGMT, CallbackAction.HUB))])
        return InlineKeyboardMarkup(keyboard_rows)

    except Exception as e:
        logger.error("Channels list keyboard build failed: error_type=%s", type(e).__name__)
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("⚠️ تعذّر تحميل القنوات", callback_data="noop")],
            [InlineKeyboardButton(ButtonTexts.BACK_TO_MAIN, callback_data=CallbackBuilder.create(CallbackNamespace.MGMT, CallbackAction.HUB))]
        ])


def build_editable_review_card(parsed_data: Dict[str, Any], channel_name: str = "Unknown") -> InlineKeyboardMarkup:
    """Builds the interactive review card with Activate/Watch buttons."""
    asset = parsed_data.get('asset') or "N/A"
    side = parsed_data.get('side') or "N/A"
    entry = _format_price(parsed_data.get('entry'))
    stop_loss = _format_price(parsed_data.get('stop_loss'))
    targets = parsed_data.get('targets', [])
    target_items = []
    for t in targets:
        price_str = _format_price(t.get('price'))
        close_pct = t.get('close_percent', 0.0)
        item_str = price_str
        # An unstated share (None) stays unstated on the card: no invented
        # 0%/100% and no crash comparing None with a number.
        if close_pct is not None and close_pct > 0:
            item_str += f"@{format(Decimal(str(close_pct)).normalize(), 'f')}%"
        target_items.append(item_str)
    target_str = ", ".join(target_items) if target_items else "N/A"
    leverage_x = parsed_data.get('leverage_x')
    leverage_str = f"{leverage_x}x" if leverage_x else "—"

    ns = CallbackNamespace.FORWARD_PARSE
    keyboard = [
        [
            InlineKeyboardButton(f"📝 {_truncate_text(f'Asset: {asset}')}",
                                 callback_data=CallbackBuilder.create(ns, CallbackAction.EDIT_FIELD, "asset")),
            InlineKeyboardButton(f"📝 {_truncate_text(f'Side: {side}')}",
                                 callback_data=CallbackBuilder.create(ns, CallbackAction.EDIT_FIELD, "side")),
        ],
        [
            InlineKeyboardButton(f"📝 {_truncate_text(f'Entry: {entry}')}",
                                 callback_data=CallbackBuilder.create(ns, CallbackAction.EDIT_FIELD, "entry")),
            InlineKeyboardButton(f"📝 {_truncate_text(f'SL: {stop_loss}')}",
                                 callback_data=CallbackBuilder.create(ns, CallbackAction.EDIT_FIELD, "stop_loss")),
        ],
        # Bounded layout: whole pairs, first page inline, one shared
        # edit continuation for the rest; controls below always reserved.
        *[[InlineKeyboardButton(f"📝 TP{i + 1}: {item}",
                                 callback_data=CallbackBuilder.create(ns, CallbackAction.EDIT_FIELD, "targets"))]
          for i, item in enumerate((target_items or ["N/A"])[:8])],
        *([[InlineKeyboardButton(f"📝 بقية الأهداف ({len(target_items) - 8}) — تحرير الكل",
                                 callback_data=CallbackBuilder.create(ns, CallbackAction.EDIT_FIELD, "targets"))]]
          if len(target_items) > 8 else []),
        [
            InlineKeyboardButton(f"⚖️ {_truncate_text(f'الرافعة: {leverage_str}')}",
                                 callback_data=CallbackBuilder.create(ns, CallbackAction.EDIT_FIELD, "leverage"))
        ],
        [
            InlineKeyboardButton("🚀 تفعيل الصفقة",
                                 callback_data=CallbackBuilder.create(ns, CallbackAction.CONFIRM, "activate")),
            InlineKeyboardButton("👁️ Watch Channel Only",
                                 callback_data=CallbackBuilder.create(ns, CallbackAction.WATCH_CHANNEL, "watch")),
        ],
        [
            InlineKeyboardButton(ButtonTexts.CANCEL,
                                 callback_data=CallbackBuilder.create(ns, CallbackAction.CANCEL, "discard")),
        ]
    ]
    return InlineKeyboardMarkup(keyboard)


# --- Management Sub-menu Keyboards (REFACTORED for R2 Nav) ---
def _refresh_price_button(rec_id) -> InlineKeyboardButton:
    """Read-only re-render of the management card with a fresh observed
    price (item 16): the same SHOW callback that opens the card, so a
    press changes no state and needs no lifecycle action."""
    return InlineKeyboardButton(
        "🔄 تحديث السعر",
        callback_data=CallbackBuilder.create(
            CallbackNamespace.POSITION, CallbackAction.SHOW, 'rec', rec_id))


def refresh_only_keyboard(rec: RecommendationEntity) -> InlineKeyboardMarkup:
    """Card keyboard for a structured-plan (PLAN) recommendation.

    The analyst panel's state-changing actions (partial/full close, exit
    management, edit) stay hidden for PLAN: its lifecycle is the ordered
    plan engine's, and the lifecycle guards refuse manual actions without
    an ordered exit proof. Refreshing the observed price changes nothing,
    so it alone is offered (item 16)."""
    return InlineKeyboardMarkup([[_refresh_price_button(_get_attr(rec, 'id'))]])


def analyst_control_panel_keyboard(rec: RecommendationEntity) -> InlineKeyboardMarkup:
    """
    Unified control panel for active recommendations.
    ✅ R2 (Design 3): Matches the new 2x3 button layout.
    """
    rec_id = _get_attr(rec, 'id')
    ns_rec = CallbackNamespace.RECOMMENDATION
    ns_exit = CallbackNamespace.EXIT_STRATEGY

    keyboard = [
        [
            _refresh_price_button(rec_id),
            InlineKeyboardButton("💰 إغلاق جزئي", callback_data=CallbackBuilder.create(ns_rec, "partial_close_menu", rec_id)),
        ],
        [ 
            InlineKeyboardButton("❌ إغلاق كلي", callback_data=CallbackBuilder.create(ns_rec, "close_menu", rec_id)),
            InlineKeyboardButton("📈 إدارة المخاطرة/الخروج", callback_data=CallbackBuilder.create(ns_exit, "show_menu", rec_id)),
        ],
        [
            InlineKeyboardButton("✏️ تعديل البيانات", callback_data=CallbackBuilder.create(ns_rec, "edit_menu", rec_id)),
        ]
    ]
    origin = configured_web_app_origin(settings.TELEGRAM_WEB_APP_URL)
    if origin:
        keyboard.append([InlineKeyboardButton(
            "🌐 تعديل عبر صفحة Web", web_app=WebAppInfo(url=f"{origin}/analyst/workspace"))])
    return InlineKeyboardMarkup(keyboard)

def _market_confirm_row(trade_id: int, batch_id: Optional[int] = None) -> list:
    """The one F/S market-confirm row. A followed (WATCH) item carries its batch id as a third param (owner item 1b, option c): the
    handler never trusts it, it re-reads the batch and checks owner, watch_result.trade_id and watch_deferred before acting."""
    extra = (batch_id,) if batch_id is not None else ()
    ns_pos = CallbackNamespace.POSITION
    return [
        InlineKeyboardButton("✅ العقود الآجلة (Futures)", callback_data=CallbackBuilder.create(ns_pos, CallbackAction.CONFIRM_MARKET, "F", trade_id, *extra)),
        InlineKeyboardButton("🔁 السوق الفوري (Spot)", callback_data=CallbackBuilder.create(ns_pos, CallbackAction.CONFIRM_MARKET, "S", trade_id, *extra)),
    ]


def build_watch_market_confirm_keyboard(trade_id: int, batch_id: int) -> InlineKeyboardMarkup:
    """A followed (WATCH) item offers both markets again (item 1c: the Spot walk exists)."""
    return InlineKeyboardMarkup([_market_confirm_row(trade_id, batch_id)])


def build_user_trade_control_keyboard(trade_id: int, orm_status_value: str, market_assumed: bool = False) -> InlineKeyboardMarkup:
    """
    Keyboard for managing a personal UserTrade.
    ✅ R2 (Design 3): Matches the new button layout.
    """
    ns_pos = CallbackNamespace.POSITION
    
    action_buttons = []
    
    if orm_status_value in (UserTradeStatus.WATCHLIST.value, UserTradeStatus.PENDING_ACTIVATION.value):
        action_buttons.append(
            InlineKeyboardButton("🚀 تفعيل الصفقة", 
                                 callback_data=CallbackBuilder.create(ns_pos, CallbackAction.ACTIVATE_TRADE, "trade", trade_id))
        )
        action_buttons.append(
            InlineKeyboardButton("❌ إغلاق الصفقة", 
                                 callback_data=CallbackBuilder.create(ns_pos, CallbackAction.CLOSE, "trade", trade_id))
        )
    elif orm_status_value == UserTradeStatus.ACTIVATED.value:
        action_buttons.append(
            InlineKeyboardButton("🔄 Refresh Price", 
                                 callback_data=CallbackBuilder.create(ns_pos, CallbackAction.SHOW, "trade", trade_id))
        )
        action_buttons.append(
            InlineKeyboardButton("❌ إغلاق الصفقة", 
                                 callback_data=CallbackBuilder.create(ns_pos, CallbackAction.CLOSE, "trade", trade_id))
        )

    if not action_buttons and orm_status_value not in [UserTradeStatus.CLOSED.value]:
        action_buttons.append(
            InlineKeyboardButton("🔄 Refresh Status", 
                                 callback_data=CallbackBuilder.create(ns_pos, CallbackAction.SHOW, "trade", trade_id))
        )
    
    rows = [action_buttons] if action_buttons else []
    if market_assumed is True:  # the post did not state the market: Futures was pre-filled, one tap confirms or flips it
        rows.append(_market_confirm_row(trade_id))
    # (The "Back" button is added by the caller)
    return InlineKeyboardMarkup(rows) if rows else None


# --- (Other Keyboards: build_confirmation_keyboard, creation flow, etc. remain) ---

def build_confirmation_keyboard(
    namespace: Union[CallbackNamespace, str],
    item_id: Union[int, str], 
    confirm_text: str = ButtonTexts.CONFIRM,
    cancel_text: str = ButtonTexts.CANCEL
) -> InlineKeyboardMarkup:
    """Builds a generic Yes/No confirmation keyboard using CallbackBuilder."""
    confirm_cb = CallbackBuilder.create(namespace, CallbackAction.CONFIRM, item_id)
    cancel_cb = CallbackBuilder.create(namespace, CallbackAction.CANCEL, item_id)
    return InlineKeyboardMarkup([[ 
        InlineKeyboardButton(confirm_text, callback_data=confirm_cb), 
        InlineKeyboardButton(cancel_text, callback_data=cancel_cb), 
    ]])

LEGACY_VISUAL_CREATOR_ENTRY_TEXT = "🚀 New Signal (Visual)"
VISUAL_CREATOR_ENTRY_TEXT = "إنشاء توصية"
# Reply-keyboard main-menu navigation labels (current + legacy aliases,
# routed in commands.register_commands). A text-input conversation state
# must never swallow these as typed input: pressing «محفظتي» mid-dialogue
# navigates, it is not a price/asset/note (reviewer 2026-12-29 11:57 Aden).
MAIN_MENU_NAV_TEXTS = (
    "📂 محفظتي", "📱 محفظة الويب", "📚 دليل الأوامر",
    "🎓 طلب الترقية إلى محلل", "🛠️ لوحة الإدارة",
    "📂 My Portfolio", "📱 Web Portfolio", "📚 /commands",
    "💎 ترقية لمحلل (Upgrade)", "🛠️ /admin",
)


def market_composer_button(*, private: bool, asset=None, market=None, side=None):
    origin = configured_web_app_origin(settings.TELEGRAM_WEB_APP_URL) if private else None
    if not origin:
        return None
    defaults = {}
    if isinstance(asset, str) and re.fullmatch(r'[A-Z0-9]{3,24}', asset):
        defaults['asset'] = asset
    if market in ('Spot', 'Futures'):
        defaults['market'] = market
    if side in ('LONG', 'SHORT') and (side == 'LONG' or market == 'Futures'):
        defaults['side'] = side
    suffix = f'?{urlencode(defaults)}' if defaults else ''
    return InlineKeyboardButton('🖥️ إنشاء توصية', web_app=WebAppInfo(url=f'{origin}/analyst/workspace{suffix}'))


def main_creation_keyboard(*, private: bool = False) -> InlineKeyboardMarkup:
    """Prefer the signed visual composer without hiding distinct authoring methods."""
    visual = market_composer_button(private=private)
    guided = InlineKeyboardButton('إنشاء موجّه في تيليجرام', callback_data='method_interactive')
    editor = InlineKeyboardButton('المحرر النصي المنظّم', callback_data='method_editor')
    quick = InlineKeyboardButton('سطر سريع للمحترفين (اختياري)', callback_data='method_quick')
    text = InlineKeyboardButton('إنشاء توصية من نص (اختياري)', callback_data='method_text')
    if visual:
        return InlineKeyboardMarkup([[visual], [text], [guided], [editor], [quick]])
    # Non-private callers never get a signed launcher.
    return InlineKeyboardMarkup([[guided], [quick], [editor], [text]])


def asset_choice_keyboard(recent_assets: List[str]) -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(asset, callback_data=f"asset_{asset}") for asset in recent_assets]
    keyboard = [buttons[i: i + 3] for i in range(0, len(buttons), 3)]
    keyboard.append([InlineKeyboardButton("✍️ اكتب أصلاً آخر", callback_data="asset_new")])
    return InlineKeyboardMarkup(keyboard)

def side_market_keyboard(current_market: str = "Futures") -> InlineKeyboardMarkup:
    market_display = "Futures" if "futures" in current_market.lower() else "Spot"
    return InlineKeyboardMarkup([
        [ 
            InlineKeyboardButton(f"🟢 LONG / {market_display}", callback_data="side_LONG"),
            InlineKeyboardButton(f"🔴 SHORT / {market_display}", callback_data="side_SHORT") 
        ],
        [InlineKeyboardButton(f"🔄 تغيير السوق (الحالي: {market_display})", callback_data="side_menu")],
    ])

def market_choice_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📈 Futures", callback_data="market_Futures"), InlineKeyboardButton("💎 Spot", callback_data="market_Spot")],
        [InlineKeyboardButton("⬅️ رجوع", callback_data="market_back")],
    ])

def order_type_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⚡ دخول بسعر السوق MARKET — يُكمل في صفحة Web", callback_data="type_MARKET")],
        [InlineKeyboardButton("🎯 دخول بسعر محدد LIMIT", callback_data="type_LIMIT")],
        [InlineKeyboardButton("🚨 دخول عند الاختراق STOP_MARKET", callback_data="type_STOP_MARKET")],
    ])

def review_final_keyboard(review_token: str, *, paper_only: bool = False, no_channels: bool = False) -> InlineKeyboardMarkup:
    """Review action for normal publishing or for a paper save without channels."""
    short_token = review_token[:12]
    ns = CallbackNamespace.RECOMMENDATION
    notes = InlineKeyboardButton("📝 إضافة ملاحظات", callback_data=CallbackBuilder.create(ns, "add_notes", short_token))
    channels = InlineKeyboardButton("📢 اختيار القنوات", callback_data=CallbackBuilder.create(ns, "choose_channels", short_token))
    label = "✅ حفظ الحالة الورقية" if paper_only else "✅ اعتماد ونشر"
    actions = [] if no_channels and not paper_only else [[InlineKeyboardButton(label, callback_data=CallbackBuilder.create(ns, "publish", short_token))]]
    rows = [*actions]
    if no_channels and not paper_only:
        rows.append([InlineKeyboardButton("🔗 اربط قناة", callback_data=CallbackBuilder.create(ns, "link_channel", short_token)),
                     InlineKeyboardButton("💾 حفظ مسودة", callback_data=CallbackBuilder.create(ns, "save_draft", short_token))])
    rows.append([notes] if paper_only else [channels, notes])
    rows.append([InlineKeyboardButton("❌ إلغاء الإنشاء", callback_data=CallbackBuilder.create(ns, "cancel", short_token))])
    return InlineKeyboardMarkup(rows)

def build_channel_picker_keyboard(review_token: str, channels: Iterable[Any], selected_ids: Set[int], page: int = 1, per_page: int = 6) -> InlineKeyboardMarkup:
    """Builds the paginated channel selection keyboard using CallbackBuilder."""
    try:
        ch_list = list(channels)
        total = len(ch_list)
        total_pages = max(1, math.ceil(total / per_page))
        page = max(1, min(page, total_pages))
        
        start_idx, end_idx = (page - 1) * per_page, page * per_page
        page_items = ch_list[start_idx:end_idx]
        
        rows = []
        short_token = review_token[:12]
        ns = CallbackNamespace.PUBLICATION
        
        for ch in page_items:
            tg_chat_id = int(_get_attr(ch, 'telegram_channel_id', 0))
            if not tg_chat_id: 
                continue
            label = _get_attr(ch, 'title') or "قناة بلا عنوان"
            status = "✅" if tg_chat_id in selected_ids else ("⬜" if _get_attr(ch, 'is_active', False) else "⛔ غير مفعّلة للنشر —")
            callback_data = CallbackBuilder.create(ns, CallbackAction.TOGGLE, short_token, tg_chat_id, page)
            rows.append([InlineKeyboardButton(f"{status} {label}", callback_data=callback_data)])
        
        nav_buttons = []
        if page > 1: 
            nav_buttons.append(InlineKeyboardButton("⬅️", callback_data=CallbackBuilder.create(ns, "nav", short_token, page - 1)))
        if total_pages > 1: 
            nav_buttons.append(InlineKeyboardButton(f"{page}/{total_pages}", callback_data="noop"))
        if page < total_pages: 
            nav_buttons.append(InlineKeyboardButton("➡️", callback_data=CallbackBuilder.create(ns, "nav", short_token, page + 1)))
        
        if nav_buttons:
            rows.append(nav_buttons)
        
        # This button stages a fresh final review, not a publication. Count the full selection.
        listed_ids = set()
        for _c in ch_list:
            try:
                listed_ids.add(int(_get_attr(_c, 'telegram_channel_id', 0)))
            except (TypeError, ValueError) as _exc:
                logger.debug("picker: unlisted-id check skipped error_type=%s", type(_exc).__name__)
        selected_count = len(selected_ids)
        unlisted_count = sum(1 for _i in selected_ids if _i not in listed_ids)
        review_label = f"🔎 مراجعة المختارة ({selected_count})" + (f" ⚠️ {unlisted_count} غير مدرجة" if unlisted_count else "")
        rows.append([
            InlineKeyboardButton(review_label, callback_data=CallbackBuilder.create(ns, CallbackAction.CONFIRM, short_token)),
            InlineKeyboardButton("⬅️ العودة للمعاينة", callback_data=CallbackBuilder.create(ns, CallbackAction.BACK, short_token))
        ])
        return InlineKeyboardMarkup(rows)
    except Exception as e:
        logger.error("Error building channel picker: error_type=%s", type(e).__name__)
        return InlineKeyboardMarkup([[InlineKeyboardButton("❌ خطأ — العودة للمعاينة", callback_data=CallbackBuilder.create(CallbackNamespace.PUBLICATION, CallbackAction.BACK, review_token[:12]))]])

CHANNEL_RECORD_LABEL = "🛡️ سجل التوصية"
# Back-compat name: the record button reuses the existing analysis destination.
CHANNEL_ANALYSIS_LABEL = CHANNEL_RECORD_LABEL


def has_channel_record(keyboard: InlineKeyboardMarkup | None) -> bool:
    # Bound record link only; the owner-only analysis_rec_ button on an
    # unlinked legacy card is not a channel binding.
    return any(button.text == CHANNEL_RECORD_LABEL and bool(button.url)
               and 'analysis_rec_' not in button.url
               for row in getattr(keyboard, 'inline_keyboard', ()) for button in row)


has_channel_analysis = has_channel_record


def public_channel_keyboard(rec_id: int, bot_username: Optional[str], *, plan_delivery_id: int | None = None, scalar_delivery_id: int | None = None, analysis_only: bool = False, channel_id: int | None = None, message_id: int | None = None, record_ref: str | None = None) -> Optional[InlineKeyboardMarkup]:
    """2ك channel card buttons: follow + record only. No refresh button.

    ``analysis_only`` is retained for older callers; event replies carry no
    buttons at all and a closed card keeps both buttons, so it no longer
    changes the keyboard.
    """
    if not bot_username:
        return None
    if plan_delivery_id is not None:
        token = f"track_plan_{plan_delivery_id}"
    elif scalar_delivery_id is not None:
        token = f"track_post_{scalar_delivery_id}"
    else:
        token = f"track_{rec_id}"
    buttons = [InlineKeyboardButton(
        "👁️ متابعة التوصية", url=f"https://t.me/{bot_username}?start={token}")]
    delivery = plan_delivery_id if plan_delivery_id is not None else scalar_delivery_id
    family = 'plan' if plan_delivery_id is not None else 'post'
    # «سجل التوصية» stays on the working bot destination, which authorizes
    # owner or verified channel member. The layered Web record now
    # requires the same authorized access with private-channel scope, but
    # a working function is never ended before its replacement is proven
    # live on that path; only then may this button switch to the Web.
    if type(delivery) is int and 0 < delivery < 10**18:
        record_url = f"https://t.me/{bot_username}?start=analysis_{family}_{delivery}"
    else:
        # Unlinked legacy card: record token carries this card's channel
        # (and post when known); Core authorizes owner or channel member.
        suffix = f"_c{abs(channel_id)}" if type(channel_id) is int and channel_id < 0 else ""
        if suffix and type(message_id) is int and message_id > 0:
            suffix += f"_{message_id}"
        record_url = f"https://t.me/{bot_username}?start=analysis_rec_{rec_id}{suffix}"
    buttons.append(InlineKeyboardButton(CHANNEL_RECORD_LABEL, url=record_url))
    return InlineKeyboardMarkup([buttons])


def build_subscription_keyboard(channel_link: Optional[str]) -> Optional[InlineKeyboardMarkup]:
    if channel_link: 
        return InlineKeyboardMarkup([[InlineKeyboardButton("➡️ Join Channel", url=channel_link)]])
    return None


def build_close_options_keyboard(rec_id: int) -> InlineKeyboardMarkup:
    ns = CallbackNamespace.RECOMMENDATION
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📉 إغلاق بسعر السوق", callback_data=CallbackBuilder.create(ns, "close_market", rec_id))],
        [InlineKeyboardButton("✍️ إغلاق بسعر أكتبه", callback_data=CallbackBuilder.create(ns, "close_manual", rec_id))],
        # (Back button added by caller)
    ])

def build_trade_data_edit_keyboard(rec_id: int) -> InlineKeyboardMarkup:
    ns = CallbackNamespace.RECOMMENDATION
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💰 تعديل سعر الدخول", callback_data=CallbackBuilder.create(ns, "edit_entry", rec_id))],
        [InlineKeyboardButton("🛑 تعديل وقف الخسارة", callback_data=CallbackBuilder.create(ns, "edit_sl", rec_id))],
        [InlineKeyboardButton("🎯 تعديل الأهداف", callback_data=CallbackBuilder.create(ns, "edit_tp", rec_id))],
        [InlineKeyboardButton("📝 تعديل الملاحظات", callback_data=CallbackBuilder.create(ns, "edit_notes", rec_id))],
        # (Back button added by caller)
    ])

def build_exit_management_keyboard(rec: RecommendationEntity) -> InlineKeyboardMarkup:
    """Builds the exit strategy management panel using CallbackBuilder."""
    rec_id = _get_attr(rec, 'id')
    is_strategy_active = _get_attr(rec, 'profit_stop_active', False)
    ns = CallbackNamespace.EXIT_STRATEGY

    keyboard = [
        [InlineKeyboardButton("⚖️ نقل الوقف إلى التعادل", callback_data=CallbackBuilder.create(ns, "move_to_be", rec_id))],
        [InlineKeyboardButton("🔒 وقف ربح ثابت", callback_data=CallbackBuilder.create(ns, "set_fixed", rec_id))],
        [InlineKeyboardButton("📈 وقف متحرك", callback_data=CallbackBuilder.create(ns, "set_trailing", rec_id))],
    ]
    if is_strategy_active:
        keyboard.append([InlineKeyboardButton("❌ إلغاء الاستراتيجية الحالية", callback_data=CallbackBuilder.create(ns, "cancel", rec_id))])
    
    # (Back button added by caller)
    return InlineKeyboardMarkup(keyboard)

def build_partial_close_keyboard(rec_id: int) -> InlineKeyboardMarkup:
    """Builds the partial close keyboard using CallbackBuilder."""
    ns = CallbackNamespace.RECOMMENDATION
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💰 إغلاق 25%", callback_data=CallbackBuilder.create(ns, CallbackAction.PARTIAL, rec_id, "25"))],
        [InlineKeyboardButton("💰 إغلاق 50%", callback_data=CallbackBuilder.create(ns, CallbackAction.PARTIAL, rec_id, "50"))],
        [InlineKeyboardButton("✍️ نسبة أكتبها", callback_data=CallbackBuilder.create(ns, "partial_close_custom", rec_id))],
        # (Back button added by caller)
    ])
# --- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/interfaces/telegram/keyboards.py ---

def _reminder_item(item):
    if isinstance(item, (tuple, list)):
        return item[0], str(item[1])
    return item, "العنصر"


def _reminder_items(ids):
    """One id, one (id, label) pair, or a list of either -> list of items.

    A bare (id, label) tuple must not be iterated as two items, or the label
    would leak into callback_data as a transport key.
    """
    if isinstance(ids, int):
        return [ids]
    if isinstance(ids, tuple) and len(ids) == 2 and isinstance(ids[0], int):
        return [ids]
    return list(ids)


def tracked_reminder_keyboard(trade_ids) -> InlineKeyboardMarkup:
    """Weekly tracked-items awareness notice (owner 86489571): exactly two actions per listed row — Cancel or
    Continue monitoring. Accepts one id or a list of ids (aggregated notice); one row per tracked item."""
    trade_ids = _reminder_items(trade_ids)
    rows = [[
        InlineKeyboardButton(f"🚫 إلغاء {label}", callback_data=f"tracked_reminder:cancel:{tid}"),
        InlineKeyboardButton(f"👁 متابعة {label}", callback_data=f"tracked_reminder:continue:{tid}"),
    ] for tid, label in (_reminder_item(i) for i in trade_ids)]
    return InlineKeyboardMarkup(rows)


def pending_reminder_keyboard(rec_ids) -> InlineKeyboardMarkup:
    """A6: exactly two actions per listed PENDING recommendation — Cancel or Continue monitoring.
    Accepts one id or a list of ids (aggregated notice); one row per recommendation."""
    rec_ids = _reminder_items(rec_ids)
    rows = [[
        InlineKeyboardButton(f"🚫 إلغاء {label}", callback_data=f"pending_reminder:cancel:{rid}"),
        InlineKeyboardButton(f"👁 متابعة {label}", callback_data=f"pending_reminder:continue:{rid}"),
    ] for rid, label in (_reminder_item(i) for i in rec_ids)]
    return InlineKeyboardMarkup(rows)
