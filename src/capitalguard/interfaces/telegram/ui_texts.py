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
from datetime import datetime, timedelta, timezone

# --- ✅ FIXED: Added Missing Telegram Imports ---
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

# --- Internal Imports ---
from capitalguard.application.display_presentation import (
    display_ref_or_unavailable, event_label_ar, is_plan_event, mode_label_ar,
    plan_event_clock, qualified_display_ref,
    qualified_owner_code, source_label_ar, status_label_ar,
)
from capitalguard.domain.scalar_crossing import scalar_event_clock
from capitalguard.domain.entities import Recommendation, RecommendationStatus
from capitalguard.domain.entry_plan import EntryPlan
from capitalguard.application.services.telegram_market_entry import MANUAL, REVIEW_KEY, VENUE, positive_price
from capitalguard.interfaces.telegram.helpers import _get_attr, _to_decimal
from capitalguard.domain.financial_metrics import price_return_pct, effective_entry
from capitalguard.infrastructure.market.card_quotes import CARD_QUOTE_MAX_AGE, CARD_QUOTE_SOURCES, CardObservedQuote, price_source_label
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
    """Arabic source badge plus qualified identity, or «المرجع غير متاح».

    A manufactured reference (``REC-<id>``, ``#<id>``, …) is never shown: the
    internal row id is a transport key, not a display reference."""
    source_type = str(getattr(rec, "source_type", "ANALYST_RECOMMENDATION") or "ANALYST_RECOMMENDATION")
    icon = {"DIRECT_INPUT": "📝", "TRACKED_RECOMMENDATION": "📡"}.get(source_type, "🧠")
    label = f"{icon} <b>{source_label_ar(source_type)}</b>"
    refs = []
    for value in (getattr(rec, "display_ref", None), getattr(rec, "public_ref", None)):
        qualified = qualified_display_ref(value)
        if qualified is not None and qualified not in refs:
            refs.append(qualified)
    identity = " · ".join(refs) if refs else display_ref_or_unavailable()
    return label, f"🆔 <b>المرجع: {_h(identity)}</b>"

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
        
        if days > 0: return f"({days} يوم {hours} ساعة)"
        if hours > 0: return f"({hours} ساعة {minutes} دقيقة)"
        return f"({minutes} دقيقة)"
    except: return ""

# --- CORE: Live Price Integration ---
async def get_live_price(symbol: str, market: str = "Futures") -> Optional[float]:
    # Single-venue read: a venue's price key is served only for that venue.
    # No cross-market fallback — Spot and Futures are different instruments.
    try:
        from capitalguard.infrastructure.price_cache import core_cache
        cache_key = f"price:{market.upper()}:{symbol}"
        price = await core_cache.get(cache_key)
        return float(price) if price else None
    except Exception: return None


def _available_card_quote(rec, symbol: str, quote: CardObservedQuote | None) -> CardObservedQuote | None:
    market = canonical_market(getattr(rec, 'market', None))
    if (not isinstance(quote, CardObservedQuote) or market not in (SPOT, FUTURES)
            or quote.market != market or quote.symbol != symbol
            or quote.source not in CARD_QUOTE_SOURCES[market]
            or not isinstance(quote.observed_at, datetime) or quote.observed_at.utcoffset() is None):
        return None
    age_seconds = (datetime.now(timezone.utc) - quote.observed_at).total_seconds()
    price = _to_decimal(quote.price)
    return quote if 0 <= age_seconds < CARD_QUOTE_MAX_AGE and price is not None and price > 0 else None  # existing price-display cache's 10s TTL


def _available_card_price(rec, symbol: str, quote: CardObservedQuote | None) -> Decimal | None:
    quote = _available_card_quote(rec, symbol, quote)
    return _to_decimal(quote.price) if quote is not None else None


def _live_price_observed_stamp(rec, *, arabic: bool = False) -> str:
    """Suffix naming the displayed price's own observation time and venue. A rendered card
    outlives its quote's 10s freshness window, so the time is what tells the reader the price
    is a snapshot, never a live value; a missing or zone-less time adds nothing rather than
    guessing one. The venue is named only from the quote's own recorded source (item 16);
    when the render carried no source, no venue is invented."""
    observed_at = getattr(rec, 'live_price_observed_at', None)
    if not isinstance(observed_at, datetime) or observed_at.utcoffset() is None:
        return ''
    stamp = observed_at.astimezone(timezone.utc).strftime('%H:%M:%S UTC')
    source = getattr(rec, 'live_price_source', None)
    venue = (f' · المصدر: {price_source_label_ar(source, getattr(rec, "market", None))}'
             if source else '')
    return f' · رُصد {stamp}{venue}'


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
            elif remaining_pct > 1e-9:  # every positive remainder counts, however small
                remaining_dec = price_return_pct(entry, exit_price, side, strict=True)
                if remaining_dec is None:
                    unavailable = True
                else:
                    final_pnl += (float(remaining_dec) * remaining_pct / 100)
            
            if partial_closes:
                weighted_sum = sum(c['price'] * c['percentage'] for c in partial_closes)
                if remaining_pct > 1e-9: weighted_sum += float(exit_price) * remaining_pct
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
def _build_header(rec: Recommendation, bot_username: str, *, channel_decision: bool = False) -> str:
    try:
        symbol = _get_attr(rec.asset, 'value', 'SYMBOL')
        side = _get_attr(rec.side, 'value', 'LONG')
        if channel_decision:
            if not isinstance(symbol, str) or not re.fullmatch(r'[A-Z0-9]{3,24}', symbol):
                symbol = 'الأصل غير متاح'
            direction = {'LONG': 'شراء', 'SHORT': 'بيع'}.get(side, 'الاتجاه غير متاح')
            market = {SPOT: 'السوق الفوري', FUTURES: 'العقود الآجلة'}.get(canonical_market(rec.market), 'السوق غير متاح')
            return f'<b>{_h(symbol)}</b> · {direction} · {market}'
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
        direction = {'LONG': 'شراء LONG', 'SHORT': 'بيع SHORT'}.get(str(side).upper(), 'الاتجاه غير متاح')
        header_line = f"{side_icon} {label} • {direction}{lev_str}"
        
        return header_line
    except Exception:
        if channel_decision:
            raise
        return "📊 <b>بطاقة التوصية</b>"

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


def _build_plan_strategy_block(rec: Recommendation, plan: EntryPlan | None, *, icons: bool = True) -> str:
    door, stop_icon = ('🚪 ', '🛑 ') if icons else ('', '')
    if plan is None:
        return f'{door}<b>تفاصيل خطة الدخول غير متاحة</b>'
    lines = [f'{door}<b>الدخول المخطّط</b>']
    for i, leg in enumerate(plan.legs, 1):
        price = f'<code>{_plan_decimal_text(leg.price)}</code>'
        if leg.price_to is not None:
            price += f' إلى <code>{_plan_decimal_text(leg.price_to)}</code>'
        kind = 'مرجع سوقي' if leg.kind == 'CMP' else 'حدّي'
        share_text = 'حصة غير مذكورة' if leg.share is None else f'<code>{_plan_decimal_text(leg.share)}%</code>'
        lines.append(f'{i}. {kind}: {price} · {share_text}')
    planned = plan.planned_share
    if planned is not None and planned < 100:
        lines.append(f'الباقي غير الممول المعلن: <code>{_plan_decimal_text(Decimal(100) - planned)}%</code> من رأس المال المخطط')
    stop = _to_decimal(_get_attr(rec, 'stop_loss', None))
    side = _get_attr(rec, 'side', None)
    side = getattr(side, 'value', side)
    if not stop.is_finite() or stop <= 0 or side not in ('LONG', 'SHORT'):
        lines.append(f'{stop_icon}شرط الوقف: غير متاح')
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
    lines.append(f'{stop_icon}الوقف: {condition} {relation} <code>{_plan_decimal_text(stop)}</code>')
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


def price_source_label_ar(source, market) -> str:
    """Recorded venue name, or «المصدر غير مسجل» (see card_quotes)."""
    return price_source_label(source, market)


def funded_basis_line_ar(rec) -> str:
    """Planned-capital basis with funded/unfunded declared (2026-12-23).

    Weighted/zone plans state the planned share and the declared unfunded
    remainder (plus the proven funded share once fills exist); unstated
    weights and a single entry declare their share unrecorded instead of
    inventing 100%.
    """
    if _has_plan_terms(rec):
        plan = _read_card_entry_plan(rec)
        if plan is None:
            return ('أساس رأس المال المخطط: تفاصيل خطة الدخول غير متاحة، '
                    'فلا يُعلن ممول/غير ممول.')
        planned = plan.planned_share
        if planned is None:
            return ('أساس رأس المال المخطط: حصص الدخول غير مذكورة، '
                    'فالممول/غير الممول غير معلن ولا يُفترض.')
        _filled, _basis, funded, _cancelled, _held, _planned = _face_plan_state(rec, plan)
        line = (f'أساس رأس المال المخطط: المخطط <code>{_plan_decimal_text(planned)}%</code> · '
                f'غير الممول المعلن <code>{_plan_decimal_text(Decimal(100) - planned)}%</code>')
        if funded is not None:
            line += f' · الممول المثبت <code>{_plan_decimal_text(funded)}%</code>'
        return line
    return ('أساس الدخول: دخول مفرد · حصة الدخول غير مذكورة في السجل، '
            'فلا يُفترض ممول/غير ممول؛ النتيجة على سعر الدخول المعلن.')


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


# Ordinary legacy Recommendations: the audit ELIGIBLE/AMENDED rows carry exact terms, but the legacy
# TP hit payload is only {price: float, mode} - no revision and no share - and its writer is a separate
# transaction from the amendment. The hit is therefore never bound to a terms revision; the all-targets
# claim is withheld on that route (owner 155832521). Weighted value and known reason still show.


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
        return (data.get('mode') == f"NATIVE_{getattr(rec, 'native_order_kind', None)}"
                and data.get('revision') == getattr(rec, 'native_acceptance_revision', None)
                and _exact_text_price(data.get('contract_price')) == term)
    return _exact_text_price(data.get('price')) == term


def _close_reason_of(rec) -> str | None:
    """The recorded reason the trade ended: from the LAST terminal event (SL_HIT / FINAL_CLOSE) in
    actual recorded order only. Partial target hits are never a close reason; 'all targets' is said
    only with recorded completion evidence in the FINAL_CLOSE payload; anything undocumented stays
    undeclared (None) - never guessed from priority or substrings.

    The all-targets claim needs a recorded binding between each hit and the terms, evaluated as of
    the FIRST terminal event only and only when the recorded order is reliable (every relevant event
    carries an aware timestamp; one terminal; no terms-edit marker before it). Proven routes:
      - unlinked personal (immutable terms): exact str(price) hit for every target;
      - native scalar: every hit and the terminal carry the writer's identity (mode NATIVE_<row
        kind>, the row's acceptance revision, integer venue sequence and venue_ts_ms, exact
        contract_price) and the final hit and the terminal share the SAME identity.
    Ordinary legacy Recommendations and linked copies carry no hit-level binding: never claimed.
    Native scalar targets can be edited without a revision change (update_targets_for_user_async
    refuses only PLAN and stage_terms_amendment skips native rows) but every edit writes the
    TP_UPDATED marker, so a marker before the terminal withholds the claim.
    Anything short of that keeps the measured value and known reason and withholds the claim."""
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
    for event in events:
        etype = str(_get_attr(event, 'event_type') or '').upper()
        if etype in _TERMS_EDIT_EVENTS and frozen:
            continue  # evidence after the first terminal never contributes
        if etype in _TERMS_EDIT_EVENTS:
            last_edit_key = _terminal_event_sort_key(event)  # terms mutated: earlier hits prove nothing
            hits = {}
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
    provable = (personal_family and not linked) or native
    if final_index and provable and last_edit_key is None and len(terminals) <= 1:
        relevant = [e for e in events if re.fullmatch(r'TP\d+_HIT', str(_get_attr(e, 'event_type') or '').upper())
                    or str(_get_attr(e, 'event_type') or '').upper() in _TERMINAL_EVENTS | _TERMS_EDIT_EVENTS]
        if all(_event_ts(e) is not None for e in relevant):
            def _venue(data):
                seq, ts = data.get('sequence'), data.get('venue_ts_ms')
                ok = all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in (seq, ts))
                return (seq, ts) if ok else None

            def native_identity_ok(hit):
                """The native writer stages each exit with ONE detail dict (mode NATIVE_<kind>,
                revision, venue sequence, venue_ts_ms, contract_price) shared by the TP hit and the
                terminal close. Every field must be valid on both records; the final-target hit and
                the terminal must carry the SAME identity; earlier hits need a valid venue identity
                no later than the terminal's."""
                t = getattr(first_terminal, 'event_data', None) or {}
                h = getattr(hit, 'event_data', None) or {}
                expected_mode = f"NATIVE_{getattr(rec, 'native_order_kind', None)}"
                row_rev = getattr(rec, 'native_acceptance_revision', None)
                if (str(_get_attr(first_terminal, 'event_type') or '').upper() != 'FINAL_CLOSE'
                        or t.get('mode') != expected_mode or h.get('mode') != expected_mode
                        or t.get('revision') != row_rev or h.get('revision') != row_rev):
                    return False
                tv, hv = _venue(t), _venue(h)
                if tv is None or hv is None:
                    return False
                if hit is proof_hits.get(final_index):
                    t_price = _exact_text_price(t.get('contract_price'))
                    return hv == tv and t_price is not None and t_price == _exact_text_price(h.get('contract_price'))
                return hv[0] <= tv[0] and hv[1] <= tv[1]

            def ordered_before_terminal(hit):
                if first_terminal is None:
                    return True
                if native:
                    return native_identity_ok(hit)  # identity, never timestamp or id order alone
                return _event_ts(hit) < _event_ts(first_terminal)
            def bound(idx):
                hit = proof_hits.get(idx)
                return hit is not None and _hit_proves_target(rec, hit, t_list[idx - 1], native)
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
                                 market=getattr(rec, 'market', None),
                                 live_price=getattr(rec, 'live_price', None),
                                 live_price_observed_at=getattr(rec, 'live_price_observed_at', None),
                                 live_price_source=getattr(rec, 'live_price_source', None))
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
        observed = (f'<code>{_format_price_clean(price)}</code>' + _live_price_observed_stamp(rec, arabic=True)) if price else '⚪ غير متاح — لا نبضة حية حديثة من تغذية الأسعار؛ «تحديث السعر» يجلب سعراً موثّقاً'
        return f'🚀 <b>حية</b>\nالسعر المرصود: {observed}' + _recorded_plan_basis_line(rec)
    return '⚪ <b>حالة الخطة غير متاحة</b>'


def _build_status_dashboard(rec: Recommendation, is_initial_publish: bool = False) -> str:
    try:
        status = _get_attr(rec, 'status')
        live_price = getattr(rec, "live_price", None)
        entry = _to_decimal(_get_attr(rec, 'entry', 0))
        status_str = str(status.value if hasattr(status, 'value') else status)
        status_str = {'ACTIVATED': 'ACTIVE', 'PENDING_ACTIVATION': 'PENDING'}.get(status_str, status_str)
        
        if status_str == "PENDING":
            txt = f"⏳ <b>بانتظار التفعيل</b>\nسعر الدخول: <code>{_format_price_clean(entry)}</code>"
            if live_price and live_price != float(entry):
                dist = price_return_pct(entry, live_price, _get_attr(rec, 'side'), strict=True)
                if dist is not None:
                    txt += f" (الفرق: {abs(float(dist)):.2f}%)"
            return txt
            
        if status_str == "CLOSED" and any(
                _get_attr(e, 'event_type') == 'ADMINISTRATIVE_CLOSE' for e in (_get_attr(rec, 'events') or ())):
            return '⛔ <b>إغلاق إداري بسبب انقطاع تغذية Spot السابقة</b>\nليس نتيجة سوق. لا سعر خروج ولا عائد للإغلاق. غير محتسب في الفوز والخسارة وR.'

        if status_str == "CLOSED" and _terminated_before_entry(rec):
            return "🚫 <b>أُلغيت قبل التفعيل</b>\nلا دخول ولا نتيجة مسجّلة."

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
                result_line = f"النتيجة: <b>{_format_pnl_display(float(Decimal(model['value'])))}</b> (عائد سعري، قبل الرسوم والتمويل والانزلاق — لم تُحتسب"
                result_line += f" · {model['close_reason_ar']})" if model.get("close_reason_ar") else ")"
            else:
                result_line = f"النتيجة: ⚪ {model['availability_ar']}"
                if model.get("close_reason_ar"):
                    result_line += f" · {model['close_reason_ar']}"  # the documented reason shows even without a result
            return (
                f"🏁 <b>أُغلقت</b>\n"
                f"{result_line}{dur_str}\n"
                f"سعر الخروج: {exit_text}"
                f"{_margin_return_line(rec)}"
            )

        if status_str in ("CANCELLED", "CANCELED", "INVALIDATED", "REVERSED_BEFORE_ENTRY"):
            return f"🚫 <b>{status_label_ar(status_str)}</b>\nلا دخول ولا نتيجة مسجّلة."
        if status_str != "ACTIVE":
            return f"⚪ <b>{status_label_ar(status_str)}</b>"

        if is_initial_publish:
            return "⚡ <b>مفعّلة</b>" + ("\nرُصد السعر" if live_price else "")

        if not live_price:
            # no live price: the entry is not a current price, so no result is shown (never a 0.00% that looks real)
            return "🚀 <b>حية</b>\nالسعر المرصود: ⚪ غير متاح — لا نبضة حية حديثة من تغذية الأسعار؛ «تحديث السعر» يجلب سعراً موثّقاً"
        current_price = live_price
        stored_entry = effective_entry(rec)
        numeric_entry = getattr(stored_entry, 'value', stored_entry)
        pnl_dec = price_return_pct(_to_decimal(numeric_entry), current_price, _get_attr(rec, 'side', 'LONG'), strict=True)
        pnl = None if pnl_dec is None else float(pnl_dec)
        
        # ✅ FIX: Simplified Live View
        return (
            f"🚀 <b>حية</b>\n"
            f"السعر المرصود: <code>{_format_price_clean(current_price)}</code> ({_format_pnl_display(pnl)})"
            f"{_live_price_observed_stamp(rec)}"
        )
    except Exception:
        return "⚪ <b>الحالة غير متاحة</b>"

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
            f"🚪 سعر الدخول: <code>{entry}</code>{entry_source}\n"
            f"🛑 وقف الخسارة Stop Loss: <code>{sl}</code> (المخاطرة: -{risk_pct:.2f}%)"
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
                    try: hit_targets.add(int(''.join(ch for ch in e.event_type if ch.isascii() and ch.isdigit())))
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
                lines.append(f"{icon} الهدف {i} TP{i}: {p_fmt}{tag}")
            
        return "\n".join(lines)
    except Exception: return ""

def _channel_price(value) -> str:
    price = positive_price(_get_attr(value, 'value', value))
    return f'<code>{_h(_format_price_clean(price))}</code>' if price is not None else 'غير متاح'


# --- Channel face 2k (owner-approved 2026-12-23) ---
# The one channel-card presenter. It displays Core-recorded values only:
# no observed/current price, no target percent, no costs phrase, no
# execution disclaimer, no Log, no italic, no internal reference on the
# face. Times on the face are UTC; Aden time lives in the record/depth.
# A missing value is omitted or declared unproven, never shown as zero.

def _face_value(value):
    return getattr(value, 'value', value)


def _face_decimal(value):
    return _to_decimal(_face_value(value), default=None)


def _face_price_text(value) -> str | None:
    from capitalguard.interfaces.formatting.channel_lifecycle import face_price
    return face_price(_face_value(value))


def _face_share_text(value) -> str | None:
    from capitalguard.interfaces.formatting.channel_lifecycle import face_share
    return face_share(_face_value(value))


def _face_signed_pct(value) -> str | None:
    from capitalguard.interfaces.formatting.channel_lifecycle import face_percent
    return face_percent(_face_value(value))


def _face_time_utc(value, *, with_date: bool = True) -> str | None:
    if not isinstance(value, datetime):
        return None
    aware = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    utc = aware.astimezone(timezone.utc)
    if with_date:
        return utc.strftime('%H:%M UTC, %d %b')
    return utc.strftime('%H:%M UTC')


def _face_events(rec):
    return list(getattr(rec, 'events', None) or ())


def _face_hit_targets(rec) -> set[int]:
    hits = set()
    for event in _face_events(rec):
        match = re.fullmatch(r'TP([1-9][0-9]{0,2})_HIT', str(_get_attr(event, 'event_type') or ''))
        if match:
            hits.add(int(match.group(1)))
    return hits


def _face_terminal_kind(rec) -> str | None:
    """CANCELLED / EXPIRED / INVALIDATED / ADMINISTRATIVE for pre-entry ends."""
    types = {str(_get_attr(e, 'event_type') or '') for e in _face_events(rec)}
    if 'ADMINISTRATIVE_CLOSE' in types:
        return 'ADMINISTRATIVE'
    if 'EXPIRED' in types and 'ACTIVATED' not in types:
        return 'EXPIRED'
    if _terminated_before_entry(rec):
        if 'INVALIDATED' in types:
            return 'INVALIDATED'
        if 'EXPIRED' in types:
            return 'EXPIRED'
        return 'CANCELLED'
    return None


def _face_close_reason(rec) -> str | None:
    """Recorded close reason in face-dictionary keys, never guessed.

    Take Profit is claimed only when every target hit is recorded; a
    trailing close is the recorded stop hit under an active trailing
    strategy (latest stop update in TRAILING mode).
    """
    terminal = None
    for event in _face_events(rec):
        if str(_get_attr(event, 'event_type') or '') in _TERMINAL_EVENTS:
            terminal = event
    if terminal is None:
        return None
    data = _get_attr(terminal, 'event_data')
    reason = str(data.get('reason') or '').upper() if isinstance(data, dict) else ''
    if reason in ('TP_HIT', 'AUTO_FINAL', 'AUTO_CLOSE_FINAL_TP', 'PARTIAL_FINAL'):
        # PARTIAL_FINAL is the system close after a partial (final target
        # or dust remainder); it is never manual by itself (item 21).
        # Take Profit still needs every target hit recorded; without
        # that proof the reason stays undeclared, never Manual.
        targets = _get_attr(rec, 'targets')
        values = getattr(targets, 'values', targets) or ()
        hits = _face_hit_targets(rec)
        if values and all(n in hits for n in range(1, len(values) + 1)):
            return 'TARGETS'
        return None
    if reason == 'SL_HIT':
        latest_sl_mode = None
        for event in _face_events(rec):
            if str(_get_attr(event, 'event_type') or '') == 'SL_UPDATED':
                ev_data = _get_attr(event, 'event_data')
                if isinstance(ev_data, dict) and ev_data.get('mode'):
                    latest_sl_mode = str(ev_data['mode']).upper()
        if latest_sl_mode == 'TRAILING' or (
                str(_face_value(_get_attr(rec, 'profit_stop_mode')) or '').upper() == 'TRAILING'):
            return 'TRAILING'
        return 'STOP'
    if reason == 'PROFIT_STOP_HIT':
        return 'PROFIT_STOP'
    if reason in ('MANUAL_CLOSE', 'MANUAL', 'MANUAL_PRICE', 'CLOSE'):
        return 'MANUAL'
    if reason == 'TIME_BASED_CLOSE':
        return 'TIME_BASED'
    return None


def _face_plan_state(rec, plan):
    """(filled, recorded avg basis, funded share, cancelled legs, held reason,
    recorded planned-basis flag) from the newest recorded plan events."""
    filled: set[int] = set()
    cancelled: set[int] = set()
    held = None
    planned_basis = False
    basis = funded = None
    newest_position = -1
    revision = getattr(rec, 'native_acceptance_revision', None)
    for event in _face_events(rec):
        data = _get_attr(event, 'event_data')
        if str(_get_attr(event, 'event_type') or '') == 'PLAN_EVIDENCE_HELD' and isinstance(data, dict):
            if revision is None or data.get('revision') == revision:
                held = data.get('reason') or held
            continue
        if not isinstance(data, dict) or data.get('mode') != 'NATIVE_PLAN':
            continue
        if revision is not None and data.get('revision') != revision:
            continue
        effect = data.get('plan_effect')
        if not isinstance(effect, dict):
            continue
        held = None  # any later ordered effect proves recovery
        if effect.get('kind') == 'FILL' and type(effect.get('leg')) is int:
            filled.add(effect['leg'])
        for key in ('cancelled_entry_legs', 'canceled_entry_legs'):
            legs = data.get(key)
            if isinstance(legs, (list, tuple)):
                cancelled.update(i for i in legs if type(i) is int)
        if data.get('result_capital_basis') == 'PLANNED':
            planned_basis = True
        position = effect.get('position')
        if type(position) is int and position > newest_position:
            cand_basis = _face_decimal(data.get('entry_basis'))
            cand_funded = _face_decimal(data.get('funded_share'))
            if cand_basis is not None and cand_basis > 0:
                newest_position = position
                basis, funded = cand_basis, cand_funded
    return filled, basis, funded, cancelled, held, planned_basis


def _face_stop_line(rec, plan) -> str | None:
    stop = _face_price_text(_get_attr(rec, 'stop_loss'))
    if stop is None:
        return None
    mode = str(_face_value(_get_attr(rec, 'profit_stop_mode')) or '').upper()
    active = bool(_get_attr(rec, 'profit_stop_active'))
    side = str(_face_value(_get_attr(rec, 'side')) or '').upper()
    if mode == 'TRAILING' and active:
        return f'│ 🔐 <b>Trailing Stop: {stop}</b>'
    if mode in ('FIXED', 'BREAK_EVEN') and active:
        profit_price = _face_price_text(_get_attr(rec, 'profit_stop_price')) or stop
        entry = _face_decimal(_get_attr(rec, 'entry'))
        profit_dec = _face_decimal(_get_attr(rec, 'profit_stop_price'))
        suffix = ' · Break-Even' if (mode == 'BREAK_EVEN' or (
            entry is not None and profit_dec is not None and profit_dec == entry)) else ''
        return f'│ 🔒 <b>Profit Stop: {profit_price}{suffix}</b>'
    line = f'│ 🛑 <b>SL: {stop}</b>'
    if plan is not None and plan.close_interval_ms:
        minutes = plan.close_interval_ms // 60000
        label = {60: 'H1', 240: 'H4', 1440: 'D1'}.get(minutes, f'{minutes}m')
        if side == 'LONG':
            relation = '≤' if plan.close_inclusive else '<'
        else:
            relation = '≥' if plan.close_inclusive else '>'
        line += f' · {label} close {relation} {stop}'
    return line


def _face_target_lines(rec, *, closed: bool) -> list[str]:
    targets = _get_attr(rec, 'targets')
    values = getattr(targets, 'values', targets) or ()
    hits = _face_hit_targets(rec)
    lines = []
    next_open = next((n for n in range(1, len(values) + 1) if n not in hits), None)
    for n, target in enumerate(values, 1):
        price = _face_price_text(target.get('price') if isinstance(target, dict)
                                 else _get_attr(target, 'price'))
        if price is None:
            continue
        share = _face_share_text(target.get('close_percent') if isinstance(target, dict)
                                 else _get_attr(target, 'close_percent'))
        if n in hits:
            icon, tail = '✅', ''
        elif closed:
            icon, tail = '○', ' · Not reached'
        elif n == next_open:
            icon, tail = '🚀', ''
        else:
            icon, tail = '🔜', ''
        gap = '   ' if n == 1 else '  '
        raw_share = _face_decimal(target.get('close_percent') if isinstance(target, dict)
                                  else _get_attr(target, 'close_percent'))
        if raw_share is not None and raw_share == 0:
            # Shares were not stated for this target (live card 1122):
            # explain it on the face instead of implying a deliberate
            # zero close. The final target closes whatever remains.
            share_text = (f'{gap}· Close: remainder · share not stated'
                          if n == len(values) else
                          f'{gap}· No close · share not stated')
        else:
            share_text = f'{gap}· Close {share}' if share is not None else ''
        lines.append(f'│ {icon} TP{n}: {price}{share_text}{tail}')
    return lines


def _face_notes_line(rec) -> str | None:
    """Short named notes on the channel face (item 25).

    Notes are stored on the record and shown in preview, so the published
    face must carry them too (preview equals published). Technical
    ``Lev:`` fragments are stripped as on the private card. Notes longer
    than 300 characters stay off the face and in the record, exactly as
    the preview promises; nothing is truncated into a false quote.
    """
    notes = getattr(rec, 'notes', None)
    if not isinstance(notes, str):
        return None
    clean = re.sub(r'Lev:?\s*\d+x?\s*\|?', '', notes, flags=re.IGNORECASE).strip()
    if not clean or len(clean) > 300:
        return None
    return '│ 📝 ' + _h(clean).replace('\n', '\n│ ')

def build_channel_face_text(rec, *, display_number: int | None = None,
                            channel_name: str | None = None,
                            channel_url: str | None = None,
                            corrected: bool = False,
                            valid_until=None) -> str:
    """The published channel card, face 2k literal.

    ``display_number`` is the per-channel sequential number assigned at
    first publication; ``channel_name``/``channel_url`` come from the
    channel record (public link, else the post link). Unassigned values
    are omitted, never manufactured from internal ids.
    """
    from capitalguard.application.display_presentation import (
        face_close_reason_label, face_market_label, face_status_label)
    from capitalguard.domain.financial_metrics import planned_reward_risk

    symbol = str(_face_value(_get_attr(rec, 'asset')) or '').strip().upper()
    side = str(_face_value(_get_attr(rec, 'side')) or '').strip().upper()
    status = str(_face_value(_get_attr(rec, 'status')) or '').strip().upper()
    order_type = str(_face_value(_get_attr(rec, 'order_type')) or '').strip().upper()
    market = canonical_market(_get_attr(rec, 'market'))
    is_spot = market == SPOT
    plan = _read_card_entry_plan(rec)
    weighted = plan is not None and len(plan.legs) > 1
    zone = plan is not None and len(plan.legs) == 1 and plan.legs[0].price_to is not None

    header = '🛡️ #توصية'
    if type(display_number) is int and display_number > 0:
        header += f' #{display_number}'
    if re.fullmatch(r'[A-Z0-9]{3,24}', symbol):
        header += f' · #{symbol}'
    if side in ('LONG', 'SHORT'):
        header += f" · {'📈' if side == 'LONG' else '📉'} {side}"
    lines = [header]

    terminal_kind = _face_terminal_kind(rec) if status == 'CLOSED' else None
    closed = status == 'CLOSED'
    leverage = getattr(rec, 'leverage_x', None)
    market_label = face_market_label(market) or 'Futures'
    if is_spot:
        lines.append('🪙 Spot')
    else:
        market_line = f'⚡ {market_label}'
        if not closed and type(leverage) is int and 1 <= leverage <= 125:
            market_line += f' · {leverage}x'
        lines.append(market_line)

    entry = _face_decimal(_get_attr(rec, 'entry'))
    stop = _face_decimal(_get_attr(rec, 'stop_loss'))
    remaining = _face_decimal(_get_attr(rec, 'open_size_percent'))
    closed_share = (Decimal(100) - remaining) if (
        remaining is not None and Decimal(0) < remaining < Decimal(100)) else None
    partial = status == 'ACTIVE' and closed_share is not None

    # --- state line ---
    result_value = None
    result_unproven = False
    close_reason = None
    if terminal_kind:
        icons = {'CANCELLED': '🚫', 'EXPIRED': '⌛', 'INVALIDATED': '⛔', 'ADMINISTRATIVE': '🗂️'}
        lines.append(f"{icons[terminal_kind]} {face_status_label(terminal_kind)}")
    elif closed:
        from capitalguard.application.services.result_card_service import (
            recommendation_recorded_result, stored_result_card_model)
        recorded = recommendation_recorded_result(rec)
        model = stored_result_card_model(
            pnl_percentage=recorded['value'], pnl_basis=recorded['basis'],
            exit_price=_get_attr(rec, 'exit_price'), close_reason=None,
            market=_get_attr(rec, 'market'),
            entry=_get_attr(rec, 'entry') if recorded['derive_allowed'] else None,
            side=_get_attr(rec, 'side') if recorded['derive_allowed'] else None)
        if model['availability'] == 'MEASURED':
            result_value = _face_decimal(model['value'])
        else:
            result_unproven = True
        close_reason = _face_close_reason(rec)
        if result_unproven:
            lines.append(f"❔ {face_status_label('UNPROVEN')}")
        elif close_reason == 'TARGETS':
            lines.append('🏆 Closed · Take Profit' + (' · ⚖️ Weighted' if weighted else ''))
        elif close_reason:
            lines.append(f"🏁 Closed · {face_close_reason_label(close_reason)}"
                         + (' · ⚖️ Weighted' if weighted else ''))
        else:
            lines.append('🏁 Closed' + (' · ⚖️ Weighted' if weighted else ''))
    elif status == 'PENDING':
        shape = '⚖️ Weighted' if weighted else 'Zone' if zone else order_type
        lines.append(f'⏳ {face_status_label(status)}' + (f' · {shape}' if shape else ''))
        if not weighted and not zone and order_type in ('LIMIT', 'STOP_MARKET'):
            entry_text = _face_price_text(entry)
            if entry_text:
                rises = (side == 'LONG') == (order_type == 'STOP_MARKET')
                verb = 'صعد' if rises else 'هبط'
                lines.append(f'│ دخول إن {verb} السعر إلى {entry_text}')
    else:  # ACTIVE
        shape = '⚖️ Weighted' if weighted else 'Zone' if zone else order_type
        icon = '🟡' if partial else '🟢'
        state = f'{icon} {face_status_label("ACTIVE")}'
        if shape:
            state += f' · {shape}'
        if partial:
            state += f' · {_face_share_text(closed_share)} closed'
        lines.append(state)
    if corrected and not closed:
        lines.append('│ ⚠️ Corrected · See Record')
    lines.append('━━━━━━━━━━━━━━')
    lines.append('')

    def channel_line():
        if channel_name:
            name = _h(channel_name)
            if channel_url:
                return f'📌 <a href="{_h(channel_url)}">{name}</a>'
            return f'📌 {name}'
        return None

    # --- terminal pre-entry / administrative / unproven: minimal face ---
    if terminal_kind or result_unproven:
        closed_at = _face_time_utc(_get_attr(rec, 'closed_at'))
        if closed_at:
            lines.append(f'│ 🕒 Closed: {closed_at}')
        if terminal_kind == 'ADMINISTRATIVE':
            lines.append('│ 🗂️ No market result recorded')
        elif terminal_kind:
            icon = {'CANCELLED': '🚫', 'EXPIRED': '⌛', 'INVALIDATED': '⛔'}[terminal_kind]
            lines.append(f'│ {icon} No entry · No result')
        else:
            lines.append('│ ❔ Result: Unproven · Exits incomplete')
        tail = channel_line()
        if tail:
            lines += ['', tail]
        return '\n'.join(lines)

    # --- entry block ---
    filled, recorded_basis, _funded, _cancelled, _held, _planned_basis = _face_plan_state(rec, plan) if plan else (set(), None, None, set(), None, False)
    completion_avg = None
    if weighted and plan.weights_stated and plan.planned_share:
        completion_avg = sum(leg.price * leg.share for leg in plan.legs) / plan.planned_share
    if weighted and closed:
        avg = recorded_basis or completion_avg
        if avg is not None:
            lines.append(f'│ ⚖️ Avg Entry: {_face_price_text(avg)}')
        if close_reason == 'TRAILING' and _face_price_text(stop):
            lines.append(f'│ 🔐 <b>Trailing Stop: {_face_price_text(stop)}</b>')
        else:
            stop_line = _face_stop_line(rec, plan)
            if stop_line:
                lines.append(stop_line)
    elif weighted:
        if len(filled) >= len(plan.legs):
            avg = recorded_basis or completion_avg
            if avg is not None:
                lines.append(f'│ ⚖️ Avg Entry: {_face_price_text(avg)}')
        else:
            circled = ('①', '②', '③', '④', '⑤', '⑥', '⑦', '⑧', '⑨', '⑩', '⑪', '⑫')
            for index, leg in enumerate(plan.legs):
                state = ('Activated' if index in filled
                         else 'Cancelled' if index in _cancelled else 'Pending')
                lines.append(f'│ {circled[index]} 🎯 Entry {index + 1}: '
                             f'{_face_price_text(leg.price)} · {_face_share_text(leg.share)} · {state}')
            if _cancelled:
                if recorded_basis is not None:
                    lines.append(f'│ ⚖️ Avg Entry (funded): {_face_price_text(recorded_basis)}')
            else:
                lines.append(f'│ 🔭 Avg Entry on completion: {_face_price_text(completion_avg)}')
    elif zone:
        leg = plan.legs[0]
        low, high = sorted((leg.price, leg.price_to))
        lines.append(f'│ 🎯 Entry: {_face_price_text(low)}–{_face_price_text(high)} · Zone')
    else:
        entry_text = _face_price_text(entry)
        if entry_text:
            entry_line = f'│ 🎯 Entry: {entry_text}'
            if status == 'ACTIVE' and order_type == 'MARKET':
                observed_at = None
                for event in _face_events(rec):
                    data = _get_attr(event, 'event_data')
                    if isinstance(data, dict):
                        raw = data.get('venue_observed_at') or data.get('confirmed_venue_observed_at')
                        if isinstance(raw, str):
                            try:
                                observed_at = datetime.fromisoformat(raw)
                            except ValueError:
                                observed_at = None
                when = _face_time_utc(observed_at, with_date=False)
                if when:
                    entry_line += f' · {when}'
            if closed and close_reason == 'TRAILING':
                stop_text = _face_price_text(stop)
                if stop_text:
                    entry_line += f' · 🔐 <b>Trailing Stop: {stop_text}</b>'
            lines.append(entry_line)
        if closed and close_reason != 'TRAILING':
            stop_line = _face_stop_line(rec, plan)
            if stop_line:
                lines.append(stop_line)

    if plan is not None and (weighted or zone):
        planned = plan.planned_share
        if _funded is not None:
            cancelled_share = sum((plan.legs[i].share or Decimal(0)) for i in _cancelled
                                  if 0 <= i < len(plan.legs))
            unallocated = Decimal(100) - planned if planned is not None else Decimal(0)
            pending_share = sum((leg.share or Decimal(0)) for i, leg in enumerate(plan.legs)
                                if i not in filled and i not in _cancelled)
            parts = [f'Funded {_face_share_text(_funded)}']
            if pending_share:
                parts.append(f'Pending {_face_share_text(pending_share)}')
            if cancelled_share:
                parts.append(f'Cancelled {_face_share_text(cancelled_share)}')
            if unallocated:
                parts.append(f'Unallocated {_face_share_text(unallocated)}')
            if not cancelled_share and not unallocated and not pending_share:
                parts.append(f'Unfunded {_face_share_text(Decimal(100) - _funded)}')
            lines.append('│ 💼 ' + ' · '.join(parts) + ' of planned capital')
        elif planned is not None:
            lines.append(f'│ 💼 Planned {_face_share_text(planned)} · Unfunded {_face_share_text(Decimal(100) - planned)} declared')
        else:
            lines.append('│ 💼 Planned share not stated · funded/unfunded not declared')
    elif plan is not None:
        # Single-leg plan: its stated weight is the planned share.
        planned = plan.planned_share
        if planned is not None:
            lines.append(f'│ 💼 Planned {_face_share_text(planned)} · Unfunded {_face_share_text(Decimal(100) - planned)} declared')
        else:
            lines.append('│ 💼 Planned share not stated · funded/unfunded not declared')
    elif _has_plan_terms(rec):
        lines.append('│ 💼 Entry plan details unavailable · funded/unfunded not declared')
    else:
        # Single entry: its share is not in the record, so the face says
        # so instead of implying a funded 100% of planned capital.
        lines.append('│ 💼 Single entry · share not stated in record')
    # Owner decision 2026-12-30: system gaps are owner-only. The card
    # never announces an evidence/feed gap; to the user the system works
    # as it should, delayed only while proof completes.
    if status == 'PENDING':
        valid_text = _face_time_utc(valid_until or _get_attr(rec, 'valid_until'))
        lines.append(f'│ 🕒 Valid until: {valid_text}' if valid_text
                     else '│ 🕒 Valid until cancelled by analyst')

    # --- targets ---
    target_lines = _face_target_lines(rec, closed=closed)
    if target_lines:
        lines.append('')
        lines += target_lines

    # --- stop / distance / realized / result ---
    if closed:
        lines.append('')
        closed_at = _face_time_utc(_get_attr(rec, 'closed_at'))
        if closed_at:
            lines.append(f'│ 🕒 Closed: {closed_at}')
        if result_value is not None:
            lines.append(f'│ 🏁 <b>Result: {_face_signed_pct(result_value)}</b>')
            if (weighted or zone) and _planned_basis:
                lines.append('│ Basis: planned capital')
    else:
        lines += ['', '']
        stop_line = _face_stop_line(rec, plan)
        if stop_line:
            lines.append(stop_line)
        distance_basis = None
        distance_label = ''
        if status == 'PENDING':
            distance_basis = completion_avg if weighted else entry
            if weighted:
                distance_label = ' from avg on completion'
        elif weighted and len(filled) < len(plan.legs):
            distance_basis = recorded_basis
            distance_label = ' from activated avg'
        elif is_spot and status == 'ACTIVE':
            distance_basis = entry
        if distance_basis is not None and stop is not None:
            distance = price_return_pct(distance_basis, stop, side, strict=True)
            if distance is not None:
                distance_line = f'│ 📏 Stop Distance {abs(distance):.2f}%{distance_label}'
                if status == 'PENDING' and not weighted:
                    targets = _get_attr(rec, 'targets')
                    values = getattr(targets, 'values', targets) or ()
                    if values and entry is not None:
                        first = values[0]
                        tp1 = _face_decimal(first.get('price') if isinstance(first, dict)
                                            else _get_attr(first, 'price'))
                        rr = planned_reward_risk(entry, stop, tp1, side) if tp1 else None
                        if rr is not None:
                            distance_line += f' · 📐 R:R (TP1) 1:{rr:.2f}'
                lines.append(distance_line)
        if partial:
            from capitalguard.application.services.position_returns import active_partial_realized
            realized = active_partial_realized(rec)
            lines.append('')
            if realized is not None:
                lines.append(f"│ 💰 Realized on total: "
                             f"{_face_signed_pct(realized['realized_on_total_pct'])}")
            else:
                lines.append('│ 💰 Realized on total: Unproven')

    notes_line = _face_notes_line(rec)
    if notes_line:
        lines += ['', notes_line]
    tail = channel_line()
    if tail:
        lines += ['', tail]
    return '\n'.join(lines)


def _channel_decision_lines(rec, *, observed_quote: CardObservedQuote | None = None,
                            show_observed_price: bool = False) -> list[str]:
    status = _get_attr(rec, 'status')
    status = getattr(status, 'value', status)
    if status == 'CLOSED' and _terminated_before_entry(rec):
        state = 'أُلغيت قبل التفعيل'
    elif status == 'CLOSED' and any(_get_attr(e, 'event_type') == 'ADMINISTRATIVE_CLOSE' for e in rec.events or ()):
        state = 'إغلاق إداري دون نتيجة سوق'
    else:
        state = status_label_ar(status)
    # Same Arabic decision template whether or not an analysis link exists;
    # absence of the link changes the buttons only.  Identity is a qualified
    # reference or explicitly unavailable, never a manufactured row id.
    identity = display_ref_or_unavailable(getattr(rec, 'display_ref', None), getattr(rec, 'public_ref', None))
    identity_line = (f'المرجع: <code>{_h(identity)}</code>' if qualified_display_ref(identity)
                     else 'المرجع غير متاح')
    lines = [_build_header(rec, '', channel_decision=True), f'<b>{state}</b>', identity_line]
    if status != 'CLOSED' and (observed_quote is not None or show_observed_price):
        quote = _available_card_quote(rec, _get_attr(rec.asset, 'value', ''), observed_quote)
        if quote is not None:
            utc = quote.observed_at.astimezone(timezone.utc).strftime('%H:%M:%S UTC')
            price_line = f'السعر المرصود: {_channel_price(quote.price)} · رُصد <code>{utc}</code>'
            if status == 'ACTIVE' and not _has_plan_terms(rec):
                basis_entry = effective_entry(rec)
                entry = positive_price(_get_attr(basis_entry, 'value', basis_entry))
                change = price_return_pct(entry, quote.price, _get_attr(rec, 'side'), strict=True) if entry is not None else None
                if change is not None:
                    price_line += f' · تغيّر السعر من الدخول: <code>{change:+.2f}%</code> (غير محقّق)'
            lines.append(price_line)
        elif show_observed_price:
            lines.append('السعر المرصود: ⚪ غير متاح')
    if _has_plan_terms(rec):
        lines.append(_build_plan_strategy_block(rec, _read_card_entry_plan(rec), icons=False))
    else:
        lines += [f'سعر الدخول: {_channel_price(_get_attr(rec, "entry"))}',
                  f'وقف الخسارة: {_channel_price(_get_attr(rec, "stop_loss"))}']
    targets = _get_attr(rec, 'targets')
    values = getattr(targets, 'values', ()) or ()
    if values:
        lines.append('<b>الأهداف</b>')
        for n, target in enumerate(values, 1):
            price = target.get('price') if isinstance(target, dict) else _get_attr(target, 'price')
            raw_share = target.get('close_percent') if isinstance(target, dict) else _get_attr(target, 'close_percent')
            share = _to_decimal(raw_share, default=Decimal('-1'))
            quota = f'<code>{_plan_decimal_text(share)}%</code>' if share.is_finite() and 0 <= share <= 100 else 'غير متاحة'
            lines.append(f'الهدف {n}: {_channel_price(price)} · الحصة: {quota}')
    else:
        lines.append('لا أهداف مسجّلة.')
    return lines


def _record_aden_text(value) -> str | None:
    if not isinstance(value, datetime):
        return None
    aware = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    return (aware.astimezone(timezone.utc) + timedelta(hours=3)).strftime('%Y-%m-%d %H:%M:%S Aden')


def _record_leverage(rec) -> int | None:
    """Recorded leverage for the record depth; Spot never carries leverage."""
    if canonical_market(_get_attr(rec, 'market')) == SPOT:
        return None
    leverage = getattr(rec, 'leverage_x', None)
    return leverage if type(leverage) is int and 1 <= leverage <= 125 else None


def _record_entry_bases(rec) -> tuple[list[Decimal], str]:
    """Entry basis/bases the record can honestly name, never a substitute.

    A proven plan basis wins; an unproven weighted plan names its planned
    completion average as planned; a zone names both ends (a range, not one
    invented price); a corrupt plan yields no basis rather than falling back
    to the scalar entry. Scalar rows use the effective (activation) entry.
    """
    if _has_plan_terms(rec):
        plan = _read_card_entry_plan(rec)
        if plan is None:
            return [], 'أساس الدخول'
        _filled, basis, _funded, _cancelled, _held, _planned = _face_plan_state(rec, plan)
        if basis is not None and basis > 0:
            return [basis], 'أساس الدخول المثبت'
        if len(plan.legs) == 1 and plan.legs[0].price_to is not None:
            return [plan.legs[0].price, plan.legs[0].price_to], 'طرفا منطقة الدخول'
        if len(plan.legs) > 1:
            if not plan.weights_stated or not plan.planned_share:
                return [], 'أساس الدخول'
            average = sum((leg.price * leg.share for leg in plan.legs), Decimal(0)) / plan.planned_share
            return [average], 'متوسط الاكتمال المخطط'
        return [plan.legs[0].price], 'سعر الدخول المخطط'
    raw = effective_entry(rec)
    entry = positive_price(_get_attr(raw, 'value', raw))
    return ([entry], 'سعر الدخول الفعال') if entry is not None else ([], 'سعر الدخول الفعال')


def _record_initial_stop(rec) -> Decimal | None:
    """The initial stop only when the record proves it.

    An eligibility/creation record naming the stop proves it even after later
    moves. Without that, the current stop is the initial one only when no
    stop-changing evidence exists; a moved/trailing stop never poses as the
    initial risk denominator.
    """
    candidates: set[Decimal] = set()
    changed = bool(_get_attr(rec, 'profit_stop_active'))
    for event in getattr(rec, 'events', None) or ():
        kind = str(_get_attr(event, 'event_type') or '').upper()
        data = _get_attr(event, 'event_data')
        if kind in {'SL_UPDATED', 'SOURCE_SL_UPDATED', 'BREAK_EVEN', 'PROTECTION_UPDATED'}:
            changed = True
        if not isinstance(data, dict):
            continue
        if kind == 'RECOMMENDATION_AUDIT_ELIGIBLE' and data.get('schema') == 1 \
                and data.get('revision') == 1 and isinstance(data.get('terms'), dict):
            stop = positive_price(data['terms'].get('stop_loss'))
            if stop is not None:
                candidates.add(stop)
        elif kind in {'CREATED_PENDING', 'CREATED_ACTIVE'}:
            stop = positive_price(data.get('stop_loss') or data.get('stop'))
            if stop is not None:
                candidates.add(stop)
    if len(candidates) == 1:
        return next(iter(candidates))
    if candidates or changed:
        return None
    return positive_price(_get_attr(rec, 'stop_loss'))


def _record_r_line(rec, measured: Decimal | None) -> str:
    bases, label = _record_entry_bases(rec)
    stop = _record_initial_stop(rec)
    entry_changed = any(str(_get_attr(e, 'event_type') or '').upper() == 'ENTRY_UPDATED'
                        for e in getattr(rec, 'events', None) or ())
    if measured is None or len(bases) != 1 or stop is None or entry_changed \
            or label in {'متوسط الاكتمال المخطط', 'طرفا منطقة الدخول'}:
        return 'R: غير مثبت لغياب أساس دخول ومخاطرة وقف ابتدائي موثقين معاً.'
    stop_return = price_return_pct(bases[0], stop, _get_attr(rec, 'side'), strict=True)
    if stop_return is None or stop_return >= 0:
        return 'R: غير مثبت لغياب أساس دخول ومخاطرة وقف ابتدائي موثقين معاً.'
    return (f'R: <code>{measured / abs(stop_return):+.2f}R</code> · '
            f'أساسه مخاطرة الوقف الابتدائي من {label}')


def _record_duration_line(rec) -> str:
    starts = [getattr(rec, 'activated_at', None)]
    ends = [getattr(rec, 'closed_at', None)]
    for event in getattr(rec, 'events', None) or ():
        kind = str(_get_attr(event, 'event_type') or '').upper()
        when = getattr(event, 'event_timestamp', None)
        if kind == 'ACTIVATED':
            starts.append(when)
        elif kind in {'FINAL_CLOSE', 'SL_HIT', 'MANUAL_CLOSE'}:
            ends.append(when)

    def _aware(value):
        if not isinstance(value, datetime):
            return None
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)

    start = min((v for v in map(_aware, starts) if v is not None), default=None)
    end = max((v for v in map(_aware, ends) if v is not None), default=None)
    if start is None or end is None or end < start:
        return 'المدة Duration: غير مثبتة لغياب وقت تفعيل وإغلاق موثقين.'
    seconds = int((end - start).total_seconds())
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    parts = [f'{days}ي'] if days else []
    if hours or days:
        parts.append(f'{hours}س')
    if minutes or hours or days:
        parts.append(f'{minutes}د')
    if seconds or not parts:
        parts.append(f'{seconds}ث')
    return (f'المدة Duration: <code>{" ".join(parts)}</code> · '
            f'التفعيل <code>{_record_aden_text(start)}</code> · '
            f'الإغلاق <code>{_record_aden_text(end)}</code>')


def _record_target_percent_lines(rec) -> list[str]:
    events = getattr(rec, 'events', None) or ()
    if _terminated_before_entry(rec) or any(
            _get_attr(e, 'event_type') == 'ADMINISTRATIVE_CLOSE' for e in events):
        return []
    targets = _get_attr(rec, 'targets')
    values = getattr(targets, 'values', targets)
    if not isinstance(values, (tuple, list)) or not values:
        return []
    bases, label = _record_entry_bases(rec)
    if not bases:
        return ['نسب الأهداف من الدخول: غير مثبتة لغياب أساس دخول موثق.']
    lines = [f'<b>نسب الأهداف من {label}</b>']
    for n, target in enumerate(values[:20], 1):
        price = target.get('price') if isinstance(target, dict) else _get_attr(target, 'price')
        returns = sorted(
            value for value in (
                price_return_pct(base, positive_price(price), _get_attr(rec, 'side'), strict=True)
                if positive_price(price) is not None else None for base in bases)
            if value is not None)
        if not returns:
            lines.append(f'الهدف {n} TP{n}: النسبة غير مثبتة.')
        elif len(returns) == 1 or returns[0] == returns[-1]:
            lines.append(f'الهدف {n} TP{n}: <code>{returns[0]:+.2f}%</code>')
        else:
            lines.append(f'الهدف {n} TP{n}: من <code>{returns[0]:+.2f}%</code> '
                         f'إلى <code>{returns[-1]:+.2f}%</code>')
    return lines


def _recorded_close_lines(rec, *, declare_unavailable: bool = False, detail: bool = False) -> list[str]:
    """The one recorded-close presenter for the channel card and its analysis.

    A normally closed record shows its recorded close reason, last exit and
    price return (with basis) from the stored-result model alone; a piece the
    record does not hold is omitted on the clean channel card and declared
    unavailable only in the analysis depth. Administrative and pre-entry
    terminations carry no market result and render nothing here (their state
    line already says so); nothing is invented.
    """
    status = _get_attr(rec, 'status')
    status = getattr(status, 'value', status)
    events = getattr(rec, 'events', None) or ()
    if (status != 'CLOSED' or _terminated_before_entry(rec)
            or any(_get_attr(e, 'event_type') == 'ADMINISTRATIVE_CLOSE' for e in events)):
        return []
    from capitalguard.application.services.result_card_service import (
        recommendation_recorded_result, stored_result_card_model)
    result = recommendation_recorded_result(rec)
    model = stored_result_card_model(pnl_percentage=result['value'], pnl_basis=result['basis'],
                                     exit_price=_get_attr(rec, 'exit_price'), close_reason=_close_reason_of(rec),
                                     market=_get_attr(rec, 'market'),
                                     entry=_get_attr(rec, 'entry') if result['derive_allowed'] else None,
                                     side=_get_attr(rec, 'side') if result['derive_allowed'] else None)
    lines = []
    measured = _to_decimal(model['value'], default=None)
    if model['availability'] == 'MEASURED' and measured is not None:
        basis = f' · الأساس: {_h(model["basis_ar"])}' if detail else ''
        lines.append(f'النتيجة الكلية (عائد سعري Return): <code>{measured:+.2f}%</code>{basis}')
    elif declare_unavailable:
        lines.append('النتيجة الكلية: لا تتوفر نتيجة موثّقة في هذا السجل.')
    if model['close_reason_ar']:
        lines.append(f'سبب الإغلاق: {_h(model["close_reason_ar"])}')
    elif declare_unavailable:
        lines.append('سبب الإغلاق: لا يتوفر سبب إغلاق موثّق في هذا السجل.')
    if positive_price(model['exit_price']) is not None or declare_unavailable:
        lines.append(f'آخر سعر خروج مسجّل Last Exit: {_channel_price(model["exit_price"])}')
    if detail:
        # Record depth only: costs, R, theoretical margin and duration live
        # here (and in the private card), never on the channel face.
        proven = measured if model['availability'] == 'MEASURED' else None
        if proven is not None:
            lines.append('التكاليف: قبل الرسوم والتمويل والانزلاق — لم تُحتسب.')
            leverage = _record_leverage(rec)
            if leverage is not None:
                raw_margin = proven * leverage
                shown_margin = max(raw_margin, Decimal(-100))
                note = ' · تصفية محتملة عند بلوغ ‎-100%' if raw_margin <= Decimal(-100) else ''
                lines.append(f'العائد على الهامش Margin (نظري، {leverage}×): '
                             f'<code>{shown_margin:+.2f}%</code>{note}')
        lines.append(_record_r_line(rec, proven))
        lines.append(_record_duration_line(rec))
    return lines


def build_channel_decision_text(rec, *, observed_quote: CardObservedQuote | None = None,
                                show_observed_price: bool = False,
                                include_recorded_close: bool = False,
                                display_number: int | None = None,
                                channel_name: str | None = None,
                                channel_url: str | None = None,
                                corrected: bool = False) -> str:
    """The published channel card: face 2k, one presenter for every state.

    The observed quote never reaches the face (no current price on the
    channel card); the recorded result and its reason are always on a
    closed face, linked or not. Analysis depth stays behind its button.
    """
    return build_channel_face_text(
        rec, display_number=display_number, channel_name=channel_name,
        channel_url=channel_url, corrected=corrected)


def build_channel_analysis_text(rec, *, observed_quote: CardObservedQuote | None = None,
                                observed_quote_label: str = 'لقطة سعر عند التحرير') -> str:
    """The authorized source recommendation, without personal or management data."""
    from capitalguard.application.services.result_card_service import (
        recommendation_target_exit_evidence)

    lines = ['<b>تحليل التوصية المسجّلة</b>', *_channel_decision_lines(rec)]
    status = _get_attr(rec, 'status')
    status = getattr(status, 'value', status)
    events = getattr(rec, 'events', None) or ()
    administrative = any(_get_attr(e, 'event_type') == 'ADMINISTRATIVE_CLOSE' for e in events)
    if status == 'CLOSED' and not administrative and not _terminated_before_entry(rec):
        # Same recorded-close presenter as the channel card, with the
        # unavailable pieces declared instead of omitted.
        lines += _recorded_close_lines(rec, declare_unavailable=True, detail=True)
    else:
        lines.append('النتيجة الكلية وأساسها: لا توجد نتيجة كلية معروضة.')
    if status in {"ACTIVE", "CLOSED"} and not administrative and not _terminated_before_entry(rec):
        targets = _get_attr(rec, 'targets')
        levels = getattr(targets, 'values', targets)
        count = min(20, len(levels)) if isinstance(levels, (tuple, list)) else 0
        recorded = recommendation_target_exit_evidence(rec)
        if count:
            lines.append('<b>مخارج الأهداف المسجّلة Target Exits</b>')
            for n in range(1, count + 1):
                if n not in recorded:
                    lines.append(f'الهدف {n} TP{n}: لا حصة وسعر خروج موثقان.')
                else:
                    price, share = recorded[n]
                    lines.append(f'الهدف {n} TP{n}: {_channel_price(price)} · الحصة المسجّلة <code>{_plan_decimal_text(share)}%</code>')
            lines.append('هذه أحداث السجل، وليست إثبات تنفيذ في بورصة.')
        else:
            lines.append('مخارج الأهداف Target Exits: غير متاحة في السجل.')
    lines += _record_target_percent_lines(rec)
    remaining = _to_decimal(getattr(rec, 'open_size_percent', None), default=Decimal('-1'))
    if status == 'PENDING' or administrative or _terminated_before_entry(rec):
        size = 'لا مركز مفتوح'
    elif remaining.is_finite() and (status == 'ACTIVE' and 0 <= remaining <= 100 or status == 'CLOSED' and remaining == 0):
        size = f'<code>{_plan_decimal_text(remaining)}%</code> من الحجم الأصلي'
    else:
        size = 'غير متاح'
    lines.append(f'الحجم المتبقي: {size}')
    if _has_plan_terms(rec):
        basis = _recorded_plan_basis_line(rec)
        if basis:
            lines.append(basis.strip())
    else:
        entry, stop = (positive_price(_get_attr(rec, key)) for key in ('entry', 'stop_loss'))
        side = _get_attr(rec, 'side')
        if entry is not None and stop is not None:
            distance = price_return_pct(entry, stop, side, strict=True)
            if distance is not None:
                lines.append(f'مسافة وقف الخسارة من الدخول: <code>{abs(distance):.2f}%</code> · ليست نتيجة نهائية')
    # A stored edit-time snapshot is dated evidence, not a live quote: its
    # age does not invalidate it, its timestamp is shown in Aden time.
    quote = observed_quote if (status != 'CLOSED' and isinstance(observed_quote, CardObservedQuote)
                               and isinstance(observed_quote.observed_at, datetime)
                               and observed_quote.observed_at.utcoffset() is not None
                               and positive_price(observed_quote.price) is not None) else None
    lines.append(funded_basis_line_ar(rec))
    if quote is None and status != 'CLOSED':
        lines.append('Price: Unavailable · المصدر غير مسجل')
    if quote is not None:
        aden = (quote.observed_at.astimezone(timezone.utc) + timedelta(hours=3)).strftime('%Y-%m-%d %H:%M:%S Aden')
        lines.append(f'{observed_quote_label}: {_channel_price(quote.price)} · '
                     f'المصدر: {price_source_label_ar(quote.source, quote.market)} · '
                     f'<code>{aden}</code>')
        if status == 'ACTIVE' and not _has_plan_terms(rec):
            basis_entry = effective_entry(rec)
            entry = positive_price(_get_attr(basis_entry, 'value', basis_entry))
            change = price_return_pct(entry, quote.price, _get_attr(rec, 'side'), strict=True) if entry is not None else None
            if change is not None:
                lines.append(f'تغيّر السعر من الدخول إلى السعر المرصود: <code>{change:+.2f}%</code> · غير محقّق، وليس نتيجة إغلاق.')
    leverage = _record_leverage(rec)
    if leverage is not None:
        lines.append(f'الرافعة المسجّلة: <code>{leverage}×</code>')
        if status == 'PENDING':
            # Theoretical margin risk at the stop, in the pending record
            # only. A zone names a range; a stop that is not adverse to the
            # entry basis proves no risk figure and shows none.
            bases, _label = _record_entry_bases(rec)
            stop = positive_price(_get_attr(rec, 'stop_loss'))
            risks = []
            if stop is not None:
                for base in bases:
                    distance = price_return_pct(base, stop, _get_attr(rec, 'side'), strict=True)
                    if distance is not None and distance < 0:
                        risks.append(abs(distance) * leverage)
            if risks:
                shown = sorted(min(risk, Decimal(100)) for risk in risks)
                value = (f'{shown[0]:.2f}%' if shown[0] == shown[-1]
                         else f'{shown[0]:.2f}%–{shown[-1]:.2f}%')
                note = ' · تصفية محتملة عند بلوغ ‎-100%' if max(risks) >= Decimal(100) else ''
                lines.append(f'Margin risk at Stop (theoretical): <code>{value}</code>{note}')
    history = []
    for event in events:
        kind = _get_attr(event, 'event_type')
        if not isinstance(kind, str):
            continue
        if kind not in {'ACTIVATED', 'SL_HIT', 'PARTIAL', 'FINAL_CLOSE', 'ADMINISTRATIVE_CLOSE'} \
                and not re.fullmatch(r'TP[1-9][0-9]{0,2}_HIT', kind):
            continue
        label = event_label_ar(kind)
        when = getattr(event, 'event_timestamp', None)
        if label and isinstance(when, datetime) and when.utcoffset() is not None:
            history.append((when.astimezone(timezone.utc), label))
    if history:
        lines.append('<b>آخر الأحداث المسجّلة</b>')
        for when, label in sorted(history, reverse=True)[:3]:
            aden = when + timedelta(hours=3)
            lines.append(f'{label} · <code>{aden:%Y-%m-%d %H:%M:%S} Aden</code>')
    return '\n'.join(lines)


def _build_clean_timeline(rec: Recommendation) -> str:
    try:
        if not rec.events: return ""
        # Only show important events to keep card clean
        IMPORTANT = {"ACTIVATED", "SL_HIT", "PARTIAL", "FINAL_CLOSE", "MANUAL_CLOSE", "ADMINISTRATIVE_CLOSE"}
        meaningful = [e for e in rec.events
                      if getattr(e, 'event_type', '') in IMPORTANT
                      or re.fullmatch(r'TP[1-9][0-9]{0,2}_HIT', str(getattr(e, 'event_type', '')))]
        
        if not meaningful: return ""
        
        # Show last 3 events
        events = sorted(meaningful, key=lambda e: e.event_timestamp, reverse=True)[:3]
        
        lines = ["🕐 <b>آخر التحديثات:</b>"]
        for event in events:
            when = getattr(event, 'event_timestamp', None)
            if isinstance(when, datetime) and when.utcoffset() is not None:
                ts = when.astimezone(timezone.utc).strftime("%H:%M UTC")
            elif isinstance(when, datetime):
                ts = when.strftime("%H:%M (المنطقة الزمنية غير متاحة)")
            else:
                ts = "الوقت غير متاح"
            e_type = event_label_ar(getattr(event, 'event_type', ''))
            event_data = getattr(event, 'event_data', {}) or {}
            mode = mode_label_ar(event_data.get('mode')) if isinstance(event_data, dict) else None
            mode_suffix = f" · {mode}" if mode else ""

            crossing = scalar_event_clock(getattr(event, 'event_type', ''), event_data)
            plan_clock = plan_event_clock(event_data) if isinstance(event_data, dict) else None
            if plan_clock is not None:
                clock_text = (f"وقت الحدث `{_h(plan_clock['utc'])}` ({_h(plan_clock['basis_ar'])})"
                              f" · وقت الحفظ `{ts}`")
            elif isinstance(event_data, dict) and is_plan_event(event_data):
                clock_text = f"وقت الحدث غير مثبت · وقت الحفظ `{ts}`"
            elif crossing is None:
                clock_text = f"`{ts}`"
            elif crossing['status'] == 'OBSERVED':
                replay_label = ' · إعادة مرتبة' if crossing['source'] == 'ORDERED_REPLAY_AGGTRADE' else ''
                clock_text = f"وقت المكان `{_h(crossing['observed_at_utc'])}`{replay_label} · وقت الحفظ `{ts}`"
            else:
                clock_text = f"وقت العبور غير مثبت · وقت الحفظ `{ts}`"
            lines.append(f"▪️ {clock_text} {e_type}{mode_suffix}")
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
    channel_decision: bool = False,
    include_recorded_close: bool = False,
    display_number: int | None = None,
    channel_name: str | None = None,
    channel_url: str | None = None,
) -> str:
    """Build the trade card. With raise_on_error=True (public delivery) a build failure raises CardBuildError
    instead of returning the Arabic error placeholder, so an error card is never published."""
    try:
        if channel_decision:
            # Face 2k carries no current price; rendering it never reads a quote.
            setattr(rec, 'live_price', None)
            setattr(rec, 'live_price_observed_at', None)
            setattr(rec, 'live_price_source', None)
            return build_channel_decision_text(
                rec, display_number=display_number, channel_name=channel_name,
                channel_url=channel_url)
        symbol = _get_attr(rec.asset, 'value', 'SYMBOL')
        # Rendering never reads caches or a provider. A scalar price is not
        # proof of source, venue or age, and the entry is not a live quote.
        status = _get_attr(rec, 'status')
        live_quote = _available_card_quote(rec, symbol, observed_quote) if status != 'CLOSED' else None
        setattr(rec, 'live_price', _to_decimal(live_quote.price) if live_quote is not None else None)
        setattr(rec, 'live_price_observed_at', live_quote.observed_at if live_quote is not None else None)
        # Item 16: the quote's own recorded source travels with its price
        # and time so the card names the venue it was observed on.
        setattr(rec, 'live_price_source', live_quote.source if live_quote is not None else None)
        
        DIVIDER = "────────────────"
        parts = []
        
        # 1. Header (Symbol + Side + Leverage)
        parts.append(_build_header(rec, bot_username))
        source_badge, record_label = _record_identity(rec)
        parts.append(f"{source_badge}  •  {record_label}")
        if getattr(rec, "source_type", "") == "TRACKED_RECOMMENDATION":
            # Source identity is qualified or explicitly unavailable; stored
            # analyst/channel codes show only when they actually exist.
            source_ref = display_ref_or_unavailable(getattr(rec, "source_public_ref", None))
            segments = [f"🔗 <b>التوصية المصدر:</b> <code>{_h(source_ref)}</code>"]
            for code, prefix in ((getattr(rec, "source_analyst_code", None), "AN"),
                                 (getattr(rec, "channel_code", None), "CH")):
                qualified_code = qualified_owner_code(code, prefix)
                if qualified_code:
                    segments.append(_h(qualified_code))
            parts.append(" · ".join(segments))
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
            parts.append(f"\n🔍 <a href='{_h(link)}'><b>فتح التحليل</b></a>")
        
        return "\n".join(parts)
    except Exception as e:
        log.error("Card Error: error_type=%s", type(e).__name__)
        if raise_on_error:
            raise CardBuildError(type(e).__name__) from e
        return "📊 <b>تعذّر عرض البطاقة</b>"

# --- Review Function ---
def _quote_line_ar(quote, market) -> str | None:
    """Current price with its recorded source and Aden time, or None.

    ``quote`` is the price service's labelled quote dict (or a
    CardObservedQuote); a bare price without source/time declares the
    source unrecorded instead of inventing a venue.
    """
    if quote is None:
        return None
    get = (lambda key: quote.get(key)) if isinstance(quote, dict) \
        else (lambda key: getattr(quote, key, None))
    price = positive_price(get('price'))
    if price is None:
        return None
    source = price_source_label_ar(get('source'), get('market') or market)
    observed = get('observed_at')
    if isinstance(observed, str):
        try:
            observed = datetime.fromisoformat(observed)
        except ValueError:
            observed = None
    when = ''
    if isinstance(observed, datetime) and observed.utcoffset() is not None:
        aden = observed.astimezone(timezone.utc) + timedelta(hours=3)
        # Declared honestly: this stamp is when the price was read (the
        # read may serve a cache up to 10s old), not a market tick time.
        when = (f' · وقت القراءة: <code>{aden:%Y-%m-%d %H:%M:%S} Aden</code>'
                ' (وقت قراءة السعر، وقد يكون من كاش حتى 10 ثوانٍ؛ ليس وقت نبضة السوق)')
    return (f'السعر الحالي: <code>{_format_price_clean(price)}</code> · '
            f'المصدر: {source}{when}')


def build_review_text_with_price(draft: Dict[str, Any], preview_price: Optional[float] = None, *,
                                 notes_in_messages: bool = False, paper_only: bool = False,
                                 preview_quote=None) -> str:
    """The one preview: the published channel face literally (2k), with the
    Arabic action lines below it. MARKET is the named exception: its entry
    is the recorded venue price at confirmation, shown with its band and
    signed delta in the receipt. No second values-then-review form."""
    from types import SimpleNamespace
    is_market = str(draft.get('order_type')).upper() == 'MARKET'
    review = draft.get(REVIEW_KEY) if is_market else None
    card = review.get('preview') if isinstance(review, dict) else None
    entry = draft.get('entry')
    if is_market and isinstance(card, dict):
        entry = card.get('entry')
    targets = []
    for t in draft.get('targets') or []:
        if isinstance(t, dict):
            targets.append({'price': t.get('price'), 'close_percent': t.get('close_percent')})
    rec = SimpleNamespace(
        asset=draft.get('asset'), side=draft.get('side'),
        status='ACTIVE' if is_market else 'PENDING',
        order_type=str(draft.get('order_type') or 'LIMIT').upper(),
        market=draft.get('market') or (card.get('market') if isinstance(card, dict) else 'Futures'),
        entry=entry, stop_loss=draft.get('stop_loss'), targets=targets,
        leverage_x=draft.get('leverage_x'), notes=draft.get('notes'),
        open_size_percent=None, valid_until=draft.get('valid_until'),
        entry_plan_terms=draft.get('entry_plan_terms'),
        native_order_kind='PLAN' if draft.get('entry_plan_terms') is not None else None,
        events=(), exit_price=None, closed_at=None,
    )
    try:
        face = build_channel_face_text(rec)
    except Exception as exc:
        # A header-only fallback is not the channel face: claiming literal
        # publication over it, with normal publish buttons, would publish
        # something the analyst never saw. Fail visibly, publish nothing.
        raise CardBuildError(type(exc).__name__) from exc
    lines = ["🔎 <b>معاينة واحدة — وجه البطاقة كما سيُنشر بقيمه حرفياً</b>",
             "يُضاف عند التسليم فقط: رقم التوصية في القناة ورابط قناتها، "
             "لأنهما لا يوجدان قبل النشر.", "", face, "",
             "━━━━━━━━━━━━━━"]
    # Below the face only (face 2k carries no current price): the price
    # the analyst is deciding against, with source and time, and the
    # planned-capital basis with funded/unfunded declared.
    quote_line = _quote_line_ar(
        preview_quote if preview_quote is not None else
        ({'price': preview_price} if preview_price is not None else None),
        rec.market)
    if quote_line:
        lines.append(quote_line)
    lines.append(funded_basis_line_ar(rec))
    if draft.get('reading_source') == 'local_fallback':
        lines.append("⚠️ تعذّر مزوّد الذكاء فهذه قراءة أولية غير معتمدة — راجع كل قيمة قبل الاعتماد.")
    if is_market and isinstance(card, dict):
        band = card.get('market_entry_band') or {}
        lines.append(
            f"استثناء MARKET المعلن: الدخول سعر السوق المسجل عند التأكيد داخل نطاق "
            f"{_h(band.get('min'))} إلى {_h(band.get('max'))} (انزلاق مسموح {_h(card.get('market_slippage_pct'))}%)، "
            "ويصلك في إيصال النشر بسعره المسجل وفرقه بإشارة ونسبة.")
    notes = str(draft.get('notes') or '')
    if notes_in_messages:
        lines.append("📝 ملاحظاتك الطويلة محفوظة كاملة وتظهر في سجل التوصية، لا في وجه القناة ولا مشتتة هنا.")
    elif notes.strip():
        lines.append(f"📝 الملاحظات: {_h(notes[:300])}")
    if paper_only:
        lines.append("حالة ورقية: تُحفظ دون نشر في القنوات.")
    lines.append("تنتهي هذه المعاينة خلال 10 دقائق؛ بعدها تُحفظ مسودتك وتستأنفها بمعاينة جديدة دون إعادة إدخال.")
    return "\n".join(lines)


def closed_price_basis_lines(report: dict, *, html_mode: bool = False) -> list[str]:
    """One result disclosure for the existing hub and standalone personal-trades views."""
    from capitalguard.interfaces.telegram.presentation_adapter import _source_time_text

    safe = _h if html_mode else str
    def bold(value):
        return f"<b>{safe(value)}</b>" if html_mode else safe(value)

    names = {"WEIGHTED_EXITS": "مخارج موزونة Weighted Exits", "LEGACY_LAST_EXIT": "آخر خروج Last Exit",
             "EXITS_INCOMPLETE": "مخارج غير مكتملة Incomplete Exits"}
    sample = report.get("total_trades")
    sample_text = sample if isinstance(sample, int) and sample >= 0 else "غير متاح"
    window = report.get("closed_window") or {}
    first = _source_time_text(window["first"], aden=True) if window.get("first") else None
    last = _source_time_text(window["last"], aden=True) if window.get("last") else None
    time_label = f"{first} إلى {last}" if first and last else "غير متاحة"
    lines = [f"• صفقات شخصية مفعّلة ومغلقة بنتيجة: {bold(sample_text)}",
             f"• الفترة في السجل: {safe(time_label)} (مؤرّخة: {int(window.get('dated') or 0)})"]
    for group in report.get("basis_groups") or []:
        title = names.get(group.get("basis"), "أساس غير متاح")
        result = group["sum"] if group.get("sum") is not None else "لا نتيجة قابلة للجمع"
        note = "؛ مجموع المسجّل فقط، ليس عائداً كاملاً" if group.get("basis") == "EXITS_INCOMPLETE" else ""
        lines.append(f"• {title}: {bold(result)} (المقام: {int(group['count'])}{note})")
    lines.append("لا يُجمع اختلاف الأسس ولا تُعرض نسبة جودة من هذه الأعداد. النسب عائد سعري وليست عائد رأس مال.")
    return lines


# --- PortfolioViews ---
class PortfolioViews:
    @staticmethod
    def _basis_note(report: Dict[str, Any]) -> str:
        """Old (last-exit) and new (volume-weighted) closed trades are summed together; say so when both exist."""
        try:
            legacy = int(report.get("legacy_trades") or 0)
            incomplete = int(report.get("incomplete_trades") or 0)
            weighted = int(report.get("weighted_trades") or 0)
        except (TypeError, ValueError):
            return ""
        if legacy <= 0 and incomplete <= 0:
            return ""
        note = ""
        if legacy > 0:
            note += (f"<i>تشمل {legacy} صفقة أقدم مقيّمة بآخر خروج فقط (غير موزونة بالحجم)؛ "
                     f"و{weighted} موزونة بالحجم.</i>\n")
        if incomplete > 0:
            note += f"<i>{incomplete} صفقة مخارجها غير مكتملة خارج الملخص والمقام.</i>\n"
        return note

    @staticmethod
    async def render_hub(update: Update, user_name: str, report: Dict[str, Any],
                        active_count: int, watchlist_count: int, is_analyst: bool,
                        direct_active_count: int = 0, tracked_active_count: int = 0,
                        direct_watchlist_count: int = 0, tracked_watchlist_count: int = 0,
                        analyst_active_count: int = 0, analyst_watchlist_count: int = 0,
                        plan_personal_count: int = 0):
        try:
            from capitalguard.interfaces.telegram.keyboards import CallbackBuilder, CallbackNamespace
            header = f"📊 <b>محفظتي وصفقاتي · CapitalGuard</b>\nأهلاً، {_h(user_name)}."
            # One partition, named in full: direct + tracked + analyst-own
            # is exactly the button totals below (items 5+20).
            counter_lines = [
                f"📝 صفقاتي المباشرة: {direct_watchlist_count} بانتظار التفعيل، {direct_active_count} مفعّلة",
                f"📡 توصيات متابَعة: {tracked_active_count} مفعّلة، {tracked_watchlist_count} قيد المتابعة",
            ]
            if is_analyst or analyst_active_count or analyst_watchlist_count:
                counter_lines.append(
                    f"📈 توصياتي كمحلل: {analyst_active_count} مفعّلة، {analyst_watchlist_count} بانتظار التفعيل")
            if plan_personal_count:
                counter_lines.append(f"🧭 خطط منطقة شخصية خارج هذه القوائم: {plan_personal_count}")
            stats_card = "\n".join([
                "────────────────", "📈 <b>نتائج الصفقات المغلقة</b>",
                *closed_price_basis_lines(report, html_mode=True),
                *counter_lines,
                "────────────────", "<b>الوصول السريع</b>",
                "<i>العناصر تشمل الصفقات الشخصية والتوصيات المتابَعة وتوصياتك إن كنت محللاً.</i>",
            ])
            ns = CallbackNamespace.MGMT
            keyboard = [
                [InlineKeyboardButton(f"🚀 كل العناصر المفعّلة ({active_count})", callback_data=CallbackBuilder.create(ns, "show_list", "activated", 1))],
                [InlineKeyboardButton(f"👁️ كل عناصر المتابعة ({watchlist_count})", callback_data=CallbackBuilder.create(ns, "show_list", "watchlist", 1))],
                [InlineKeyboardButton(f"📝 سجل صفقاتي ({direct_active_count + direct_watchlist_count})", callback_data=CallbackBuilder.create(ns, "show_list", "direct", 1))],
                [InlineKeyboardButton(f"📡 التوصيات المتابَعة ({tracked_active_count + tracked_watchlist_count})", callback_data=CallbackBuilder.create(ns, "show_list", "tracked", 1))],
                [InlineKeyboardButton("📜 السجل", callback_data=CallbackBuilder.create(ns, "show_list", "history", 1))]
            ]
            if is_analyst:
                keyboard.append([InlineKeyboardButton("📈 لوحة المحلل", callback_data=CallbackBuilder.create(ns, "show_list", "analyst", 1))])
            keyboard.append([InlineKeyboardButton("🔄 تحديث", callback_data=CallbackBuilder.create(ns, "hub"))])
            text = f"{header}\n\n{stats_card}"
            if update.callback_query:
                await update.callback_query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.HTML)
            else:
                await update.effective_message.reply_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.HTML)
        except BadRequest as _exc: _log_swallowed(log, "ui_texts:455", _exc, level=logging.WARNING)
        except Exception as e: log.warning("Portfolio hub error: error_type=%s", type(e).__name__)

# --- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE ---
