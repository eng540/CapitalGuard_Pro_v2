# --- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/interfaces/telegram/ui_texts.py ---
# File: src/capitalguard/interfaces/telegram/ui_texts.py
# Version: v17.1.0-CLEAN-CARD (Leverage & Redundancy Fix)
# ✅ CRITICAL FIXES:
#    1. LEVERAGE FIX: Removed default '20x'. Only shows if explicitly set in notes (e.g., "Lev: 50x").
#    2. CLEAN LAYOUT: Removed redundant price/symbol info to save space.
#    3. BETTER UX: Improved Risk/Reward display formatting.

from __future__ import annotations
import logging
import html
import re
from typing import Optional, Dict, Any
from decimal import Decimal, ROUND_HALF_EVEN
from datetime import datetime, timezone

# --- ✅ FIXED: Added Missing Telegram Imports ---
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

# --- Internal Imports ---
from capitalguard.domain.entities import Recommendation, RecommendationStatus
from capitalguard.domain.entry_plan import EntryPlan
from capitalguard.application.services.telegram_market_entry import MANUAL, REVIEW_KEY, VENUE, TelegramMarketReview, positive_price
from capitalguard.interfaces.telegram.helpers import _get_attr, _to_decimal
from capitalguard.domain.financial_metrics import price_return_pct, effective_entry
from capitalguard.infrastructure.market.card_quotes import CARD_QUOTE_MAX_AGE, CardObservedQuote
from capitalguard.infrastructure.market.market_venue import FUTURES, SPOT, canonical_market
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

log = logging.getLogger(__name__)

# --- Configuration ---
WEBAPP_SHORT_NAME = "terminal"

# --- Helpers ---
def _get_webapp_link(rec_id: int, bot_username: str) -> str:
    try:
        safe_username = bot_username.replace("@", "") if bot_username else "CapitalGuardBot"
        return f"https://t.me/{safe_username}/{WEBAPP_SHORT_NAME}?startapp={rec_id}"
    except: return "https://t.me/CapitalGuardBot"

def _format_pnl_display(pnl: Optional[float]) -> str:
    if pnl is None: return "⚪ غير متاح"
    if pnl > 0: return f"💚 +{pnl:.2f}%"
    if pnl < 0: return f"🔻 {pnl:.2f}%"
    return "⚪ 0.00%"

_PRICE_STORED_PLACES = Decimal("0.00000001")  # prices are stored as Numeric(20, 8)

def _format_price_clean(price) -> str:
    """Plain-decimal price for cards. Shows every stored digit (up to 8 decimals) and never more, so two
    different stored prices (entry vs stop, TP vs TP) cannot render identically. Keeps the familiar minimum
    decimals (2 from 1000 up, 3 from 1, else 5), thousands separators from 1000 up, and never uses scientific
    notation. Unusable input is returned as text, never raised."""
    try:
        if isinstance(price, float):
            price = repr(price)
        d = Decimal(str(price).strip())
        if not d.is_finite():
            return str(price)
        q = d.quantize(_PRICE_STORED_PLACES, rounding=ROUND_HALF_EVEN)
        mag = abs(q)
        min_places = 2 if mag >= 1000 else 3 if mag >= 1 else 5
        text = format(mag, ",f" if mag >= 1000 else "f")
        whole, _, frac = text.partition(".")
        frac = frac.rstrip("0").ljust(min_places, "0")
        return ("-" if q < 0 else "") + whole + "." + frac
    except Exception:
        return str(price)

# ✅ FIX: Removed default '20x'. Returns empty string if not found.
def _h(value) -> str:
    """HTML-escape (quotes included) any interpolated text for parse_mode=HTML cards."""
    return html.escape(str(value if value is not None else ""), quote=True)


def _extract_leverage_str(notes: str) -> str:
    if not notes: return ""
    match = re.search(r'Lev:?\s*(\d+x?)', notes, re.IGNORECASE)
    if match:
        return f" • <b>{match.group(1)}</b>"
    from capitalguard.interfaces.telegram.leverage_text import extract_leverage
    found = extract_leverage(notes)
    return f" • <b>{found}</b>" if found else ""

def _header_leverage_str(rec: Any) -> str:
    """The stored leverage_x field is the single source of truth for the card header.
    The notes-text reading stays only as a legacy fallback for records that predate the field."""
    stored = getattr(rec, 'leverage_x', None)
    if isinstance(stored, int) and not isinstance(stored, bool) and stored > 0:
        return f" • <b>{stored}x</b>"
    return _extract_leverage_str(getattr(rec, 'notes', '') or '')

def _margin_return_line(rec: Any) -> str:
    """Closed-card extra line: when a leverage is stored, the labeled margin return shows beside the
    canonical (unlevered) price return. Every number keeps its basis label; stats are untouched."""
    try:
        stored = getattr(rec, 'leverage_x', None)
        if not isinstance(stored, int) or isinstance(stored, bool) or not (1 <= stored <= 125):
            return ""
        exit_price = _get_attr(rec, 'exit_price', None)
        if exit_price is None:
            return ""
        entry = _to_decimal(effective_entry(rec) or 0)
        side = _get_attr(rec, 'side', 'LONG')
        if not entry or entry <= 0:
            return ""
        from capitalguard.application.services.position_returns import exits_from_events, recorded_recommendation_result
        from capitalguard.application.services.result_views import margin_view
        events = getattr(rec, 'events', None) or []
        native, weighted = recorded_recommendation_result(rec)
        if native:
            if weighted is None:
                return ""
            margin_pct = weighted * Decimal(stored)
        else:
            margin_pct = _legacy_recommendation_margin(events, entry, side, exit_price, stored, exits_from_events, margin_view)
        if margin_pct is None:
            return ""
        # A margined position cannot lose beyond its margin: liquidation hits near -100%, so the
        # display never goes below it and says why when the raw leveraged figure would have.
        liquidated = margin_pct < Decimal('-100')
        shown = Decimal('-100') if liquidated else margin_pct
        liquidation_note = " (تصفية محتملة)" if liquidated else ""
        return (f"\nعلى الهامش ({stored}x، قبل الرسوم والتمويل): <b>{float(shown):+.2f}%</b>{liquidation_note}"
                f" · <i>العائد الرسمي أعلاه سعري بلا رافعة</i>")
    except Exception as _exc:
        _log_swallowed(log, "ui_texts:_margin_return_line", _exc, level=logging.DEBUG)
        return ""


def _legacy_recommendation_margin(events, entry, side, exit_price, stored, exits_from_events, margin_view):
    closed_pct = Decimal('0')
    for event in events:
        event_data = getattr(event, 'event_data', None) or {}
        if "PARTIAL" in str(getattr(event, 'event_type', '')):
            pct = event_data.get('amount', 0) or event_data.get('closed_percent', 0)
            if pct:
                closed_pct += _to_decimal(pct)
    remaining = max(Decimal('0'), Decimal('100') - closed_pct)
    if remaining <= 0:
        return None
    view = margin_view(entry, side, exits_from_events(events, exit_price, remaining), stored)
    return view.get("margin_return_pct_before_costs")


def _record_identity(rec: Any) -> tuple[str, str]:
    """Return a source badge plus scoped and global identifiers when available."""
    record_id = getattr(rec, "record_id", None) or getattr(rec, "id", 0)
    public_ref = getattr(rec, "public_ref", None)
    display_ref = getattr(rec, "display_ref", None)
    source_type = str(getattr(rec, "source_type", "ANALYST_RECOMMENDATION") or "ANALYST_RECOMMENDATION")
    if source_type == "DIRECT_INPUT":
        label = "📝 <b>Trader Log</b>"
        legacy = f"UserTrade #{record_id}"
    elif source_type == "TRACKED_RECOMMENDATION":
        label = "📡 <b>Tracked Signal</b>"
        legacy = f"UserTrade #{record_id}"
    else:
        label = "🧠 <b>Analyst Recommendation</b>"
        legacy = f"Recommendation #{record_id}"
    identity = display_ref or legacy
    if public_ref:
        identity = f"{identity} · {public_ref}"
    return label, f"🆔 <b>{_h(identity)}</b>"

def _get_target_icon(target_index: int, hit_targets: set, total_targets: int) -> str:
    if target_index in hit_targets: return "✅"
    next_unhit = None
    for i in range(1, total_targets + 1):
        if i not in hit_targets:
            next_unhit = i
            break
    return "🎯" if target_index == next_unhit else "⏳"

def _calculate_duration(rec: Recommendation) -> str:
    try:
        if not rec.created_at or not rec.closed_at: return ""
        diff = rec.closed_at - rec.created_at
        
        days = diff.days
        hours = diff.seconds // 3600
        minutes = (diff.seconds % 3600) // 60
        
        if days > 0: return f"({days}d {hours}h)"
        if hours > 0: return f"({hours}h {minutes}m)"
        return f"({minutes}m)"
    except: return ""

# --- CORE: Live Price Integration ---
async def get_live_price(symbol: str, market: str = "Futures") -> Optional[float]:
    # Single-venue read: a venue's price key is served only for that venue.
    # No cross-market fallback — Spot and Futures are different instruments.
    try:
        from capitalguard.infrastructure.core_engine import core_cache
        cache_key = f"price:{market.upper()}:{symbol}"
        price = await core_cache.get(cache_key)
        return float(price) if price else None
    except Exception: return None


def _available_card_quote(rec, symbol: str, quote: CardObservedQuote | None) -> CardObservedQuote | None:
    market = canonical_market(getattr(rec, 'market', None))
    if (not isinstance(quote, CardObservedQuote) or market not in (SPOT, FUTURES)
            or quote.market != market or quote.symbol != symbol or quote.source not in ('BINANCE_WS', 'BINANCE_REST')
            or not isinstance(quote.observed_at, datetime) or quote.observed_at.utcoffset() is None):
        return None
    age_seconds = (datetime.now(timezone.utc) - quote.observed_at).total_seconds()
    price = _to_decimal(quote.price)
    return quote if 0 <= age_seconds < CARD_QUOTE_MAX_AGE and price is not None and price > 0 else None  # existing price-display cache's 10s TTL


def _available_card_price(rec, symbol: str, quote: CardObservedQuote | None) -> Decimal | None:
    quote = _available_card_quote(rec, symbol, quote)
    return _to_decimal(quote.price) if quote is not None else None


def _live_price_observed_stamp(rec, *, arabic: bool = False) -> str:
    """Suffix naming the displayed price's own observation time. A rendered card outlives its
    quote's 10s freshness window, so the time is what tells the reader the price is a snapshot,
    never a live value; a missing or zone-less time adds nothing rather than guessing one."""
    observed_at = getattr(rec, 'live_price_observed_at', None)
    if not isinstance(observed_at, datetime) or observed_at.utcoffset() is None:
        return ''
    stamp = observed_at.astimezone(timezone.utc).strftime('%H:%M:%S UTC')
    return f' · رُصد {stamp}' if arabic else f' · observed {stamp}'


# --- CORE: Real PnL Calculator ---
def calculate_real_pnl(rec: Recommendation) -> Dict[str, Any]:
    try:
        from capitalguard.application.services.position_returns import recorded_recommendation_result

        native, weighted = recorded_recommendation_result(rec)
        if native:
            return {'total_pnl': None if weighted is None else round(float(weighted), 2),
                    'realized_pnl': None if weighted is None else round(float(weighted), 2),
                    'closed_percentage': 100.0 if weighted is not None else None, 'weighted_exit_price': None}
        entry = _to_decimal(effective_entry(rec) or 0)
        side = _get_attr(rec.side, 'value', 'LONG')
        status = _get_attr(rec, 'status')
        status_value = getattr(status, 'value', status)
        
        partial_closes = []
        total_closed_pct = 0.0
        unavailable = False  # a needed price was unusable: the result is shown as not available, never as 0
        
        if rec.events:
            for event in rec.events:
                event_type = getattr(event, 'event_type', '')
                event_data = getattr(event, 'event_data', {}) or {}
                if "PARTIAL" in str(event_type):
                    close_price = event_data.get('price')
                    close_pct = event_data.get('amount', 0) or event_data.get('closed_percent', 0)
                    if close_pct > 0 and not close_price:
                        unavailable = True   # a partial close with a missing or zero price is never skipped silently
                        continue
                    if close_price and close_pct > 0:
                        profit_dec = price_return_pct(entry, Decimal(str(close_price)), side, strict=True)
                        if profit_dec is None:
                            unavailable = True
                            continue
                        profit = float(profit_dec)
                        partial_closes.append({'profit': profit, 'percentage': float(close_pct), 'price': float(close_price)})
                        total_closed_pct += float(close_pct)
        
        realized_pnl = sum(c['profit'] * c['percentage'] / 100 for c in partial_closes)
        is_closed = str(status_value) == RecommendationStatus.CLOSED.value
        weighted_exit_price = None
        final_pnl = realized_pnl
        
        if is_closed:
            stored_pnl = _get_attr(rec, 'final_pnl_percentage', None)
            exit_price = _to_decimal(_get_attr(rec, 'exit_price', 0))
            remaining_pct = 100.0 - total_closed_pct
            if stored_pnl is not None and not partial_closes:
                # UserTrade carries the authoritative PnL calculated at close.
                final_pnl = float(stored_pnl)
            elif remaining_pct > 0.1:
                remaining_dec = price_return_pct(entry, exit_price, side, strict=True)
                if remaining_dec is None:
                    unavailable = True
                else:
                    final_pnl += (float(remaining_dec) * remaining_pct / 100)
            
            if partial_closes:
                weighted_sum = sum(c['price'] * c['percentage'] for c in partial_closes)
                if remaining_pct > 0.1: weighted_sum += float(exit_price) * remaining_pct
                weighted_exit_price = weighted_sum / 100
            else:
                weighted_exit_price = float(exit_price)
        
        return {
            'total_pnl': None if unavailable else round(final_pnl, 2),
            'realized_pnl': round(realized_pnl, 2),
            'closed_percentage': round(total_closed_pct, 2),
            'weighted_exit_price': weighted_exit_price
        }
    except Exception:
        return {'total_pnl': None, 'realized_pnl': None, 'closed_percentage': 0.0, 'weighted_exit_price': None}

# --- UI Constants ---
ICON_LONG = "🟢 LONG"
ICON_SHORT = "🔴 SHORT"

# --- PRO Card Builders ---
def _build_header(rec: Recommendation, bot_username: str) -> str:
    try:
        symbol = _get_attr(rec.asset, 'value', 'SYMBOL')
        side = _get_attr(rec.side, 'value', 'LONG')
        status = _get_attr(rec, 'status')
        
        # Leverage: the stored field is the source of truth; notes parsing is the legacy fallback only.
        lev_str = _header_leverage_str(rec)
        
        link = _get_webapp_link(getattr(rec, 'id', 0), bot_username)
        
        # Header Line 1: #SYMBOL • SIDE • LEVERAGE
        # Example: #BTCUSDT • LONG • 20x
        side_icon = "🟢" if side == "LONG" else "🔴"
        label = f'<b>#{_h(symbol)}</b>'
        if not _has_plan_terms(rec):
            label = f"<a href='{_h(link)}'>{label}</a>"
        header_line = f"{side_icon} {label} • {_h(side)}{lev_str}"
        
        return header_line
    except Exception:
        return "📊 <b>SIGNAL</b>"

def _has_plan_terms(rec: Recommendation) -> bool:
    return (getattr(rec, 'native_order_kind', None) == 'PLAN'
            or getattr(rec, 'entry_plan_terms', None) is not None)


def _read_card_entry_plan(rec: Recommendation) -> EntryPlan | None:
    terms = getattr(rec, 'entry_plan_terms', None)
    if getattr(rec, 'native_order_kind', None) != 'PLAN' or not isinstance(terms, dict):
        return None
    try:
        return EntryPlan.from_terms(terms['legs'], terms['close_interval_ms'], terms['close_inclusive'])
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return None


def _plan_decimal_text(value: Decimal) -> str:
    # Render the written decimal, not a derived entry price or a rounded order.
    raw = format(value, 'f') if -18 <= value.as_tuple().exponent <= 18 else str(value)
    return raw.rstrip('0').rstrip('.') if '.' in raw and 'E' not in raw else raw


def _build_plan_strategy_block(rec: Recommendation, plan: EntryPlan | None) -> str:
    if plan is None:
        return '🚪 <b>تفاصيل خطة الدخول غير متاحة</b>'
    lines = ['🚪 <b>الدخول المخطّط</b>']
    for i, leg in enumerate(plan.legs, 1):
        price = f'<code>{_plan_decimal_text(leg.price)}</code>'
        if leg.price_to is not None:
            price += f' إلى <code>{_plan_decimal_text(leg.price_to)}</code>'
        kind = 'مرجع سوقي' if leg.kind == 'CMP' else 'حدّي'
        lines.append(f'{i}. {kind}: {price} · <code>{_plan_decimal_text(leg.share)}%</code>')
    stop = _to_decimal(_get_attr(rec, 'stop_loss', None))
    side = _get_attr(rec, 'side', None)
    side = getattr(side, 'value', side)
    if not stop.is_finite() or stop <= 0 or side not in ('LONG', 'SHORT'):
        lines.append('🛑 شرط الوقف: غير متاح')
        return '\n'.join(lines)
    inclusive = plan.close_interval_ms is None or plan.close_inclusive
    relation = ('عند أو دون' if inclusive else 'دون') if side == 'LONG' else (
        'عند أو فوق' if inclusive else 'فوق')
    if plan.close_interval_ms is None:
        condition = 'السعر'
    else:
        interval = plan.close_interval_ms // 60000
        period = f'{interval} دقيقة'
        condition = f'إغلاق شمعة نهائية ({period})'
    lines.append(f'🛑 الوقف: {condition} {relation} <code>{_plan_decimal_text(stop)}</code>')
    return '\n'.join(lines)


def _recorded_plan_basis_line(rec) -> str:
    revision = getattr(rec, 'native_acceptance_revision', None)
    events = getattr(rec, 'events', None) or ()
    verified = []
    for event in events:
        data = getattr(event, 'event_data', None)
        if (not isinstance(revision, str) or not isinstance(data, dict) or data.get('mode') != 'NATIVE_PLAN'
                or data.get('revision') != revision or not isinstance(data.get('plan_effect'), dict)):
            continue
        try:
            position = data['plan_effect']['position']
            basis, funded = Decimal(data['entry_basis']), Decimal(data['funded_share'])
            if (type(position) is int and position >= 0 and basis.is_finite() and basis > 0
                    and funded.is_finite() and 0 < funded <= 100):
                verified.append((position, basis, funded))
        except (ArithmeticError, TypeError, KeyError, ValueError) as exc:
            _log_swallowed(log, 'ui_texts:plan_basis_data', exc, level=logging.DEBUG)
            continue
    if verified:
        newest_position = max(item[0] for item in verified)
        candidates = {(basis, funded) for position, basis, funded in verified if position == newest_position}
        if len(candidates) == 1:
            basis, funded = next(iter(candidates))
            return f'\nأساس الدخول المثبت: <code>{_plan_decimal_text(basis)}</code> · الحصة المثبتة <code>{_plan_decimal_text(funded)}%</code>'
    return ''


# Terminations before any entry: no activation, no exit, no result ever happened. The card must say
# so instead of "TRADE CLOSED" with an unavailable result. Mirrors the list icon (keyboards.py:194)
# and the analyst-ledger termination set (analyst_discovery_service.py:115).
_PRE_ENTRY_TERMINAL_EVENTS = frozenset({'PENDING_CANCELLED', 'INVALIDATED', 'REVERSED_BEFORE_ENTRY'})

def _terminal_event_sort_key(event):
    ts = _get_attr(event, 'event_timestamp')
    if isinstance(ts, datetime):
        # Recorded timestamps are UTC; normalize an aware value before the naive comparison.
        ts = ts.astimezone(timezone.utc).replace(tzinfo=None) if ts.tzinfo is not None else ts
    else:
        ts = datetime.min
    return (ts, _get_attr(event, 'id') or 0)


_TERMS_EDIT_EVENTS = frozenset({'TP_UPDATED', 'SOURCE_TARGETS_UPDATED'})

def _target_price(target):
    raw = target.get('price') if isinstance(target, dict) else getattr(target, 'price', None)
    raw = getattr(raw, 'value', raw)  # unwrap a domain Price value object
    return _to_decimal(raw, default=None)


def _exact_text_price(raw):
    """Exact Decimal of a TEXT price (the personal writer's str(price), the native writer's
    str(contract_price)). A float payload is a lossy serialization and proves nothing: never
    approximated."""
    if isinstance(raw, bool) or not isinstance(raw, (str, Decimal)):
        return None
    return _to_decimal(raw, default=None)


# Actual immutable revision evidence on the mutable Recommendation route
# (recommendation_audit_evidence.py, written by the lifecycle owner under the row lock):
# RECOMMENDATION_AUDIT_ELIGIBLE (revision 1) and RECOMMENDATION_AUDIT_AMENDED (one per recorded
# change) carry the exact terms: every target price AND close_percent. The TP_UPDATED marker and
# the legacy TP*_HIT payload ({price: float, mode}) carry no revision and no share.
_REVISION_EVENTS = frozenset({'RECOMMENDATION_AUDIT_ELIGIBLE', 'RECOMMENDATION_AUDIT_AMENDED'})


def _same_terms(revision_targets, current_targets) -> bool:
    """The recorded revision terms must BE the current terms: every price and every share."""
    if not isinstance(revision_targets, (list, tuple)) or len(revision_targets) != len(current_targets):
        return False
    for recorded, current in zip(revision_targets, current_targets):
        rp, cp = _target_price(recorded), _target_price(current)
        raw_r = recorded.get('close_percent', 0) if isinstance(recorded, dict) else getattr(recorded, 'close_percent', 0)
        raw_c = current.get('close_percent', 0) if isinstance(current, dict) else getattr(current, 'close_percent', 0)
        rs, cs = _to_decimal(raw_r, default=None), _to_decimal(raw_c, default=None)
        if rp is None or cp is None or rs is None or cs is None or rp != cp or rs != cs:
            return False
    return True


def _legacy_float_hit_matches(event, term) -> bool:
    """The one demonstrated lossy producer: the Recommendation TP hit stores float(price)
    (lifecycle_service._stage_recommendation_target). Only a float payload gets the small relative
    tolerance; text is exact."""
    raw = (getattr(event, 'event_data', None) or {}).get('price')
    if term is None or raw is None or isinstance(raw, bool):
        return False
    hit = _to_decimal(raw, default=None)
    if hit is None:
        return False
    if isinstance(raw, float):
        return abs(hit - term) <= max(Decimal('0.00000001'), abs(term) * Decimal('0.000000000001'))
    return hit == term


def _event_ts(event):
    ts = _get_attr(event, 'event_timestamp')
    return ts.astimezone(timezone.utc) if isinstance(ts, datetime) and ts.tzinfo is not None else None


_TERMINAL_EVENTS = frozenset(('SL_HIT', 'MANUAL_CLOSE', 'SOURCE_CLOSED', 'RETRO_SETTLED', 'FINAL_CLOSE'))


def _native_scalar(rec) -> bool:
    kind = getattr(rec, 'native_order_kind', None)
    return bool(kind) and kind != 'PLAN' and bool(getattr(rec, 'native_acceptance_revision', None))


def _hit_proves_target(rec, event, target, native: bool) -> bool:
    """Whether one recorded TP hit is a documented, source-bound hit of this exact target price.
    Native scalar writer: mode NATIVE_*, the recorded acceptance revision and the exact
    contract_price text. Unlinked personal writer: the exact str(price). Ordinary legacy
    Recommendation hits carry only a float trigger price, no revision and no share: never proof."""
    data = getattr(event, 'event_data', None) or {}
    term = _target_price(target)
    if term is None:
        return False
    if native:
        mode = str(data.get('mode') or '')
        return (mode.startswith('NATIVE_') and mode != 'NATIVE_PLAN'
                and data.get('revision') == getattr(rec, 'native_acceptance_revision', None)
                and _exact_text_price(data.get('contract_price')) == term)
    return _exact_text_price(data.get('price')) == term


def _close_reason_of(rec) -> str | None:
    """The recorded reason the trade ended: from the LAST terminal event (SL_HIT / FINAL_CLOSE) in
    actual recorded order only. Partial target hits are never a close reason; 'all targets' is said
    only with recorded completion evidence in the FINAL_CLOSE payload; anything undocumented stays
    undeclared (None) - never guessed from priority or substrings.

    Corroboration for the all-targets claim is evaluated as of the terminal event, never including
    later evidence, and only when the recorded order is reliable (every event dated). Mutable
    linked/ordinary Recommendation routes claim it ONLY on actual immutable revision evidence: the
    newest recorded audit revision's exact terms must be the current terms and every current target
    needs a price-bound hit recorded after that revision and no later than the terminal. Unlinked
    personal terms are immutable (no writer edits them), so every current target needs its own
    exactly-bound documented hit. Anything short of that keeps the measured value and withholds
    the claim."""
    targets = getattr(rec, 'targets', None)
    t_list = list(targets.values if hasattr(targets, 'values') else (targets or []))
    final_index = len(t_list)
    events = sorted((getattr(rec, 'events', None) or ()), key=_terminal_event_sort_key)
    reason = None
    saw_terminal = False
    hits: dict[int, object] = {}
    frozen_hits: dict[int, object] = {}  # corroboration as of the first terminal, never after it
    frozen = False
    last_edit_key = None
    terminals: list = []
    last_revision = None  # (event, recorded terms targets) of the newest audit revision
    for event in events:
        etype = str(_get_attr(event, 'event_type') or '').upper()
        if etype in _TERMS_EDIT_EVENTS and frozen:
            continue  # evidence after the first terminal never contributes
        if etype in _TERMS_EDIT_EVENTS:
            last_edit_key = _terminal_event_sort_key(event)  # terms mutated: earlier hits prove nothing
            hits = {}
            continue
        if etype in _REVISION_EVENTS and not frozen:
            last_revision = (event, ((getattr(event, 'event_data', None) or {}).get('terms') or {}).get('targets'))
            continue
        tp_match = re.fullmatch(r'TP(\d+)_HIT', etype)
        if tp_match and final_index:
            idx = int(tp_match.group(1))
            if 1 <= idx <= final_index:
                hits[idx] = event  # price binding happens against the chosen terms source below
        if etype == 'SL_HIT':
            saw_terminal = True
            reason = 'STOP'
        elif etype == 'MANUAL_CLOSE':
            saw_terminal = True
            reason = 'MANUAL'  # the personal writer's own terminal event (lifecycle_service.py:2980)
        elif etype in ('SOURCE_CLOSED', 'RETRO_SETTLED'):
            saw_terminal = True
            reason = None  # documented terminals with no approved display reason: undeclared, never guessed
        elif etype == 'FINAL_CLOSE':
            saw_terminal = True
            data = getattr(event, 'event_data', None) or {}
            recorded = str(data.get('reason') or '').upper()
            mode = str(data.get('mode') or '').upper()
            # The producer's reason is caller-supplied: 'all targets' stands only when the record
            # itself shows the final target was hit; otherwise the claim is not made.
            # Actual producers record the final-target close as AUTO_FINAL (lifecycle_service:
            # TP path, native plan path, replay path). AUTO_FINAL alone is never proof: the
            # record's own final-target hit is required either way.
            # Owner 155273494: the recorded reason outranks the stored mode ALWAYS. Only the
            # explicit manual family renders 'manual'; a documented automatic reason never renders
            # manual whatever the mode (the is_system gate at lifecycle_service.py:776 predates
            # AUTO_FINAL/PROFIT_STOP_HIT/TIME_BASED_CLOSE and persists them with mode MANUAL);
            # a MANUAL mode without a recorded reason claims nothing. No guessing.
            if recorded in ('TP_HIT', 'AUTO_CLOSE_FINAL_TP', 'AUTO_FINAL'):
                reason = 'TARGETS'  # candidate: gated on the proof below, never the payload alone
            elif recorded == 'SL_HIT':
                reason = 'STOP'
            elif recorded in ('MANUAL_CLOSE', 'MANUAL', 'MANUAL_PRICE', 'CLOSE'):
                reason = 'MANUAL'
            else:
                # automatic without an approved display name (PARTIAL_FINAL / PROFIT_STOP_HIT /
                # TIME_BASED_CLOSE), unknown reasons, and bare modes: nothing declared
                reason = None
        if etype in _TERMINAL_EVENTS:
            terminals.append(event)
        if etype in _TERMINAL_EVENTS and not frozen:
            frozen_hits = dict(hits)  # the FIRST documented terminal freezes the evidence; nothing after contributes
            frozen = True
    proof_hits = frozen_hits if frozen else hits
    personal_family = (getattr(rec, 'record_family', None) == 'USER_TRADE'
                       or hasattr(rec, 'close_price') or hasattr(rec, 'final_pnl_percentage'))
    linked = getattr(rec, 'source_recommendation_id', None) is not None
    native = (not personal_family) and _native_scalar(rec)
    targets_proven = False
    first_terminal = terminals[0] if terminals else None
    # Completion is proven only on the routes whose writer records a source-bound hit:
    #  - unlinked personal (immutable terms): exact str(price) hits;
    #  - native scalar: recorded revision + exact contract_price hits;
    #  - linked copies and ordinary legacy Recommendations (mutable terms; the hit carries no
    #    revision and no share): never - the measured value and known reason still show.
    # Order must be reliable: every relevant event dated (aware), each proving hit strictly before
    # the first terminal (a same-instant tie is accepted only for the native writer, which stages
    # hit and close in one transaction and records the hit first, by id), one terminal at most.
    audited = (not personal_family and not native and last_revision is not None
               and _same_terms(last_revision[1], t_list))
    provable = (personal_family and not linked) or native
    if final_index and (provable or audited) and (last_edit_key is None or audited) and len(terminals) <= 1:
        revision_ts = _event_ts(last_revision[0]) if audited else None
        relevant = [e for e in events if re.fullmatch(r'TP\d+_HIT', str(_get_attr(e, 'event_type') or '').upper())
                    or str(_get_attr(e, 'event_type') or '').upper() in _TERMINAL_EVENTS | _TERMS_EDIT_EVENTS]
        if all(_event_ts(e) is not None for e in relevant) and (not audited or revision_ts is not None):
            def native_identity_ok(hit):
                """The native writer stages each exit with one detail dict (revision, venue
                sequence, venue_ts_ms, contract_price) shared by the TP hit and the terminal close.
                The terminal must be a native FINAL_CLOSE of this row's revision; the final-target
                hit must carry the SAME sequence, venue timestamp and contract price; earlier hits
                must carry an earlier-or-equal venue sequence."""
                t = getattr(first_terminal, 'event_data', None) or {}
                h = getattr(hit, 'event_data', None) or {}
                if (str(_get_attr(first_terminal, 'event_type') or '').upper() != 'FINAL_CLOSE'
                        or str(t.get('mode') or '') != str(h.get('mode') or '')
                        or t.get('revision') != getattr(rec, 'native_acceptance_revision', None)
                        or t.get('revision') != h.get('revision')):
                    return False
                ts_seq, hs_seq = t.get('sequence'), h.get('sequence')
                if not isinstance(ts_seq, int) or not isinstance(hs_seq, int) or isinstance(ts_seq, bool) or isinstance(hs_seq, bool):
                    return False
                if hit is proof_hits.get(final_index):
                    return (hs_seq == ts_seq and h.get('venue_ts_ms') == t.get('venue_ts_ms')
                            and _exact_text_price(h.get('contract_price')) == _exact_text_price(t.get('contract_price')))
                return hs_seq <= ts_seq

            def ordered_before_terminal(hit):
                if first_terminal is None:
                    return True
                if native:
                    return native_identity_ok(hit)  # identity, never timestamp or id order alone
                return _event_ts(hit) < _event_ts(first_terminal)
            def bound(idx):
                hit = proof_hits.get(idx)
                if hit is None:
                    return False
                if audited:  # audit revision EARLIER than the hit, exact terms == current terms
                    return (revision_ts is not None and _event_ts(hit) > revision_ts
                            and _legacy_float_hit_matches(hit, _target_price(t_list[idx - 1])))
                return _hit_proves_target(rec, hit, t_list[idx - 1], native)
            targets_proven = all(bound(i) and ordered_before_terminal(proof_hits[i])
                                 for i in range(1, final_index + 1))
    if reason == 'TARGETS' and not targets_proven:
        reason = None  # the completion claim needs the record's own proof, never the payload alone
    if reason is None and targets_proven and not saw_terminal and personal_family:
        status = str(getattr(getattr(rec, 'status', None), 'value', getattr(rec, 'status', '')) or '').upper()
        if status == 'CLOSED':
            # Personal final-target path evidence: that writer records the last TP*_HIT and closes
            # the trade with NO FINAL_CLOSE at all (process_user_trade_tp_hit_event). The claim
            # comes from the record alone - last-target hit + CLOSED - never an invented event.
            reason = 'TARGETS'
    return reason



def _terminated_before_entry(rec) -> bool:
    """True only when the record holds a pre-entry termination AND no activation/close evidence at
    all. An old or mixed row that also carries an activation, a final close or an approved exit
    price is a genuinely closed trade and keeps its evidence view - the label never hides it."""
    events = [str(_get_attr(e, 'event_type') or '').upper() for e in (getattr(rec, 'events', None) or ())]
    if not any(t in _PRE_ENTRY_TERMINAL_EVENTS for t in events):
        return False
    if 'ACTIVATED' in events or 'FINAL_CLOSE' in events:
        return False
    return not positive_price(_get_attr(rec, 'exit_price', None))


def _build_plan_status_dashboard(rec: Recommendation, plan: EntryPlan | None) -> str:
    status = _get_attr(rec, 'status')
    if getattr(rec, 'source_plan_monitor', False):
        from types import SimpleNamespace
        source = SimpleNamespace(status=getattr(rec, 'source_plan_status', None),
                                 events=getattr(rec, 'source_plan_events', None), native_order_kind='PLAN',
                                 native_acceptance_revision=getattr(rec, 'native_acceptance_revision', None),
                                 live_price=getattr(rec, 'live_price', None))
        return 'متابعة خطة المصدر · ليست صفقة مستقلة\n' + _build_plan_status_dashboard(source, plan)
    status_str = getattr(status, 'value', status)
    if status_str == 'PENDING':
        return '⏳ <b>بانتظار دليل الدخول</b>'
    if status_str == 'CLOSED' and _terminated_before_entry(rec):
        return '🚫 <b>أُلغيت قبل التفعيل</b>\nلا خروج ولا نتيجة'
    if status_str == 'CLOSED':
        from capitalguard.application.services.position_returns import recorded_recommendation_result

        native, weighted = recorded_recommendation_result(rec) if plan is not None else (False, None)
        wrapped = f'<code>\u2066{weighted:+.2f}%\u2069</code>' if native and weighted is not None else '⚪ غير متاح'
        return f'🏁 <b>أُغلقت</b>\nالعائد السعري الموزون: <b>{wrapped}</b>' + _recorded_plan_basis_line(rec)
    if status_str == 'ACTIVE':
        price = getattr(rec, 'live_price', None)
        observed = (f'<code>{_format_price_clean(price)}</code>' + _live_price_observed_stamp(rec, arabic=True)) if price else '⚪ غير متاح'
        return f'🚀 <b>حية</b>\nالسعر المرصود: {observed}' + _recorded_plan_basis_line(rec)
    return '⚪ <b>حالة الخطة غير متاحة</b>'


def _build_status_dashboard(rec: Recommendation, is_initial_publish: bool = False) -> str:
    try:
        status = _get_attr(rec, 'status')
        live_price = getattr(rec, "live_price", None)
        entry = _to_decimal(_get_attr(rec, 'entry', 0))
        status_str = str(status.value if hasattr(status, 'value') else status)
        
        if status_str == "PENDING":
            txt = f"⏳ <b>PENDING</b>\nEntry: <code>{_format_price_clean(entry)}</code>"
            if live_price and live_price != float(entry):
                dist = price_return_pct(entry, live_price, _get_attr(rec, 'side'), strict=True)
                if dist is not None:
                    txt += f" (Diff: {abs(float(dist)):.2f}%)"
            return txt
            
        if status_str == "CLOSED" and _terminated_before_entry(rec):
            return "🚫 <b>CANCELLED BEFORE ACTIVATION</b>\nNo entry or result was recorded."

        if status_str == "CLOSED":
            # PR B: the closed result comes from the single Core stored-result card model (A1 basis),
            # identical for the bot and the channel. Breakeven is a value; no result is never a 0.
            # PR B (owner 155073210 fix 1): the displayed value is the Core model's value alone, from
            # the record's own recorded result (native typed, weighted partial exits, or stored
            # legacy) - a stale stored value or a last-exit derivation never bypasses weighted exits.
            # calculate_real_pnl (interface arithmetic) never feeds this card.
            from capitalguard.application.services.result_card_service import (
                recommendation_recorded_result, stored_result_card_model)
            exit_px = _get_attr(rec, 'exit_price', None)
            if exit_px in (None, "", 0):
                exit_px = _get_attr(rec, 'close_price', None)  # UserTrade stores the close price, not exit_price
            recorded = recommendation_recorded_result(rec)
            model = stored_result_card_model(
                pnl_percentage=recorded["value"], pnl_basis=recorded["basis"],
                exit_price=exit_px,
                close_reason=_close_reason_of(rec), market=_get_attr(rec, 'market', None),
                entry=_get_attr(rec, 'entry', None) if recorded["derive_allowed"] else None,
                side=_get_attr(rec, 'side', None) if recorded["derive_allowed"] else None)
            exit_price = _to_decimal(exit_px)
            exit_text = f"<code>{_format_price_clean(exit_price)}</code>" if exit_price > 0 else "⚪ غير متاح"
            duration = _calculate_duration(rec)
            dur_str = f" | ⏱️ {duration}" if duration else ""
            if model["availability"] == "MEASURED":
                result_line = f"Result: <b>{_format_pnl_display(float(Decimal(model['value'])))}</b> (عائد سعري · {model['basis_ar']}"
                result_line += f" · {model['close_reason_ar']})" if model.get("close_reason_ar") else ")"
            else:
                result_line = f"Result: ⚪ {model['availability_ar']}"
                if model.get("close_reason_ar"):
                    result_line += f" · {model['close_reason_ar']}"  # the documented reason shows even without a result
            return (
                f"🏁 <b>TRADE CLOSED</b>\n"
                f"{result_line}{dur_str}\n"
                f"Exit: {exit_text}"
                f"{_margin_return_line(rec)}"
            )

        if is_initial_publish:
            return "⚡ <b>ACTIVE</b>" + ("\nPRICE OBSERVED" if live_price else "")
        
        if not live_price:
            # no live price: the entry is not a current price, so no result is shown (never a 0.00% that looks real)
            return "🚀 <b>LIVE</b>\nPrice: ⚪ غير متاح"
        current_price = live_price
        stored_entry = effective_entry(rec)
        numeric_entry = getattr(stored_entry, 'value', stored_entry)
        pnl_dec = price_return_pct(_to_decimal(numeric_entry), current_price, _get_attr(rec, 'side', 'LONG'), strict=True)
        pnl = None if pnl_dec is None else float(pnl_dec)
        
        # ✅ FIX: Simplified Live View
        return (
            f"🚀 <b>LIVE</b>\n"
            f"Price: <code>{_format_price_clean(current_price)}</code> ({_format_pnl_display(pnl)})"
            f"{_live_price_observed_stamp(rec)}"
        )
    except Exception:
        return "⚡ <b>ACTIVE</b>"

def _build_strategy_block(rec: Recommendation) -> str:
    try:
        entry = _format_price_clean(_get_attr(rec, 'entry', 0))
        sl = _format_price_clean(_get_attr(rec, 'stop_loss', 0))
        
        # Calculate Risk %
        e_val = _to_decimal(_get_attr(rec, 'entry', 0))
        s_val = _to_decimal(_get_attr(rec, 'stop_loss', 0))
        risk_pct = abs((e_val - s_val) / e_val * 100) if e_val > 0 else 0
        
        manual_entry = any(
            getattr(event, 'event_type', None) == 'CREATED_ACTIVE'
            and isinstance(data := getattr(event, 'event_data', None), dict)
            and data.get('entry_source') == MANUAL and data.get('mode') == 'MARKET'
            and positive_price(data.get('entry')) == e_val
            for event in getattr(rec, 'events', ()) or ()
        )
        entry_source = ' · يدوي' if manual_entry else ''
        return (
            f"🚪 Entry: <code>{entry}</code>{entry_source}\n"
            f"🛑 Stop : <code>{sl}</code> (Risk: -{risk_pct:.2f}%)"
        )
    except Exception:
        return ""

def _build_targets_block(rec: Recommendation, *, planned: bool = False) -> str:
    try:
        targets = _get_attr(rec, 'targets', [])
        t_list = targets.values if hasattr(targets, 'values') else []
        if not t_list: return ""
        
        hit_targets = set()
        if not planned and rec.events:
            for e in rec.events:
                 if "TP" in str(getattr(e, 'event_type', '')) and "HIT" in str(getattr(e, 'event_type', '')):
                    try: hit_targets.add(int(''.join(filter(str.isdigit, e.event_type))))
                    except ValueError as _exc: _log_swallowed(log, "ui_texts:266", _exc, level=logging.DEBUG)
        
        lines = ["🎯 <b>الأهداف المخططة</b>" if planned else "🎯 <b>الأهداف</b>"]
        for i, t in enumerate(t_list, 1):
            raw_price = t.get('price') if isinstance(t, dict) else _get_attr(t, 'price')
            price = _to_decimal(raw_price)
            icon = _get_target_icon(i, hit_targets, len(t_list))
            p_fmt = _format_price_clean(price) if price > 0 else "⚪ غير متاح"

            # Strikethrough if hit
            if i in hit_targets: p_fmt = f"<s>{p_fmt}</s>"

            raw_pct = t.get('close_percent') if isinstance(t, dict) else getattr(t, 'close_percent', None)
            close_pct = _to_decimal(raw_pct, default=Decimal('-1'))
            tag = ""
            if 0 <= close_pct <= 100:
                pct_label = format(close_pct, "f")
                if "." in pct_label:
                    pct_label = pct_label.rstrip("0").rstrip(".")
                tag = f" · الحصة {pct_label}%"
            
            if planned:
                p_fmt = f"<code>{_plan_decimal_text(price)}</code>" if price > 0 else "غير متاح"
                weight = f" · حصة <code>{_plan_decimal_text(close_pct)}%</code>" if 0 <= close_pct <= 100 else " · الحصة غير متاحة"
                lines.append(f"{i}. {p_fmt}{weight}")
            else:
                lines.append(f"{icon} TP{i}: {p_fmt}{tag}")
            
        return "\n".join(lines)
    except Exception: return ""

def _build_clean_timeline(rec: Recommendation) -> str:
    try:
        if not rec.events: return ""
        # Only show important events to keep card clean
        IMPORTANT = ["SL_HIT", "TP1_HIT", "TP2_HIT", "TP3_HIT", "TP4_HIT", "PARTIAL", "FINAL_CLOSE"]
        meaningful = [e for e in rec.events if getattr(e, 'event_type', '') in IMPORTANT]
        
        if not meaningful: return ""
        
        # Show last 3 events
        events = sorted(meaningful, key=lambda e: e.event_timestamp, reverse=True)[:3]
        
        lines = ["🕐 <b>Latest Updates:</b>"]
        for event in events:
            when = getattr(event, 'event_timestamp', None)
            if isinstance(when, datetime) and when.utcoffset() is not None:
                ts = when.astimezone(timezone.utc).strftime("%H:%M UTC")
            elif isinstance(when, datetime):
                ts = when.strftime("%H:%M (zone unavailable)")
            else:
                ts = "Time unavailable"
            e_type = getattr(event, 'event_type', '').replace("_", " ").title()
            event_data = getattr(event, 'event_data', {}) or {}
            mode = event_data.get('mode')
            mode_suffix = f" · {_h(mode)}" if mode else ""
            
            # Simplify event names
            if "Tp" in e_type: e_type = e_type.replace("Hit", "✅")
            elif "Sl" in e_type: e_type = "🛑 Stop Loss"
            elif "Partial" in e_type: e_type = "💰 Partial Exit"
            
            lines.append(f"▪️ `{ts}` {e_type}{mode_suffix}")
        return "\n".join(lines)
    except Exception: return ""

# --- MAIN BUILDER (Async) ---
class CardBuildError(Exception):
    """The trade card could not be built. The delivery path must publish nothing and fail visibly."""


async def build_trade_card_text(
    rec: Recommendation,
    bot_username: str,
    is_initial_publish: bool = False,
    raise_on_error: bool = False,
    *,
    observed_quote: CardObservedQuote | None = None,
) -> str:
    """Build the trade card. With raise_on_error=True (public delivery) a build failure raises CardBuildError
    instead of returning the SIGNAL ERROR placeholder, so an error card is never published."""
    try:
        symbol = _get_attr(rec.asset, 'value', 'SYMBOL')
        # Rendering never reads caches or a provider. A scalar price is not
        # proof of source, venue or age, and the entry is not a live quote.
        status = _get_attr(rec, 'status')
        live_quote = _available_card_quote(rec, symbol, observed_quote) if status != 'CLOSED' else None
        setattr(rec, 'live_price', _to_decimal(live_quote.price) if live_quote is not None else None)
        setattr(rec, 'live_price_observed_at', live_quote.observed_at if live_quote is not None else None)
        
        DIVIDER = "────────────────"
        parts = []
        
        # 1. Header (Symbol + Side + Leverage)
        parts.append(_build_header(rec, bot_username))
        source_badge, record_label = _record_identity(rec)
        parts.append(f"{source_badge}  •  {record_label}")
        if getattr(rec, "source_type", "") == "TRACKED_RECOMMENDATION":
            source_ref = getattr(rec, "source_public_ref", None)
            analyst_code = getattr(rec, "source_analyst_code", None) or "Analyst"
            channel_code = getattr(rec, "channel_code", None) or "Channel"
            if source_ref:
                parts.append(
                    f"🔗 <b>Source Recommendation:</b> <code>{_h(source_ref)}</code> · {_h(analyst_code)} · {_h(channel_code)}"
                )
        parts.append("")
        
        # 2. Dashboard (Live Price + PnL)
        uses_plan = _has_plan_terms(rec)
        plan = _read_card_entry_plan(rec) if uses_plan else None
        parts.append(_build_plan_status_dashboard(rec, plan) if uses_plan else _build_status_dashboard(rec, is_initial_publish))
        parts.append(DIVIDER)
        
        # 3. Strategy (Entry + SL + Risk)
        parts.append(_build_plan_strategy_block(rec, plan) if uses_plan else _build_strategy_block(rec))
        parts.append("")
        
        # 4. Targets
        parts.append(_build_targets_block(rec, planned=uses_plan))
        
        # 5. Notes (Cleaned)
        notes = getattr(rec, 'notes', '')
        if notes:
            # Remove technical notes like "Lev: 20x" from display notes
            clean_notes = re.sub(r'Lev:?\s*\d+x?\s*\|?', '', notes, flags=re.IGNORECASE).strip()
            if clean_notes:
                parts.append(DIVIDER)
                parts.append(f"📝 {_h(clean_notes[:100])}")
        
        # 6. Timeline
        timeline = _build_clean_timeline(rec)
        if timeline:
            parts.append(DIVIDER)
            parts.append(timeline)
            
        # 7. Footer Link
        if not uses_plan:
            link = _get_webapp_link(getattr(rec, 'id', 0), bot_username)
            parts.append(f"\n🔍 <a href='{_h(link)}'><b>Open Analytics</b></a>")
        
        return "\n".join(parts)
    except Exception as e:
        log.error("Card Error: error_type=%s", type(e).__name__)
        if raise_on_error:
            raise CardBuildError(type(e).__name__) from e
        return "📊 <b>SIGNAL ERROR</b>"

# --- Review Function ---
def build_review_text_with_price(draft: Dict[str, Any], preview_price: Optional[float] = None) -> str:
    asset = draft.get("asset", "SYMBOL")
    side = draft.get("side", "LONG")
    entry = _to_decimal(draft.get("entry", 0))
    sl = _to_decimal(draft.get("stop_loss", 0))
    icon = "🟢" if side == "LONG" else "🔴"
    
    is_market = str(draft.get('order_type')).upper() == 'MARKET'
    review = TelegramMarketReview.from_state(draft.get(REVIEW_KEY)) if is_market else None
    entry_text = f"<code>{_format_price_clean(entry)}</code>"
    if is_market:
        if isinstance(review, TelegramMarketReview) and review.origin == MANUAL:
            entry_text = f"<code>{_format_price_clean(review.entry)}</code> · يدوي، وليس سعر سوق مرصودًا"
        elif isinstance(review, TelegramMarketReview) and review.origin == VENUE:
            entry_text = f"<code>{_format_price_clean(review.entry)}</code> · Binance، قد يتغير عند التأكيد"
        else:
            entry_text = 'غير متاح، يلزم إدخال الأسعار من جديد'

    text = (
        f"🛡️ <b>CONFIRM SIGNAL</b>\n\n"
        f"💎 <b>#{_h(asset)}</b>\n"
        f"Direction: {icon} <b>{_h(side)}</b>\n"
        f"Entry Price: {entry_text}\n"
        f"Stop Loss: <code>{_format_price_clean(sl)}</code>\n"
    )

    if draft.get('entry_plan_terms') is not None:
        from types import SimpleNamespace
        from capitalguard.domain.entities import Targets
        planned = SimpleNamespace(native_order_kind='PLAN', entry_plan_terms=draft['entry_plan_terms'],
                                  side=side, stop_loss=sl, targets=Targets(draft.get('targets', [])))
        plan = _read_card_entry_plan(planned)
        return (f"🛡️ <b>CONFIRM SIGNAL</b>\n\n💎 <b>#{_h(asset)}</b> · {_h(side)} · {_h(draft.get('market'))}\n"
                + _build_plan_strategy_block(planned, plan) + '\n\n' + _build_targets_block(planned, planned=True)
                + '\n\n📤 <i>Ready to publish?</i>')

    leverage_x = draft.get("leverage_x")
    if isinstance(leverage_x, int) and not isinstance(leverage_x, bool) and leverage_x > 0:
        text += f"الرافعة: <b>{leverage_x}x</b>\n"
    
    if preview_price and not is_market:
         text += f"Market Price: <code>{_format_price_clean(preview_price)}</code>\n"

    targets = draft.get("targets", [])
    if targets:
        text += f"\n🎯 <b>TARGETS:</b>\n"
        for i, target in enumerate(targets, 1):
            price = _to_decimal(target.get('price', 0))
            pct = target.get('close_percent', 0)
            tag = f" ({int(pct)}%)" if pct > 0 else ""
            text += f"TP{i}: <code>{_format_price_clean(price)}</code>{tag}\n"
    
    notes = str(draft.get("notes") or "").strip()
    if notes:
        text += f"\n📝 <b>الملاحظات:</b> {_h(notes[:300])}\n"

    text += f"\n📤 <i>Ready to publish?</i>"
    return text

# --- PortfolioViews (Unchanged) ---
class PortfolioViews:
    @staticmethod
    def _basis_note(report: Dict[str, Any]) -> str:
        """Old (last-exit) and new (volume-weighted) closed trades are summed together; say so when both exist."""
        try:
            legacy = int(report.get("legacy_trades") or 0) + int(report.get("incomplete_trades") or 0)
            weighted = int(report.get("weighted_trades") or 0)
        except (TypeError, ValueError):
            return ""
        if legacy <= 0:
            return ""
        return (f"<i>Includes {legacy} older trade(s) valued at the last exit only (not volume-weighted); "
                f"{weighted} volume-weighted.</i>\n")

    @staticmethod
    async def render_hub(update: Update, user_name: str, report: Dict[str, Any],
                        active_count: int, watchlist_count: int, is_analyst: bool,
                        direct_active_count: int = 0, tracked_active_count: int = 0,
                        direct_watchlist_count: int = 0, tracked_watchlist_count: int = 0,
                        personal_pending_count: int = 0, personal_active_count: int = 0):
        try:
            from capitalguard.interfaces.telegram.keyboards import CallbackBuilder, CallbackNamespace
            header = f"📊 <b>CapitalGuard Portfolio</b>\nWelcome, {_h(user_name)}."
            win_rate = _h(report.get('win_rate_pct', 'Unavailable'))
            aggregate = _h(report.get('aggregate_score', 'Unavailable'))
            sample = report.get('total_trades')
            sample_text = str(sample) if isinstance(sample, int) and sample >= 0 else 'Unavailable'
            stats_card = (
                "────────────────\n"
                "📈 <b>Performance Summary</b>\n"
                f"• Win Rate: <b>{win_rate}</b>\n"
                f"• Sum of closed-trade price returns: <b>{aggregate}</b>\n"
                f"• Closed activated personal trades: <b>{sample_text}</b>\n"
                "<i>Additive, unleveraged trade returns. Not portfolio PnL.</i>\n"
                f"{PortfolioViews._basis_note(report)}"
                f"🟡 Personal trades — pending: <b>{personal_pending_count}</b> · active: <b>{personal_active_count}</b>\n"
                f"📡 Tracked recommendations — active: <b>{tracked_active_count}</b> · watchlist: <b>{tracked_watchlist_count}</b>\n"
                "────────────────\n"
                "<b>Quick Access:</b>\n"
                "<i>All items includes personal trades, tracked recommendations, and your own recommendations if you are an analyst.</i>"
            )
            ns = CallbackNamespace.MGMT
            keyboard = [
                [InlineKeyboardButton(f"🚀 All active items ({active_count})", callback_data=CallbackBuilder.create(ns, "show_list", "activated", 1))],
                [InlineKeyboardButton(f"👁️ All watchlist items ({watchlist_count})", callback_data=CallbackBuilder.create(ns, "show_list", "watchlist", 1))],
                [InlineKeyboardButton(f"📝 My Logs ({direct_active_count + direct_watchlist_count})", callback_data=CallbackBuilder.create(ns, "show_list", "direct", 1))],
                [InlineKeyboardButton(f"📡 Tracked Signals ({tracked_active_count + tracked_watchlist_count})", callback_data=CallbackBuilder.create(ns, "show_list", "tracked", 1))],
                [InlineKeyboardButton("📜 History", callback_data=CallbackBuilder.create(ns, "show_list", "history", 1))]
            ]
            if is_analyst:
                keyboard.append([InlineKeyboardButton("📈 Analyst Panel", callback_data=CallbackBuilder.create(ns, "show_list", "analyst", 1))])
            keyboard.append([InlineKeyboardButton("🔄 Refresh", callback_data=CallbackBuilder.create(ns, "hub"))])
            text = f"{header}\n\n{stats_card}"
            if tracked_active_count + tracked_watchlist_count:
                text += (
                    "\n\n<i>📡 Tracked Signals = توصيات محلل متتبعة؛ "
                    "قد تكون حالتها Watchlist أو Active.</i>"
                )
            
            if update.callback_query:
                await update.callback_query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.HTML)
            else:
                await update.effective_message.reply_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.HTML)
        except BadRequest as _exc: _log_swallowed(log, "ui_texts:455", _exc, level=logging.WARNING)
        except Exception as e: log.warning("Portfolio hub error: error_type=%s", type(e).__name__)

# --- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE ---
