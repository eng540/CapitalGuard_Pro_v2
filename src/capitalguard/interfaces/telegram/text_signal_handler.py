"""إنشاء توصية بإرسال نص (create-rec-by-text): analyst-only bridge from a typed/pasted signal
text to the existing /newrec review card.

Design (locked 2026-12-07, owner greenlight):
- One verified AI read per preview (same reader as the historical path); edits/approve never re-read.
- The preview card is unmistakably a preview: "معاينة فقط — لن يُنشر شيء قبل اعتمادك". Every field is
  shown exactly as read; missing values show "—"; nothing is pre-chosen (order_type and market must be
  picked explicitly) and Spot conflicts (SHORT, leverage) block approval at the card.
- The approve button is an ENTRY POINT of the existing "recommendation_creation" ConversationHandler
  (text_signal_approve_entry in conversation_handlers.py): it validates the preview token and freshness,
  re-validates every blocker, writes the COMPLETE draft (incl. order_type and market) and returns
  AWAITING_REVIEW, so the final review card, timeout machinery and Outbox publish are reused verbatim.
- Preview machinery is fully separate from the forward path: own renderer, own user_data key, own
  callback namespace "txtrec:" (no collision with pos/rec/exit/nav/pub/fwd_parse/save_template/mgmt).
- Non-analysts are untouched: the fork in unrecognized_text wraps ONLY the historical call and fails
  closed to it on any lookup error.
"""
import logging
import re
import os
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from html import escape as _h
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from telegram import Chat, InlineKeyboardButton, InlineKeyboardMarkup, MessageOriginChannel, Update, WebAppInfo
from .owner_web_app_menu import configured_web_app_origin
from telegram.ext import Application, ApplicationHandlerStop, CallbackQueryHandler, ContextTypes, MessageHandler, filters

log = logging.getLogger(__name__)
from capitalguard.application.services.correction_blockers import (  # noqa: E402,F401
    _correction_structure_blocker, _has_leverage, _is_forward, _is_spot,
    _level_blockers, _positive_decimal, _written_target_shares, correction_blockers,
)

PREVIEW_KEY = "txtsig_preview"
SAVED_DRAFT_KEY = "txtsig_saved_draft"  # persisted user_data: survives close/restart
PREVIEW_TTL_SECONDS = 600  # the signed-preview contract: 600 seconds, actor-bound
CALLBACK_PREFIX = "txtrec"
_VALUE_SAVES: set[str] = set()
_HANDOFF_CLAIMS: set[str] = set()  # one in-flight (then retired) handoff claim per draft pid, shared by bot and Web

_EDITABLE_FIELDS = ("asset", "side", "entry", "stop_loss", "targets", "leverage", "notes")
_FIELD_LABELS = {
    "asset": "الأصل", "side": "الاتجاه", "entry": "الدخول", "stop_loss": "الوقف",
    "targets": "الأهداف", "leverage": "الرافعة", "notes": "الملاحظات",
}
_ORDER_TYPES = ("LIMIT", "MARKET", "STOP_MARKET")
_MARKETS = ("Futures", "Spot")

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def _canonical_number(value):
    """Provider numbers arrive as Decimal, int, float, or formatted strings
    ("47,000", Arabic-Indic digits). Canonicalize the *form* only, never the
    value: an unparseable value is kept as-is so blockers name it honestly
    instead of a downstream Decimal check rejecting a good price."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        try:
            return Decimal(str(value))
        except ArithmeticError:
            return value
    if isinstance(value, str):
        from capitalguard.domain.value_objects import parse_grouped_decimal
        try:
            return parse_grouped_decimal(value)
        except ArithmeticError:
            # Ambiguous punctuation ("0,47") stays as written so the preview
            # blockers refuse it closed instead of reading it as 47.
            return value
    return value


def _canonical_share(value):
    if value in (None, ""):
        return None
    if isinstance(value, str):
        value = value.strip().removesuffix("%").removesuffix("٪").strip()
        if not value:
            return None
    return _canonical_number(value)


def _canonical_targets(targets):
    out = []
    for t in targets or []:
        if isinstance(t, dict):
            row = dict(t)
            if "price" in row:
                row["price"] = _canonical_number(row["price"])
            if "close_percent" in row:
                row["close_percent"] = _canonical_share(row["close_percent"])
            out.append(row)
        else:
            out.append(t)
    return out


def leverage_label(value) -> str:
    """One x only ("5x", "x5" and 5 all render "5x"); never collapse a range."""
    from capitalguard.interfaces.telegram.leverage_text import format_leverage_label
    return format_leverage_label(value)


# ---------- edit-prompt registry (reply-gated field edits) ----------
# A field edit is a REPLY to a specific prompt message. The registry keys (chat_id, prompt_message_id)
# to the preview pid and field, so the group-1 correction handler's filter matches ONLY those replies:
# plain typed text stays unowned (would_be_handled pin), and no conversation state is needed.
_EDIT_REGISTRY: Dict[tuple, Dict[str, Any]] = {}


def _register_edit_prompt(chat_id: int, message_id: int, pid: str, field: str) -> None:
    if len(_EDIT_REGISTRY) > 5000:  # lazy bound; entries are also removed on use/cancel/expiry
        _EDIT_REGISTRY.clear()
    _EDIT_REGISTRY[(chat_id, message_id)] = {"pid": pid, "field": field}


def _unregister_edit_prompt(chat_id: int, message_id: int) -> None:
    _EDIT_REGISTRY.pop((chat_id, message_id), None)


def preview_edit_in_progress(pid: str) -> bool:
    return (pid in _VALUE_SAVES or pid in _HANDOFF_CLAIMS
            or any(prompt.get("pid") == pid and prompt.get("saving") for prompt in _EDIT_REGISTRY.values()))


def claim_preview_handoff(pid: str) -> bool:
    """Atomically claim one draft version for handoff (no await between check and add, one event
    loop). Bot and Web share this claim, so two confirms of the same pid cannot both deliver and
    no edit is accepted while delivery runs. A successful claim stays retired with its pid."""
    if not pid or pid in _HANDOFF_CLAIMS:
        return False
    if len(_HANDOFF_CLAIMS) > 5000:
        _HANDOFF_CLAIMS.clear()  # retired pids of long-gone drafts; live drafts re-claim below
    _HANDOFF_CLAIMS.add(pid)
    return True


def release_preview_handoff(pid: str) -> None:
    """Release a claim after a failed handoff so the kept draft can be retried."""
    _HANDOFF_CLAIMS.discard(pid)


def _unregister_pid(pid: str) -> None:
    for key in [k for k, v in _EDIT_REGISTRY.items() if v.get("pid") == pid]:
        _EDIT_REGISTRY.pop(key, None)


class _PreviewEditReplyFilter(filters.UpdateFilter):
    def filter(self, update) -> bool:
        m = getattr(update, "message", None)
        r = getattr(m, "reply_to_message", None) if m else None
        return bool(r) and (m.chat_id, r.message_id) in _EDIT_REGISTRY


_PREVIEW_EDIT_REPLY = _PreviewEditReplyFilter()


# ---------- preview state ----------

def _entry_terms_from_levels(data: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """The reading's own weighted levels, in the preview's term shape.

    The AI reading carries a ladder as ``entry_levels``
    ({price, weight_pct}); the preview/plan contract speaks
    ``entry_terms`` ({price, weight}). Dropping the levels while keeping
    ``entry_kind=LADDER`` left a one-leg plan that could only refuse as
    "evidence source unavailable" with no approve button. This maps the
    stated levels exactly — an unstated weight stays None, never filled.
    """
    if data.get("entry_terms"):
        return None  # already in term shape; the spread below carries it
    levels = data.get("entry_levels")
    if not isinstance(levels, list) or len(levels) < 2:
        return None
    terms = []
    for level in levels:
        if not isinstance(level, dict) or level.get("price") in (None, ""):
            return None  # a malformed level voids the mapping, never a shortened ladder
        weight = level.get("weight_pct", level.get("weight", level.get("pct")))
        terms.append({"price": level["price"], "weight": None if weight in (None, "") else weight})
    return terms


def new_preview_state(raw_text: str, data: Dict[str, Any], message_id: Optional[int], message_date) -> Dict[str, Any]:
    """One preview per chat: the parsed reading, exactly as returned, plus explicit user choices
    (order_type/market start UNSET when the reading did not state them — never pre-chosen)."""
    level_terms = _entry_terms_from_levels(data)
    return {
        "pid": uuid.uuid4().hex[:12],
        "issued_at": datetime.now(timezone.utc).isoformat(),
        "raw_text": raw_text,
        "message_id": message_id,
        "message_date": message_date.astimezone(timezone.utc).isoformat() if message_date else None,
        "asset": data.get("asset"),
        "side": (str(data["side"]).upper() if data.get("side") else None),
        "entry": data.get("entry"),
        "stop_loss": data.get("stop_loss"),
        "stop_close": data.get("stop_close"),
        **{k: data[k] for k in ("entry_terms", "entry_unread", "unread_numbers", "stop_condition_unread", "stop_direction") if data.get(k)},
        **({"entry_terms": level_terms} if level_terms else {}),
        **({"reading_source": data["reading_source"]} if data.get("reading_source") else {}),
        **({"reader_failure": data["reader_failure"]} if data.get("reader_failure") else {}),
        "targets": list(data.get("targets") or []),
        "market": data.get("market"),          # as read; None => analyst must choose
        "leverage": data.get("leverage"),      # as read; None => no leverage line
        "entry_kind": data.get("entry_kind") or ("LADDER" if level_terms else None),
        **({"entry_high": data["entry_high"]} if data.get("entry_high") is not None else {}),
        "entry_note": data.get("entry_note"),  # range/ladder note, shown like the historical path
        "notes": (str(data["notes"]).strip() or None) if isinstance(data.get("notes"), str) else None,
        "order_type": None,                    # the typed preview installs source-proven order types below
        "awaiting_field": None,
    }


def build_preview_from_chart_levels(chart_levels: Dict[str, Any], plaus: Optional[Dict[str, Any]], message_id: Optional[int],
                                    message_date) -> Dict[str, Any]:
    """Draft preview from a chart-image levels read (the same reading the lab card shows). Nothing is guessed:
    a field is filled only from a level whose role word was PRINTED on the chart (LABELED), and only when that
    role appears once (entry/stop) so two candidates never pick a winner. Side, market and order type stay empty.
    Every other number is listed in the note as seen-but-unassigned; the analyst fills the rest with the edit
    buttons, and the card's blockers keep approval closed until every field is complete."""
    from decimal import InvalidOperation
    from capitalguard.application.services.chart_plausibility import normalize_chart_asset

    def _price(v):
        try:
            d = Decimal(str(v))
        except (InvalidOperation, ValueError):
            return None
        return d if d > 0 else None

    entries, stops, targets, unassigned = [], [], [], []
    for lvl in (chart_levels or {}).get("levels") or []:
        if not isinstance(lvl, dict):
            continue
        price = _price(lvl.get("price"))
        if price is None:
            continue
        labeled = lvl.get("level_class") == "LABELED"
        role = str(lvl.get("role"))
        if labeled and role == "entry":
            entries.append(price)
        elif labeled and role == "stop_loss":
            stops.append(price)
        elif labeled and role == "target":
            targets.append(price)
        else:
            unassigned.append(price)
    data: Dict[str, Any] = {"asset": normalize_chart_asset((chart_levels or {}).get("asset"))}
    if len(entries) == 1:
        data["entry"] = entries[0]
    else:
        unassigned.extend(entries)
    if len(stops) == 1:
        data["stop_loss"] = stops[0]
    else:
        unassigned.extend(stops)
    data["targets"] = [{"price": t, "close_percent": 0} for t in targets]
    preview = new_preview_state("", data, message_id, message_date)
    preview["source"] = "image"
    note = []
    if unassigned:
        note.append("أرقام شوهدت على الصورة دون وصف ولم تُعيَّن لأي حقل: " + "، ".join(format(p, "f") for p in unassigned))
    if plaus and plaus.get("status") == "FLAGGED":
        from capitalguard.application.services.chart_levels_card import _reason_line
        note.append(_reason_line(plaus))
    preview["entry_note"] = " | ".join(note) or None
    preview["notes"] = preview["entry_note"]  # seeds the draft notes; the analyst reviews them before approval
    return preview


def get_preview(context: ContextTypes.DEFAULT_TYPE) -> Optional[Dict[str, Any]]:
    return context.user_data.get(PREVIEW_KEY)


def clear_preview(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop(PREVIEW_KEY, None)


def preview_age_seconds(preview: Dict[str, Any]) -> Optional[float]:
    try:
        issued = datetime.fromisoformat(str(preview.get("issued_at")))
    except (TypeError, ValueError):
        return None
    return (datetime.now(timezone.utc) - issued).total_seconds()


def preview_is_fresh(preview: Dict[str, Any]) -> bool:
    age = preview_age_seconds(preview)
    return age is not None and age <= PREVIEW_TTL_SECONDS


def pid_matches(preview: Optional[Dict[str, Any]], pid: str) -> bool:
    return bool(preview) and str(preview.get("pid")) == str(pid)


# ---------- displayed-version binding (approval integrity, 2026-12-31) ----------
# A card approves exactly the content version it displayed. The digest of the
# approvable content is recorded per card message at send/re-render; an
# approve/confirm press from a card whose recorded version no longer matches
# the current preview (superseded, duplicate, or silently mutated) is refused
# server-side and that card is shown expired. Button removal is presentation;
# this check is the guarantee.

def _digest_value(value):
    number = _canonical_number(value)
    if isinstance(number, Decimal):
        return format(number.normalize(), "f") if number else "0"
    if isinstance(value, (list, tuple)):
        return [_digest_value(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_digest_value(v) for v in value), key=repr)
    if isinstance(value, dict):
        return {str(k): _digest_value(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    return value if value is None or isinstance(value, (str, int, float, bool)) else str(value)


# Every preview field the card displays, a blocker/gate reads, the entry
# plan or seeded draft carries, or the correction handoff proves. A change
# to any of them after display must refuse approval from that card
# (reviewer 19920/19926). Excluded by design, each with its own gate:
# pid/issued_at (identity + freshness), card_message_id/_card_versions
# (the binding itself), awaiting_field (transient edit routing, set after
# render by the edit buttons; never displayed, never acceptance).
_DIGEST_FIELDS = (
    "asset", "side", "market", "order_type", "order_type_chosen",
    "order_type_inferred", "entry", "entry_high", "entry_kind",
    "entry_terms", "entry_note", "entry_unread", "unread_numbers",
    "entry_market_conflict", "entry_market_source",
    "entry_resolved_from_market", "stop_loss", "stop_close",
    "stop_direction", "stop_condition_unread", "leverage", "notes",
    "shares_choice", "valid_until", "market_slippage_pct", "source",
    "market_observed_quote", "market_quote_unavailable", "core_review_refusal",
    "review_only", "edit_reason", "raw_text", "reading_source",
    "reader_failure", "inferred", "inference_notes", "inference_conflicts",
    "values_edited", "channel_info", "message_id", "message_date",
    "source_message_id", "original_source", "review_structure",
    "review_missing", "review_conflicts", "review_field_evidence",
    "review_market_resolution", "review_actor", "review_chat",
    "form_actor", "edit_batch_id", "prior_values", "target_channel_ids")


def preview_content_digest(preview: Dict[str, Any]) -> str:
    """Digest of every value the card displays and approval would seed."""
    import hashlib
    import json

    content = {key: _digest_value(preview.get(key)) for key in _DIGEST_FIELDS}
    content["targets"] = [
        {**{str(k): _digest_value(v) for k, v in t.items()},
         "close_percent": _digest_value(_canonical_share(t.get("close_percent")))}
        if isinstance(t, dict) else _digest_value(t)
        for t in preview.get("targets") or []]
    return hashlib.sha256(json.dumps(
        content, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        default=str).encode()).hexdigest()


def record_displayed_version(preview: Dict[str, Any], message_id, *, main: bool = True) -> None:
    """Bind one rendered card message to the content version it shows."""
    if type(message_id) is not int or message_id <= 0:
        return
    versions = preview.setdefault("_card_versions", {})
    versions[str(message_id)] = preview_content_digest(preview)
    if main:
        preview["card_message_id"] = message_id


def displayed_version_matches(preview: Optional[Dict[str, Any]], message_id) -> bool:
    """True only when the pressed card is a recorded rendering of the current
    content. The legacy fallback covers ONLY a preview that was never sent
    as a card (no card_message_id and no recorded version): it keeps its
    existing pid/freshness gates. A real card without a recorded version —
    e.g. persisted state surviving a restart that cleared conversations
    while user/chat/bot/callback state stayed, so the old card's handler
    starts again — is refused, never passed; likewise a callback carrying
    no pressed-card identity while a card exists (reviewer 19920/19926)."""
    if not preview:
        return False
    versions = preview.get("_card_versions")
    if not isinstance(versions, dict) or not versions:
        return not preview.get("card_message_id")
    if type(message_id) is not int:
        return False
    return versions.get(str(message_id)) == preview_content_digest(preview)


EXPIRED_CARD_TEXT = ("⌛ انتهت هذه البطاقة ولم يُنشر شيء منها. "
                     "استخدم أحدث بطاقة معاينة أسفل المحادثة، أو أعد إرسال النص.")


async def expire_pressed_card(query) -> None:
    """Show the pressed card expired and strip its buttons; best effort in
    two attempts — the server-side refusal stands even if both fail."""
    try:
        await query.edit_message_text(EXPIRED_CARD_TEXT, reply_markup=None)
        return
    except Exception as exc:
        log.debug("pressed card expiry edit failed: error_type=%s", type(exc).__name__)
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception as exc:
        log.debug("pressed card button strip failed: error_type=%s", type(exc).__name__)


# ---------- validation (shared by the card renderer and the approve entry: defense in depth) ----------







SHARES_CHOICES = ("as_written", "equal_separate", "manual")


def _share_decimal(target) -> Optional[Decimal]:
    """A stated share as Decimal, or None when absent/zero/invalid in any
    form the reader or an edit can produce (None, "", 0, "0", "0%", Decimal(0),
    Arabic digits). A textual zero is still zero, never a stated share."""
    if not isinstance(target, dict):
        return None
    value = _canonical_share(target.get("close_percent"))
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0 or value > 100:
        return None
    return value


def shares_unstated(preview: Dict[str, Any]) -> bool:
    """Target shares were not stated at all (every close_percent absent/zero
    in any form) and the source text does not prove written shares either."""
    targets = preview.get("targets") or []
    if not targets or _is_forward(preview) or preview.get("review_only") is True:
        return False
    if any(_share_decimal(t) is not None for t in targets):
        return False
    prices = [price for price in (_canonical_number(t.get("price")) if isinstance(t, dict) else None
                                  for t in targets) if isinstance(price, Decimal)]
    if len(prices) != len(targets):
        return False
    return bool(prices) and _written_target_shares(preview, prices) is None


def manual_shares_complete(preview: Dict[str, Any]) -> bool:
    """Manual completion is complete only when every target carries an
    explicit positive share the analyst entered, totalling at most 100.
    Choosing "manual" alone completes nothing."""
    targets = preview.get("targets") or []
    if not targets:
        return False
    shares = [_share_decimal(t) for t in targets]
    return all(v is not None for v in shares) and sum(shares, Decimal(0)) <= 100


def shares_choice_satisfied(preview: Dict[str, Any]) -> bool:
    choice = preview.get("shares_choice")
    if choice in ("as_written", "equal_separate"):
        return True
    if choice == "manual":
        return manual_shares_complete(preview)
    return False


# ---------- MARKET slippage-band early display (2027-01-01) ----------
# The band protection itself lives in Core preview and both confirmation
# boundaries (market_review_terms). The first editable Telegram preview
# used to show no band verdict at all, so the refusal first appeared at
# approve-press and the editable preview was already gone. The preview now
# carries a documented venue quote fetched from the same source Core
# preview uses (resolve_web_venue_quote over the creation service's own
# price/alert services), and preview_blockers runs the governing
# market_review_terms on it. This is early display only: Core preview and
# confirm still re-check on their own fresh/signed prices, unchanged.

MARKET_QUOTE_KEY = "market_observed_quote"
MARKET_QUOTE_UNAVAILABLE_KEY = "market_quote_unavailable"
_MARKET_BAND_MESSAGE = "نطاق الانزلاق يتجاوز الوقف أو أقرب هدف. عدّل الانزلاق أو مستويات الأسعار."


def _market_preview_market(preview: Dict[str, Any]) -> Optional[str]:
    return {"futures": "Futures", "spot": "Spot"}.get(
        str(preview.get("market") or "").strip().lower())


def _is_market_creation_preview(preview: Dict[str, Any]) -> bool:
    return (not _is_forward(preview) and preview.get("review_only") is not True
            and str(preview.get("order_type") or "").upper() == "MARKET")


def _quote_aden_stamp(raw_at) -> str:
    from datetime import timedelta

    try:
        moment = datetime.fromisoformat(str(raw_at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return ""
    if moment.tzinfo is None:
        return ""
    # Asia/Aden is UTC+3 year-round; a fixed offset avoids a tzdata dependency.
    return moment.astimezone(timezone(timedelta(hours=3))).strftime("%Y-%m-%d %H:%M:%S")


def _market_band_blockers(preview: Dict[str, Any]) -> List[str]:
    """Named slippage-band blocker for the first editable preview.

    Pure recompute from the stored documented quote, so every values save
    re-evaluates slippage/stop/targets edits immediately. A quote that was
    sought and not found (or that belongs to another asset/market) is a
    named blocker, never a silent approvable preview; a preview that never
    went through a fetch (no marker, no quote) keeps its other blockers
    only, and the approve entry fetches before it re-validates.
    """
    if not _is_market_creation_preview(preview):
        return []
    side = str(preview.get("side") or "").upper()
    stop = _positive_decimal(preview.get("stop_loss"))
    targets = [price for price in (
        _positive_decimal(t.get("price")) if isinstance(t, dict) else None
        for t in preview.get("targets") or []) if price is not None]
    if side not in ("LONG", "SHORT") or stop is None or not targets \
            or len(targets) != len(preview.get("targets") or []):
        return []  # missing/invalid levels are already named by their own blockers
    from capitalguard.domain.preview_binding import (
        MARKET_SLIPPAGE_INPUT_ERROR, PreviewBindingError, market_review_terms,
        market_slippage_pct)
    try:
        pct = market_slippage_pct(preview.get("market_slippage_pct"))
    except PreviewBindingError:
        return [MARKET_SLIPPAGE_INPUT_ERROR]
    quote = preview.get(MARKET_QUOTE_KEY)
    observed = _positive_decimal(quote.get("price")) if isinstance(quote, dict) else None
    if observed is not None and isinstance(quote, dict):
        from capitalguard.application.services.price_service import PriceService
        symbol = PriceService()._normalize_symbol(str(preview.get("asset") or ""))
        if str(quote.get("asset") or "").upper() != symbol \
                or quote.get("market") != _market_preview_market(preview):
            observed = None  # a quote for another asset/market proves nothing here
    if observed is None:
        if preview.get(MARKET_QUOTE_UNAVAILABLE_KEY) or isinstance(quote, dict):
            return ["لا يوجد سعر سوق موثّق وحديث الآن لفحص نطاق الانزلاق قبل الاعتماد، "
                    "فلم يُعتمد شيء. اضغط «اعتماد ومراجعة النشر» لتحديث السعر، "
                    "أو عدّل القيم من «تعديل القيم»."]
        return []
    try:
        market_review_terms(preview.get("market_slippage_pct"), observed, side, stop, targets)
    except PreviewBindingError as exc:
        if str(exc) != _MARKET_BAND_MESSAGE:
            return [str(exc)]
        span = observed * Decimal(pct) / 100
        nearest = min(targets) if side == "LONG" else max(targets)
        from capitalguard.interfaces.telegram.ui_texts import price_source_label_ar
        source = price_source_label_ar(quote.get("source"), quote.get("market"))
        stamp = _quote_aden_stamp(quote.get("observed_at"))
        when = f" · وقت القراءة: {stamp} بتوقيت عدن" if stamp else ""
        return [f"{_MARKET_BAND_MESSAGE} السعر المرصود {format(observed, 'f')} "
                f"(المصدر: {source}{when})، الانزلاق المسموح {pct}%، "
                f"النطاق {format(observed - span, 'f')}–{format(observed + span, 'f')}، "
                f"الوقف {format(stop, 'f')}، أقرب هدف {format(nearest, 'f')}. "
                "عدّل الانزلاق أو الوقف أو الأهداف من «تعديل القيم» في هذه المعاينة."]
    return []


async def refresh_market_quote(context, preview: Dict[str, Any], creation_service=None) -> None:
    """Fetch the documented venue quote Core preview itself would use.

    Same source, no new one: resolve_web_venue_quote over the creation
    service's price/alert services, exact asset (normalized as Core does)
    and exact market, cached_only=False. Failure is recorded as the named
    unavailable marker instead of silence. Without registered services
    (unit harnesses) nothing is marked; the live bot always registers
    them, and the approve entry refreshes before re-validating blockers.
    """
    if not _is_market_creation_preview(preview):
        preview.pop(MARKET_QUOTE_KEY, None)
        preview.pop(MARKET_QUOTE_UNAVAILABLE_KEY, None)
        return
    market = _market_preview_market(preview)
    asset = str(preview.get("asset") or "").strip()
    if not market or not asset:
        preview.pop(MARKET_QUOTE_KEY, None)
        preview.pop(MARKET_QUOTE_UNAVAILABLE_KEY, None)
        return  # asset/market choice blockers already name what is missing
    creation = creation_service
    if creation is None:
        services = getattr(context, "bot_data", None)
        services = services.get("services") if isinstance(services, dict) else None
        creation = services.get("creation_service") if isinstance(services, dict) else None
    if creation is None:
        return
    from capitalguard.application.services.price_service import PriceService
    from capitalguard.application.services.web_venue_quote import resolve_web_venue_quote
    symbol = PriceService()._normalize_symbol(asset)
    try:
        quote, remaining = await resolve_web_venue_quote(
            getattr(creation, "price_service", None),
            getattr(creation, "alert_service", None),
            symbol, market, cached_only=False)
    except Exception as exc:
        log.warning("market preview quote fetch failed: error_type=%s", type(exc).__name__)
        quote, remaining = None, 0
    if quote is not None and remaining:
        preview[MARKET_QUOTE_KEY] = {
            "price": format(quote.price, "f"), "source": quote.source,
            "asset": quote.symbol, "market": quote.market,
            "observed_at": quote.observed_at.isoformat(),
        }
        preview.pop(MARKET_QUOTE_UNAVAILABLE_KEY, None)
    else:
        preview.pop(MARKET_QUOTE_KEY, None)
        preview[MARKET_QUOTE_UNAVAILABLE_KEY] = True


def _market_quote_refresh_needed(preview: Dict[str, Any], changed: Dict[str, Any]) -> bool:
    """Whether a values save must fetch a fresh documented quote.

    The stored quote belongs to one asset/market/order type, so only a
    change to that identity (asset, market, or entering MARKET) fetches
    live — the same condition apply_preview_value_fields voids the quote
    on, compared on the final values so clue inference counts too. Every
    other save (stop, targets, slippage, notes, ...) recomputes the band
    blocker on the stored quote, exactly as a Web values save does; a
    save never fetches a fresh price just because values were saved.
    """
    if not _is_market_creation_preview(changed):
        return False
    return (str(changed.get("asset") or "").upper() != str(preview.get("asset") or "").upper()
            or _market_preview_market(changed) != _market_preview_market(preview)
            or str(preview.get("order_type") or "").upper() != "MARKET")


def preview_blockers(preview: Dict[str, Any]) -> List[str]:
    """Arabic, user-visible reasons the preview cannot be approved yet. Empty list = approvable."""
    blockers: List[str] = []
    missing = [lbl for key, lbl in (("asset", "الأصل"), ("side", "الاتجاه"), ("entry", "الدخول"),
                                    ("stop_loss", "الوقف"), ("targets", "الأهداف"))
               if preview.get(key) in (None, "", []) and (key != "entry" or _is_forward(preview)
                    or str(preview.get("order_type")).upper() != "MARKET")]
    if missing:
        blockers.append("حقول ناقصة: " + "، ".join(missing))
    if not preview.get("market") and not _is_forward(preview):
        blockers.append("اختر السوق (Futures أو Spot)")
    if not preview.get("order_type") and not _is_forward(preview):
        blockers.append("اختر نوع الطلب (LIMIT أو MARKET أو STOP_MARKET)")
    _terms = preview.get("entry_terms") or []
    _market_multi_named = False
    _stated_order = None
    _stated_multi = False
    if not _is_forward(preview):
        # Stated selector and stated level count from the author's own
        # structured text, independent of what the AI reading returned:
        # explicit MARKET with two written levels must impose the named
        # structure blocker whether the reading came back LIMIT (silent
        # conversion), without order_type, or agreeing MARKET with the
        # levels collapsed to one term (HOLD on e08ed932). Logic gate
        # only — it names the conflict for the analyst to settle in
        # «تعديل القيم», never rewrites the AI reading's order_type and
        # never infers an order type from the level count itself.
        try:
            from capitalguard.application.services.signal_text_facts import (
                explicit_market_and_order_type, stated_multiple_entry_levels)
            _raw_text = str(preview.get("raw_text") or "")
            _stated_order = explicit_market_and_order_type(_raw_text)[1]
            _stated_multi = stated_multiple_entry_levels(_raw_text)
        except Exception:
            _stated_order, _stated_multi = None, False
    _reading_order = str(preview.get("order_type") or "").upper()
    # The analyst's explicit order-type choice settles the stated
    # conflict (HOLD 19279): chosen LIMIT clears it with both levels
    # kept; a chosen MARKET still blocks, on the written levels too.
    _market_multi = not _is_forward(preview) and (len(_terms) > 1 or _stated_multi) and (
        _reading_order == "MARKET"
        or (_stated_order == "MARKET" and not preview.get("order_type_chosen")))
    if not _is_forward(preview) and not preview.get("order_type_chosen") \
            and _stated_order and _reading_order \
            and _stated_order != _reading_order and not _market_multi:
        blockers.append(
            f"نوع الطلب المكتوب صراحة {_stated_order} يخالف قراءة المعاينة "
            f"{_reading_order}؛ لم يُحوّل صامتاً. حسّم نوع الطلب من «تعديل القيم» "
            "أو صحّح النص قبل الاعتماد.")
    if _market_multi:
        # Explicit MARKET cannot carry multiple entry levels: a market
        # order fills once at the current price. Held, not finally
        # rejected: a first MARKET entry followed by additional LIMIT
        # levels is an owner design still to be decided (2026-12-31).
        # Until then the structure must be named and chosen, never
        # silently shown as plain LIMIT (HOLD 19168).
        _market_multi_named = True
        blockers.append(
            "MARKET مع أكثر من مستوى دخول يحتاج حسم بنية الدخول قبل الاعتماد: "
            "دخول أول MARKET ثم مستويات إضافية LIMIT تصميم لم يُعتمد بعد، "
            "فاختر مستوى واحداً مع MARKET أو نوع طلب محدداً للمستويات الموزونة.")
    if _is_spot(preview) and str(preview.get("side") or "").upper() == "SHORT":
        blockers.append("سبوت يدعم الاتجاه LONG فقط — عدّل الاتجاه أو السوق")
    if _is_spot(preview) and _has_leverage(preview):
        blockers.append("الرافعة للفيوتشر فقط — احذف الرافعة أو اختر Futures")
    if not _is_forward(preview) and _plan_needs_review(preview) and not _plan_source_configured(preview):
        _terms = preview.get("entry_terms") or []
        if len(_terms) > 1 and any(isinstance(t, dict) and t.get("weight") is None for t in _terms):
            blockers.append("حصة دخول غير مذكورة: اذكر حصة كل مستوى من «تعديل القيم» "
                            "(مثل 100@40 95@35 90@25، والمجموع لا يتجاوز 100% والباقي معلن غير ممول). "
                            "غير المذكورة ليست صفراً ولن تُستبدل.")
        elif not _market_multi_named and not (
                preview.get("entry_unread") or preview.get("unread_numbers")
                or preview.get("stop_condition_unread")):
            # The evidence label names only a truly unavailable source.
            # When a named unread blocker below already says why the plan
            # cannot be approved, the generic label would misstate the
            # cause (free text showed it, the structured template did not).
            blockers.append("مصدر الأدلة غير متاح لهذه الخطة. لم تُحوّل إلى دخول مفرد.")
        if preview.get("entry_unread"):
            blockers.append("بعض بنود الدخول غير مقروءة. أكّد الدخول صراحة قبل الإنشاء.")
        if preview.get("unread_numbers"):
            blockers.append("أرقام في النص لم تحملها القراءة: "
                            + "، ".join(str(n) for n in preview["unread_numbers"][:6])
                            + " — أكّد الخطة صراحة من «تعديل القيم» قبل الإنشاء.")
        if preview.get("stop_condition_unread"):
            blockers.append("شرط الوقف غير مقروء. أكّده صراحة قبل الإنشاء.")
    # Ambiguous punctuation is refused closed, never reinterpreted: a comma
    # is thousands grouping only in strict groups of three ("47,000");
    # "0,47" could be a decimal comma, so it must be rewritten, not read
    # as 47. (Plain invalid values keep their existing named blockers.)
    _numeric_fields = [preview.get("entry"), preview.get("stop_loss"),
                       preview.get("entry_high")]
    for _t in preview.get("targets") or []:
        if isinstance(_t, dict):
            _numeric_fields += [_t.get("price"), _t.get("close_percent")]
    for _term in preview.get("entry_terms") or []:
        if isinstance(_term, dict):
            _numeric_fields += [_term.get("price"), _term.get("price_to"),
                                _term.get("weight")]
    if any(isinstance(v, str) and any(sep in v.strip() for sep in (",", "_", "\u066c"))
           and not isinstance(_canonical_number(v), Decimal)
           for v in _numeric_fields if v not in (None, "")):
        blockers.append("رقم ملتبس الترقيم: الفاصلة تجميع آلاف فقط بصيغة مثل 47,000؛ "
                        "اكتب الكسر العشري بنقطة مثل 0.47 ثم أكّد. لم يُقرأ الرقم بمعنى آخر.")
    if preview.get("entry_market_conflict"):
        blockers.append("سعر السوق الحالي يناقض مستويات النص المكتوبة: "
                        f"{preview['entry_market_conflict']} — صحّح المستويات أو أدخل سعر دخول صريحاً قبل الاعتماد")
    blockers.extend(preview.get("inference_conflicts") or [])
    blockers.extend(_level_blockers(preview))
    blockers.extend(_market_band_blockers(preview))
    if preview.get("shares_choice") == "manual" and not manual_shares_complete(preview) \
            and not _is_forward(preview) and preview.get("review_only") is not True:
        blockers.append("اخترت إكمال الحصص يدوياً ولم تُدخلها بعد: اكتب حصة موجبة لكل هدف "
                        "من «تعديل القيم» (مجموعها لا يتجاوز 100%)، أو اختر «كما كُتبت» "
                        "أو «سيناريو متساوٍ منفصل». لن تُستبدل الحصص بـ0% و100% قبل إدخالك.")
    elif shares_unstated(preview) and not shares_choice_satisfied(preview):
        blockers.append("حصص الأهداف غير مذكورة: اختر صراحة من أزرار الحصص أسفل المعاينة "
                        "(كما كُتبت ببقية معلنة، أو سيناريو متساوٍ منفصل خارج المقام، أو إكمال يدوي). "
                        "لن تُستبدل الحصص بـ0% و100% قبل اختيارك.")
    return blockers


def _source_time_stamp(source: Dict[str, Any]) -> str:
    """Aden stamp of a sourced price: the candle's own open when known,
    else the message time — never relabelled as the candle minute."""
    from datetime import timedelta

    raw_at = source.get("candle_at") or source.get("at")
    if not raw_at:
        return ""
    try:
        moment = datetime.fromisoformat(str(raw_at).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    # Asia/Aden is UTC+3 year-round; a fixed offset avoids a tzdata dependency.
    stamp = moment.astimezone(timezone(timedelta(hours=3))).strftime("%Y-%m-%d %H:%M")
    return (f"افتتاح شمعتها {stamp} بتوقيت عدن" if source.get("candle_at")
            else f"وقت الرسالة {stamp} بتوقيت عدن")


def preview_warnings(preview: Dict[str, Any]) -> List[str]:
    """Non-blocking Arabic warnings shown on the card, never approval gates.

    Entry levels against the observed price already on the preview use
    the creation logic itself (``entry_side_valid``): a LIMIT level waits
    on the limit side (LONG at/below, SHORT at/above), while a
    STOP_MARKET breakout level sits ahead of the price (LONG above,
    SHORT below) and is correct there. The observed price is a candle
    price at its own time and may be stale for an old post, so a
    wrong-side level only warns — with the price's time shown — and
    creation re-checks against the live price. No price is fetched or
    invented here."""
    source = preview.get("entry_market_source")
    if not isinstance(source, dict) or _is_forward(preview):
        return []
    order = str(preview.get("order_type") or "").upper()
    side = str(preview.get("side") or "").upper()
    observed = _positive_decimal(source.get("price"))
    if observed is None or order not in ("LIMIT", "STOP_MARKET") \
            or side not in ("LONG", "SHORT"):
        return []
    levels = [p for p in (_positive_decimal(t.get("price"))
                          for t in preview.get("entry_terms") or []
                          if isinstance(t, dict)) if p is not None]
    if not levels:
        single = _positive_decimal(preview.get("entry"))
        levels = [single] if single is not None else []
    from capitalguard.application.services.activation_contract import entry_side_valid
    if not any(not entry_side_valid(side, order, p, observed) for p in levels):
        return []
    when = _source_time_stamp(source)
    observed_label = f"السعر المرصود {_fmt(observed)}" + (f" ({when})" if when else "")
    if order == "LIMIT":
        detail = (f"مستويات دخول LONG فوق {observed_label} ليست مستويات انتظار LIMIT دون السوق"
                  if side == "LONG" else
                  f"مستويات دخول SHORT دون {observed_label} ليست مستويات انتظار LIMIT فوق السوق")
    else:
        detail = (f"مستوى اختراق STOP_MARKET لشراء LONG عند {observed_label} أو دونه يفعّل فوراً، "
                  "لا ينتظر اختراقاً فوقه" if side == "LONG" else
                  f"مستوى اختراق STOP_MARKET لبيع SHORT عند {observed_label} أو فوقه يفعّل فوراً، "
                  "لا ينتظر اختراقاً دونه")
    return [f"تنبيه غير حاجز: {detail}. سعر الشمعة قد لا يكون السعر الحالي، "
            "والتحقق الحاسم عند الإنشاء بالسعر الحي؛ صحّح المستويات أو نوع الطلب إن لم تقصد ذلك."]


def _plan_needs_review(preview: Dict[str, Any]) -> bool:
    return (bool(preview.get("entry_terms") or preview.get("entry_unread") or preview.get("unread_numbers")
                 or preview.get("stop_condition_unread"))
            or preview.get("entry_high") not in (None, "")
            or str(preview.get("entry_kind") or "").upper() in {"LADDER", "ZONE"}
            or bool(preview.get("stop_close")))


def _plan_source_configured(preview: Dict[str, Any]) -> bool:
    from capitalguard.application.services.native_stage_b_recovery import LivePlanEvidenceRegistry
    from capitalguard.infrastructure.market.market_venue import spot_feed_enabled

    market = 'Spot' if _is_spot(preview) else 'Futures'
    if market == 'Spot' and not spot_feed_enabled():
        return False
    if str(preview.get('side') or '').upper() not in ('LONG', 'SHORT'):
        return False
    try:
        plan = canonical_entry_plan_from_preview(preview)
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        return False
    if not plan.weights_stated or any(leg.share <= 0 for leg in plan.legs):
        return False
    return LivePlanEvidenceRegistry.supported(market, plan.close_interval_ms)






def canonical_entry_plan_from_preview(preview: Dict[str, Any]):
    """Map the existing creation preview into Core terms without granting acceptance.

    The caller must still obtain an exact review revision and qualified evidence.
    No old history/follow flow or incomplete source may create a canonical plan.
    """
    from capitalguard.application.services.stop_close_evidence import normalize_stop_close
    from capitalguard.domain.entry_plan import EntryPlan

    if (_is_forward(preview) or preview.get("review_only") is True or preview.get("entry_unread")
            or preview.get("unread_numbers")
            or preview.get("stop_condition_unread") or str(preview.get("order_type")).upper() != "LIMIT"):
        raise ValueError("Entry terms or evidence are unavailable for this creation preview.")
    side = str(preview.get("side") or "").upper()
    direction = preview.get("stop_direction")
    if direction and direction != {"LONG": "BELOW", "SHORT": "ABOVE"}.get(side):
        raise ValueError("The written stop direction conflicts with the selected side.")
    terms = [dict(t) if isinstance(t, dict) else t for t in (preview.get("entry_terms") or [])]
    if not terms:
        terms = [{"price": preview.get("entry"), "price_to": preview.get("entry_high")}]
    if len(terms) == 1 and isinstance(terms[0], dict) and terms[0].get("price_to") is not None \
            and terms[0].get("weight") is None:
        terms[0]["weight"] = 100  # a zone is definitionally one 100% order
    if str(preview.get("entry_kind") or "").upper() == "LADDER" and len(terms) < 2:
        raise ValueError("All weighted entry terms must be present.")
    if str(preview.get("entry_kind") or "").upper() == "ZONE" and (len(terms) != 1 or not terms[0].get("price_to")):
        raise ValueError("Both range edges must be present.")
    interval_ms = None
    if preview.get("stop_close"):
        tf = normalize_stop_close(preview["stop_close"])
        if tf is None:
            raise ValueError("The stop timeframe is not representable.")
        interval_ms = int(tf[:-1]) * {"m":60_000, "h":3_600_000, "d":86_400_000}[tf[-1]]
    return EntryPlan.from_terms(terms, interval_ms, close_inclusive=direction is None)


def preserved_channel_ids(value) -> Optional[list]:
    """Normalize a preserved channel selection, or None when none was made.

    Absent (None) means no explicit selection exists and the declared
    default (all active linked channels) applies at the final review.
    A present selection — including an explicitly empty one — is the
    analyst's chosen audience and must survive save/resume exactly,
    never silently widen back to the default."""
    if value is None or isinstance(value, (str, bytes, dict)):
        return None
    try:
        return sorted({int(channel_id) for channel_id in value
                       if type(channel_id) is int or str(channel_id).lstrip("-").isdigit()})
    except TypeError:
        return None


def seed_draft_from_preview(preview: Dict[str, Any]) -> Dict[str, Any]:
    """The complete draft written into DRAFT_KEY by the approve entry point. order_type and market
    are always present (approval is blocked until both are chosen). leverage_x only when stated."""
    structured = _plan_needs_review(preview)
    if structured and not _plan_source_configured(preview):
        raise ValueError("An approved ordered evidence source is unavailable for this plan.")
    # Unstated shares stay exactly as written after the analyst's explicit
    # choice (as-written remainder / equal scenario outside the denominator /
    # manual completion). Nothing is substituted with 0%/100% here.
    if preview.get("shares_choice") == "manual" and not manual_shares_complete(preview):
        raise ValueError("حصص الأهداف اليدوية غير مكتملة: اكتب حصة موجبة لكل هدف قبل الاعتماد.")
    _targets = _canonical_targets(preview["targets"])
    for _t in _targets:
        # Draft targets travel into a JSON column: shares must be JSON
        # numbers (or null when unstated), never Decimal.
        _share = _t.get("close_percent")
        if isinstance(_share, Decimal):
            _t["close_percent"] = int(_share) if _share == _share.to_integral_value() else float(_share)
    draft: Dict[str, Any] = {
        "input_mode": "text_signal",
        "asset": str(preview["asset"]).strip().upper(),
        "side": str(preview["side"]).strip().upper(),
        "entry": _canonical_number(preview["entry"]),
        "stop_loss": _canonical_number(preview["stop_loss"]),
        "targets": _targets,
        "market": "Spot" if _is_spot(preview) else "Futures",
        "order_type": str(preview["order_type"]).strip().upper(),
    }
    if draft['order_type'] == 'MARKET':
        from capitalguard.domain.preview_binding import market_slippage_pct
        draft['market_slippage_pct'] = market_slippage_pct(preview.get('market_slippage_pct'))
    if structured:
        draft['entry_plan_terms'] = canonical_entry_plan_from_preview(preview).as_terms()
    if _has_leverage(preview):
        from capitalguard.interfaces.telegram.leverage_text import strict_leverage
        lev = strict_leverage(str(preview["leverage"]).lower().replace("x", ""))
        if lev is not None:
            draft["leverage_x"] = lev
    if preview.get("shares_choice") in SHARES_CHOICES:
        draft["shares_choice"] = preview["shares_choice"]
    if preview.get("notes"):
        draft["notes"] = preview["notes"]
    if preview.get("valid_until"):
        draft["valid_until"] = preview["valid_until"]
    preserved_channels = preserved_channel_ids(preview.get("target_channel_ids"))
    if preserved_channels is not None:
        draft["target_channel_ids"] = set(preserved_channels)
    if preview.get("reading_source"):
        # Display-only provenance for the private confirm card; the signed
        # preview hash covers financial fields only, never this key.
        draft["reading_source"] = preview["reading_source"]
    return draft


# ---------- rendering ----------

def _fmt(value: Any) -> str:
    if value in (None, "", []):
        return "غير مذكور في النص"
    if isinstance(value, (int, float, Decimal)):
        # Trailing zeros are noise ('1422.10000000' from a Decimal column); normalize() drops them, 'f' avoids exponents.
        return _h(format(Decimal(str(value)).normalize(), "f"))
    return _h(str(value))


def _fmt_targets(targets: List[Dict[str, Any]]) -> str:
    if not targets:
        return "—"
    parts = []
    for t in targets:
        pct = _canonical_share(t.get("close_percent"))
        # A written 0 is a stated share and shows as 0%; only an absent
        # share (None/"") carries no tag.
        tag = f" ({_fmt(pct)}%)" if isinstance(pct, Decimal) else ""
        parts.append("\u2066" + _fmt(t.get("price")) + tag + "\u2069")
    return "، ".join(parts)


def _funded_basis_preview_line(preview: Dict[str, Any]) -> str:
    """Planned-capital basis on the editable preview itself.

    The final review card and channel face already declare planned /
    unfunded, but the first editable preview showed only the leg weights:
    a partial weighted plan (e.g. 40+35+10) never told the analyst the
    remaining 15% is declared unfunded on planned capital before approval.
    Unstated weights and a single entry declare their share unrecorded
    instead of inventing 100%; a zone is one 100% order by contract.
    """
    terms = [t for t in (preview.get("entry_terms") or [])
             if isinstance(t, dict) and t.get("price") not in (None, "")]
    if terms:
        if len(terms) == 1 and terms[0].get("price_to") not in (None, ""):
            zone_weight = terms[0].get("weight")
            if zone_weight in (None, "") or _canonical_number(zone_weight) == Decimal(100):
                return ("أساس رأس المال المخطط: المخطط <code>100%</code> · "
                        "غير الممول المعلن <code>0%</code> (منطقة: أمر واحد عند أول حافة).")
            return ("أساس رأس المال المخطط: حصة المنطقة المكتوبة غير صالحة "
                    "(المنطقة أمر واحد 100% عند أول حافة) — صحّحها قبل الاعتماد؛ "
                    "لا يُعلن ممول/غير ممول قبل الحسم.")
        weights = [_canonical_number(t.get("weight")) for t in terms]
        if any(not isinstance(w, Decimal) or not w.is_finite() for w in weights):
            return ("أساس رأس المال المخطط: حصص الدخول غير مذكورة، "
                    "فالممول/غير الممول غير معلن ولا يُفترض.")
        planned = sum(weights, Decimal(0))
        if planned > Decimal(100):
            return (f"أساس رأس المال المخطط: المخطط <code>{_fmt(planned)}%</code> "
                    "يتجاوز 100% — صحّح الحصص قبل الاعتماد.")
        return (f"أساس رأس المال المخطط: المخطط <code>{_fmt(planned)}%</code> · "
                f"غير الممول المعلن <code>{_fmt(Decimal(100) - planned)}%</code>، "
                "بلا تطبيع؛ النتيجة على رأس المال المخطط.")
    if preview.get("entry_high") not in (None, ""):
        return ("أساس رأس المال المخطط: المخطط <code>100%</code> · "
                "غير الممول المعلن <code>0%</code> (منطقة: أمر واحد عند أول حافة).")
    return ("أساس الدخول: دخول مفرد · حصة الدخول غير مذكورة في السجل، "
            "فلا يُفترض ممول/غير ممول؛ النتيجة على سعر الدخول المعلن.")


def _review_actor_matches(preview, actor, message) -> bool:
    return (getattr(actor, "id", None) == preview.get("review_actor")
            and preview.get("review_actor") is not None
            and getattr(message, "chat_id", None) == preview.get("review_chat")
            and getattr(getattr(message, "chat", None), "type", None) == "private")








def _candle_market_label(market: Any) -> str:
    return {"FUTURES": "العقود الآجلة Futures", "SPOT": "فوري Spot"}.get(
        str(market or "").strip().upper(), "غير مذكور")


def _candle_entry_conflicts(preview: Dict[str, Any], resolved: Dict[str, Any]) -> List[str]:
    """Why a post-time candle price must NOT be recorded as this preview's entry.

    The historical path already refuses a candle price that contradicts the plan
    (FinancialConsistencyService at fill time); the preview fill did not, so a
    SHORT zone written near 3000 was displayed with a real 1479.10 candle entry
    under targets of 2900/2800/2700. Only the candle-versus-reading relations
    are judged here — target ordering/shares stay with the existing blockers,
    and a partial reading (missing side/stop/targets) is not declared
    contradictory on evidence it does not carry."""
    price = _positive_decimal(resolved.get("price"))
    if price is None:
        return ["سعر الشمعة غير صالح"]
    reasons: List[str] = []
    stated_market = str(preview.get("market") or "").strip().upper()
    candle_market = str(resolved.get("market") or "").strip().upper()
    if stated_market and candle_market and stated_market != candle_market:
        reasons.append(
            f"سوق الشمعة {_candle_market_label(candle_market)} يختلف عن سوق النص "
            f"{_candle_market_label(stated_market)}")
    side = str(preview.get("side") or "").upper()
    shown = _fmt(price)
    targets = [t for t in (_positive_decimal(t.get("price")) if isinstance(t, dict)
                           else _positive_decimal(t) for t in preview.get("targets") or [])
               if t is not None]
    stop = _positive_decimal(preview.get("stop_loss"))
    if side == "SHORT":
        if any(t >= price for t in targets):
            reasons.append(
                f"أهداف البيع SHORT ({'، '.join(_fmt(t) for t in targets)}) ليست دون "
                f"السعر الحالي {shown}، وهدف البيع يجب أن يكون دون الدخول")
        if stop is not None and stop <= price:
            reasons.append(
                f"وقف البيع SHORT {_fmt(stop)} ليس فوق السعر الحالي {shown}، "
                "ووقف البيع يجب أن يكون فوق الدخول")
    elif side == "LONG":
        if any(t <= price for t in targets):
            reasons.append(
                f"أهداف الشراء LONG ({'، '.join(_fmt(t) for t in targets)}) ليست فوق "
                f"السعر الحالي {shown}، وهدف الشراء يجب أن يكون فوق الدخول")
        if stop is not None and stop >= price:
            reasons.append(
                f"وقف الشراء LONG {_fmt(stop)} ليس دون السعر الحالي {shown}، "
                "ووقف الشراء يجب أن يكون دون الدخول")
    # The written far edge of a zone may sit above the current price (SHORT zone
    # up to 3083) or below it (SHORT zone down to 2950): neither contradicts by
    # itself. It contradicts only when it crosses the stop or the nearest target.
    zone_edge = _positive_decimal(preview.get("entry_high"))
    if zone_edge is not None and side == "SHORT" and (
            (stop is not None and zone_edge >= stop) or (targets and zone_edge <= max(targets))):
        reasons.append(
            f"حد منطقة الدخول المكتوب {_fmt(zone_edge)} يعبر وقف البيع أو أقرب أهدافه، "
            "فالمنطقة كما قُرئت غير متسقة")
    if zone_edge is not None and side == "LONG" and (
            (stop is not None and zone_edge <= stop) or (targets and zone_edge >= min(targets))):
        reasons.append(
            f"حد منطقة الدخول المكتوب {_fmt(zone_edge)} يعبر وقف الشراء أو أقرب أهدافه، "
            "فالمنطقة كما قُرئت غير متسقة")
    return reasons


def _entry_market_source_line(preview: Dict[str, Any]) -> Optional[str]:
    """Arabic provenance for a candle-filled (or candle-refused) entry: symbol,
    the candle's own market — named explicitly, never silently the Futures-then-
    Spot fill order — interval, candle time in Aden time, price, and that the
    number is not from the text."""
    source = preview.get("entry_market_source")
    if not isinstance(source, dict) or source.get("price") in (None, ""):
        return None
    from datetime import timedelta

    when = ""
    # candle_at is the chosen candle's own open; at is the post time and must
    # never be relabelled as the candle minute (a 17:19:37 post takes the
    # 17:20 candle). Without candle_at the line says post time, honestly.
    raw_at = source.get("candle_at") or source.get("at")
    if raw_at:
        try:
            moment = datetime.fromisoformat(str(raw_at).replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            # Asia/Aden is UTC+3 year-round; a fixed offset avoids a tzdata dependency.
            stamp = moment.astimezone(timezone(timedelta(hours=3))).strftime("%Y-%m-%d %H:%M")
            when = (f" افتتاحها {stamp} بتوقيت عدن" if source.get("candle_at")
                    else f" وقت الرسالة {stamp} بتوقيت عدن")
        except ValueError:
            when = ""
    symbol = _fmt(source.get("asset") or preview.get("asset"))
    interval = _h(str(source.get("interval") or "1m"))
    label = "مصدر السعر الحالي المفحوص" if preview.get("entry_market_conflict") else "مصدر سعر الدخول"
    return (f"ℹ️ {label}: <b>{symbol}</b> · سوق الشمعة: "
            f"<b>{_candle_market_label(source.get('market'))}</b> · شمعة {interval}{when} · "
            f"السعر <code>{_fmt(source.get('price'))}</code> — مأخوذ من سعر السوق وقت الرسالة، "
            "وليس من النص.")



def _implied_side(preview: Dict[str, Any]) -> Optional[str]:
    """Direction the written prices themselves prove: stop on one side of every
    written entry reference and all targets on the other. None when the levels
    do not decide — no value is ever inferred without its clue."""
    # A candle-filled entry is the market's number, never the text's: it cannot
    # serve as the written reference a side is inferred against.
    refs = [None if preview.get("entry_resolved_from_market")
            else _positive_decimal(preview.get("entry")),
            _positive_decimal(preview.get("entry_high"))]
    refs += [_positive_decimal(t.get(k)) for t in preview.get("entry_terms") or []
             if isinstance(t, dict) for k in ("price", "price_to")]
    refs = [r for r in refs if r is not None]
    stop = _positive_decimal(preview.get("stop_loss"))
    targets = [t for t in (_positive_decimal(t.get("price")) if isinstance(t, dict)
                           else _positive_decimal(t) for t in preview.get("targets") or [])
               if t is not None]
    if not refs or stop is None or not targets:
        return None
    if stop > max(refs) and all(t < min(refs) for t in targets):
        return "SHORT"
    if stop < min(refs) and all(t > max(refs) for t in targets):
        return "LONG"
    return None


def _apply_clue_inference(preview: Dict[str, Any]) -> None:
    """Deterministic inference after the reading, announced on the card.

    Every inferred value is tagged with its clue and never presented as stated
    in the text; no clue, no value. SHORT is Futures because Spot here is
    long-only; leverage is Futures; target/stop direction against the written
    entry decides a missing side, confirms a stated one, or exposes its
    conflict without overwriting it; a current-price entry is a present entry,
    not a distant LIMIT. A decisive clue repairs the card and says so, instead
    of leaving a broken card asking for what the clues already prove."""
    inferred = dict(preview.get("inferred") or {})
    notes: List[str] = []
    conflicts: List[str] = []
    implied = _implied_side(preview)
    # An inferred value lives only while its clue lives: editing the entry to a
    # typed LIMIT retires an inferred MARKET order, turning SHORT into LONG
    # without leverage retires a Futures market inferred from SHORT, and levels
    # that no longer prove an inferred side retire or correct that side.
    if "side" in inferred and implied != str(preview.get("side") or "").upper():
        if implied:
            preview["side"] = implied
        else:
            preview["side"] = None
            inferred.pop("side", None)
    if "market" in inferred and str(preview.get("side") or "").upper() != "SHORT" \
            and not _has_leverage(preview):
        preview["market"] = None
        inferred.pop("market", None)
    if "order_type" in inferred and str(preview.get("entry_kind") or "").upper() != "MARKET":
        preview["order_type"] = None
        inferred.pop("order_type", None)
    side = str(preview.get("side") or "").upper()
    if implied and not side:
        preview["side"] = side = implied
        inferred["side"] = "اتجاه الوقف والأهداف مقابل الدخول المكتوب"
    elif implied and side and implied != side:
        conflicts.append(
            f"الاتجاه المذكور {side} يناقض قرينة الأسعار: الوقف والأهداف مقابل الدخول "
            f"تشير إلى {implied} — لم يُغيَّر الاتجاه المذكور، صحّح أحدهما")
    elif implied and side == implied and "side" not in inferred:
        notes.append(f"الاتجاه {side} مؤكد بقرينة الأسعار: الوقف والأهداف مقابل الدخول المكتوب.")
    if not preview.get("market"):
        clues = []
        if side == "SHORT":
            clues.append("الاتجاه بيع SHORT وفوري Spot في نظامنا شراء فقط")
        if _has_leverage(preview):
            clues.append("وجود رافعة Leverage")
        if clues:
            preview["market"] = "Futures"
            inferred["market"] = " و".join(clues)
    elif _is_spot(preview) and (side == "SHORT" or _has_leverage(preview)):
        conflicts.append(
            "السوق المذكور فوري Spot يناقض قرينة قاطعة: "
            + ("بيع SHORT" if side == "SHORT" else "وجود رافعة Leverage")
            + " للعقود الآجلة Futures فقط — صحّح السوق أو الاتجاه/الرافعة")
    kind = str(preview.get("entry_kind") or "").upper()
    if kind in {"MARKET", "ZONE"} and preview.get("entry") in (None, ""):
        notes.append("الدخول «من السعر الحالي» دخول حاضر بالسعر الحالي، لا أمر LIMIT بعيد.")
        if kind == "MARKET" and not preview.get("order_type"):
            preview["order_type"] = "MARKET"
            inferred["order_type"] = "الدخول بالسعر الحالي"
    preview["inferred"] = inferred
    preview["inference_notes"] = notes
    preview["inference_conflicts"] = conflicts


def _reevaluate_candle_entry(preview: Dict[str, Any]) -> None:
    """After any edit, the candle verdict is recomputed against the current
    levels: a refusal never cites deleted targets, and levels corrected into
    consistency accept the same sourced price instead of a stale alert."""
    source = preview.get("entry_market_source")
    if not isinstance(source, dict) or source.get("price") in (None, ""):
        return
    conflicts = _candle_entry_conflicts(preview, source)
    if conflicts:
        preview["entry"] = None
        preview.pop("entry_resolved_from_market", None)
        preview["entry_market_conflict"] = "؛ ".join(conflicts)
    else:
        preview["entry"] = source["price"]
        preview["entry_resolved_from_market"] = True
        preview.pop("entry_market_conflict", None)


_READER_FAILURE_AR = {
    "AI_PROVIDER_UNAVAILABLE": "مزود الذكاء غير متاح مؤقتاً",
    "AI_PROVIDER_RATE_LIMITED": "مزود الذكاء مقيد المعدل مؤقتاً",
    "AI_DEADLINE": "انتهت مهلة قراءة الذكاء",
    "AI_MALFORMED_OUTPUT": "جواب الذكاء غير صالح الشكل",
    "AI_UNUSABLE_DATA": "قراءة الذكاء غير قابلة للاستعمال",
    "AI_NO_SIGNAL": "الذكاء لم ير خطة في النص",
    "AI_NO_SIGNAL_SUSPECT": "الذكاء لم ير خطة رغم مفردات خطة في النص",
    "AI_MULTIPLE_SIGNALS": "النص يحمل أكثر من خطة",
    "AI_NOT_CONFIGURED": "قارئ الذكاء غير مهيأ",
}


def render_preview_card(preview: Dict[str, Any]) -> str:
    side = str(preview.get("side") or "").upper()
    icon = "🟢" if side == "LONG" else "🔴" if side == "SHORT" else "⚪"
    entry = _fmt(preview.get("entry"))
    if preview.get("order_type") != "MARKET" and preview.get("entry") in (None, "") and str(preview.get("entry_kind") or "").upper() in {"MARKET", "ZONE"}:
        entry = "بالسعر الحالي (لم يُحدَّد رقم)"
    fwd = _is_forward(preview)
    review_only = preview.get("review_only") is True
    structure = preview.get("review_structure") or {} if review_only else {}
    ladder = any(code == "MULTI_ENTRY" for code, _ in structure.get("issues") or [])
    weighted_levels = structure.get("entry_levels") or []
    weighted_line = " | ".join(
        f"<code>{_fmt(level.get('price'))}</code> ({_fmt(level.get('weight_pct'))}%)"
        for level in weighted_levels if isinstance(level, dict))
    conditional_stop = bool(structure.get("stop_close_frames"))
    terms = preview.get("entry_terms") or []
    if terms and not fwd and not review_only:
        entry = " | ".join(
            _fmt(term.get("price"))
            + (f"–{_fmt(term['price_to'])}" if term.get("price_to") is not None else "")
            + (f" ({_fmt(term['weight'])}%)" if term.get("weight") is not None else "")
            for term in terms
        )
    elif preview.get("entry_high") is not None and not fwd and not review_only:
        entry += f" | {_fmt(preview['entry_high'])}"
    close = preview.get("stop_close") if not fwd else None
    stop = _fmt(preview.get('stop_loss'))
    historical_labels = fwd or review_only
    stop_label = "وقف الخسارة \u2066Stop Loss\u2069" if historical_labels else "الوقف"
    stop_line = f"{stop_label}: <code>{stop}</code>"
    market_label = _fmt(preview.get("market"))
    side_label = _fmt(preview.get("side"))
    if historical_labels:
        from capitalguard.interfaces.telegram.presentation_adapter import _historical_market_label
        market_label = _historical_market_label(preview.get("market"))
        side_label = {"LONG": "شراء \u2066LONG\u2069", "SHORT": "بيع \u2066SHORT\u2069"}.get(side, "غير محدد")
    if not fwd and preview.get("stop_condition_unread"):
        stop_line += " (شرط الوقف غير مقروء)"
    if close:
        direction = {"BELOW":"دون", "ABOVE":"فوق"}.get(preview.get("stop_direction"))
        if not direction:
            direction = "دون" if side == "LONG" else "فوق" if side == "SHORT" else None
        stop_line = f"الوقف: إغلاق شمعة {_fmt(close)} {direction or 'عند المستوى'} <code>{stop}</code>"
    lines = [
        ("🔎 <b>معاينة تصحيح القراءة — أكّد القيم لمتابعة المحاكاة</b>" if review_only else "🔎 <b>معاينة رسالة محوّلة — «متابعة» تتبّعها فقط ولا تنشر شيئًا</b>" if fwd
         else "🔎 <b>معاينة فقط — لن يُنشر شيء قبل اعتمادك</b>"),
        *([f"📣 القناة: <b>{_h(str((preview.get('channel_info') or {}).get('title') or 'غير معروفة'))}</b>"] if fwd else []),
        *([f"⚠️ لم تكتمل قراءة الذكاء: {_READER_FAILURE_AR.get(str(preview.get('reader_failure')), 'سبب غير مسمى')} — الحقول فارغة لهذا السبب، لا لأن النص فارغ. أعد القراءة أو عدّل القيم يدوياً."]
          if preview.get("reader_failure") else []),
        *(["🖼 مسودة من صورة شارت: يظهر فقط ما كان مكتوبًا عليها، والباقي فارغ لتكمله من «تعديل القيم نصياً»."]
          if preview.get("source") == "image" else []),
        "",
        f"💎 الأصل: <b>{_fmt(preview.get('asset'))}</b>",
        f"الاتجاه: {icon} <b>{side_label}</b>",
        f"السوق: <b>{market_label}</b>",
        *([] if historical_labels else [f"نوع الطلب: <b>{_fmt(preview.get('order_type'))}</b>"]),
        (f"الدخول الموزون: {weighted_line}" if weighted_line else
         f"الدخول: أوامر متعددة. قيمة الحقل للتحرير فقط: <code>{entry}</code>" if ladder
         else f"السعر المستخرج من النص (غير موثّق، لن يُسجّل دخول MARKET): <code>{entry}</code>"
         if not fwd and str(preview.get('order_type')).upper() == 'MARKET' else f"الدخول: <code>{entry}</code>"),
    ]
    if not fwd and not review_only:
        lines.append(_funded_basis_preview_line(preview))
        _avg_terms = [t for t in terms if isinstance(t, dict)
                      and t.get("price") not in (None, "") and not t.get("price_to")]
        if len(_avg_terms) > 1:
            _avg_weights = [_canonical_number(t.get("weight")) for t in _avg_terms]
            _avg_prices = [_canonical_number(t.get("price")) for t in _avg_terms]
            if all(isinstance(v, Decimal) and v.is_finite() and v > 0
                   for v in _avg_weights + _avg_prices):
                # Calculation from the carried legs only; partial weights
                # declare no average instead of a simple mean.
                _planned = sum(_avg_weights, Decimal(0))
                _average = sum((p * w for p, w in zip(_avg_prices, _avg_weights)),
                               Decimal(0)) / _planned
                lines.append(
                    f"متوسط الدخول الموزون: <code>{_fmt(_average)}</code> "
                    f"(على المخطط {_fmt(_planned)}%).")
    if not fwd and str(preview.get('order_type')).upper() == 'MARKET':
        from capitalguard.domain.preview_binding import (
            MARKET_SLIPPAGE_INPUT_ERROR, PreviewBindingError, market_slippage_pct)
        try:
            _slippage_label = f"{market_slippage_pct(preview.get('market_slippage_pct'))}%"
        except PreviewBindingError:
            _slippage_label = MARKET_SLIPPAGE_INPUT_ERROR
        lines.append(f"الانزلاق المسموح: <b>{_h(_slippage_label)}</b> (قابل للتعديل).")
        _quote = preview.get(MARKET_QUOTE_KEY)
        if isinstance(_quote, dict) and _positive_decimal(_quote.get("price")) is not None:
            from capitalguard.interfaces.telegram.ui_texts import price_source_label_ar
            _stamp = _quote_aden_stamp(_quote.get("observed_at"))
            lines.append(
                f"السعر المرصود لفحص النطاق: <code>{_fmt(_positive_decimal(_quote.get('price')))}</code> · "
                f"المصدر: {_h(price_source_label_ar(_quote.get('source'), _quote.get('market')))}"
                + (f" · وقت القراءة: {_stamp} بتوقيت عدن" if _stamp else "")
                + " (ليس سعر دخول مسجلاً؛ الدخول سعر السوق الموثّق عند التأكيد داخل النطاق).")
    if not fwd and preview.get("core_review_refusal"):
        lines.append("⚠️ رفضت معاينة المراجعة النهائية الاعتماد، فعادت هذه المعاينة بقيمها "
                     "قابلة للتعديل (الانزلاق والوقف والأهداف) في الجلسة نفسها؛ "
                     "عدّل ما يلزم ثم اعتمد من جديد، دون /newrec.")
    if preview.get("entry_market_conflict"):
        lines.append("⚠️ لم يُسجَّل دخول: المستويات لا تتفق مع السعر الحالي. صحّح المستويات أو أدخل سعر دخول صريحاً.")
    lines.append(f"{stop_label} الشرطي: سعر للتحرير فقط <code>{stop}</code>" if conditional_stop else stop_line)
    targets = preview.get("targets") or []
    if historical_labels:
        lines.extend(f"الهدف {i} \u2066TP{i}\u2069: {_fmt_targets([target])}" for i, target in enumerate(targets, 1))
        if not targets:
            lines.append("الأهداف Targets: غير مذكورة في المصدر")
    else:
        lines.extend(f"الهدف {i} TP{i}: {_fmt_targets([target])}" for i, target in enumerate(targets, 1))
        if not targets:
            lines.append("الأهداف: غير مذكورة في النص — أضفها من «تعديل القيم» قبل الاعتماد.")
        if shares_unstated(preview) or (preview.get("shares_choice") == "manual"
                                         and not manual_shares_complete(preview)):
            choice = preview.get("shares_choice")
            lines.append(
                "⚠️ اخترت إكمال الحصص يدوياً ولم تُدخلها بعد. اكتب حصة موجبة لكل هدف من "
                "«تعديل القيم» قبل الاعتماد، أو اختر «كما كُتبت» أو «سيناريو متساوٍ منفصل». "
                "لن تُستبدل بـ0% و100% قبل إدخالك."
                if choice == "manual" else
                "⚠️ حصص الأهداف غير مذكورة في النص. اختر صراحة قبل الاعتماد: "
                "«كما كُتبت» تبقى الحصص غير مذكورة والبقية معلنة عند الهدف الأخير، "
                "أو «سيناريو متساوٍ منفصل» خارج مقام النتيجة الرسمية، أو «إكمال يدوي» تكتب الحصص بنفسك. "
                "لن تُستبدل بـ0% و100% قبل اختيارك."
                if choice not in SHARES_CHOICES else
                "حصص الأهداف: " + {"as_written": "كما كُتبت، ببقية معلنة عند الهدف الأخير.",
                                    "equal_separate": "سيناريو متساوٍ منفصل خارج مقام النتيجة الرسمية، والرسمية كما كُتبت.",
                                    "manual": "إكمال يدوي منك."}[choice])
    if preview.get("reading_source") == "local_fallback":
        lines.append("⚠️ تعذّر مزوّد الذكاء فهذه قراءة أولية غير معتمدة — راجع كل قيمة قبل الاعتماد.")
    if not historical_labels or _has_leverage(preview):
        label = "الرافعة \u2066Leverage\u2069" if historical_labels else "الرافعة"
        if _has_leverage(preview):
            lines.append(f"{label}: <b>{_fmt(leverage_label(preview['leverage']))}</b>")
    if not historical_labels or preview.get("notes"):
        lines.append(f"الملاحظات: {_h(str(preview.get('notes') or 'لا ملاحظات'))}" + (" (طويلة: محفوظة كاملة في سجل التوصية، لا في وجه القناة)" if len(str(preview.get('notes') or '')) > 300 else ""))
    if review_only:
        from capitalguard.interfaces.telegram.presentation_adapter import _review_card_fields, structured_review_card_lines
        lines.extend(_h(value) for value in structured_review_card_lines(structure))
        missing, reasons = _review_card_fields(preview, {
            "missing_fields": preview.get("review_missing"), "conflicting_fields": preview.get("review_conflicts"),
            "structured_review": structure, "field_evidence": preview.get("review_field_evidence"),
            "market_resolution": preview.get("review_market_resolution"),
        })
        if missing:
            lines.append("⚠️ حقول ناقصة: " + _h("، ".join(missing)))
        if reasons:
            lines.append("⚠️ تحتاج مراجعة: " + _h("؛ ".join(reasons)))
        if not preview.get("channel_info") or not preview.get("message_date"):
            lines.append("⚠️ سياق المصدر غير مكتمل: قناة المصدر أو وقت النشر الأصلي غير مثبت.")
        if preview.get("stop_close"):
            lines.append("شرط الوقف المقروء: إغلاق شمعة " + _fmt(preview["stop_close"]))
        lines.append("عدّل ما يلزم ثم اضغط «تأكيد القيم ومتابعة المحاكاة».")
    preserved_channels = preserved_channel_ids(preview.get("target_channel_ids"))
    if preserved_channels is not None and not review_only and not fwd:
        lines.append(
            f"📢 قنوات النشر: اختيارك المحفوظ كما هو ({len(preserved_channels)} قناة)، "
            "يظهر بأسمائه على المراجعة النهائية قبل النشر ويمكن تغييره منها؛ "
            "لن يُستبدل بالافتراضي صمتاً." if preserved_channels else
            "📢 قنوات النشر: اختيارك المحفوظ فارغ كما هو، فلا نشر حتى تختار قناة "
            "من المراجعة النهائية؛ لن يُستبدل بالافتراضي صمتاً.")
    blockers = [] if review_only else preview_blockers(preview)
    warnings = [] if review_only else preview_warnings(preview)
    if warnings:
        lines.append("")
        lines.extend("ℹ️ " + w for w in warnings)
    if blockers:
        lines.append("")
        lines.extend("⚠️ " + b for b in blockers)
    elif not review_only:
        lines.append("")
        lines.append("اضغط «متابعة» لتتبّع هذه التوصية من وقت نشرها الأصلي (لا تُنشر)." if fwd
                     else "هذه معاينة واحدة: اعتمادها يفتح المراجعة النهائية على وجه البطاقة كما ستُنشر بقيمها حرفياً، " + ("باختيار قنواتك المحفوظ معلناً بأسمائه على وجه المراجعة، وتغييره يدوياً اختياري بعدها" if preserved_channels is not None else "بقنوات افتراضية معلنة على وجه المراجعة، واختيار القنوات يدوياً اختياري بعدها") + " قبل «اعتماد ونشر»، ويُضاف عند التسليم رقمها ورابط قناتها. "
                          "تنتهي خلال 10 دقائق، وبعدها تُحفظ مسودتك وتستأنفها دون إعادة إدخال.")
    return "\n".join(lines)


def _preview_form_url(preview):
    from capitalguard.config import settings

    if not preview.get("form_actor"):
        return None
    origin = configured_web_app_origin(settings.TELEGRAM_WEB_APP_URL)
    if not settings.TELEGRAM_WEB_APP_URL:
        webhook = urlsplit(settings.TELEGRAM_WEBHOOK_URL or "")
        if webhook.scheme == "https" and webhook.hostname and not webhook.username:
            origin = f"https://{webhook.netloc}"
    return f"{origin}/preview/values?draft={preview['pid']}" if origin else None


async def send_creation_preview(message, context, preview, **reply_kwargs):
    """Install exactly one existing private preview and bind the returned Telegram card."""
    previous = get_preview(context)
    if previous and preview_edit_in_progress(previous["pid"]):
        await message.reply_text("انتظر حتى يكتمل حفظ المعاينة الحالية.")
        return
    actor = _private_editor_actor(getattr(message, "from_user", None), message)
    if actor:
        preview["form_actor"] = actor  # private chat ID is the same Telegram ID
        if not _preview_form_url(preview):
            preview.pop("form_actor")
    # A superseded preview card must not keep live buttons: two cards
    # for one preview left the older one unchanged by later choices and
    # its approve press unexplained (item 23 repeat). Strip its buttons
    # before installing the new card; failure never blocks the preview.
    if previous is not None and previous is not preview and previous.get("card_message_id"):
        # Show the superseded card expired, not merely buttonless; if the
        # text edit fails, strip its buttons. Either way the server refuses
        # any press from it (pid/version mismatch), so a failed edit can
        # never make the old card approvable.
        try:
            await context.bot.edit_message_text(
                chat_id=message.chat_id, message_id=previous["card_message_id"],
                text=EXPIRED_CARD_TEXT, reply_markup=None)
        except Exception as exc:
            log.debug("superseded preview card expiry failed: error_type=%s", type(exc).__name__)
            try:
                await context.bot.edit_message_reply_markup(
                    chat_id=message.chat_id, message_id=previous["card_message_id"],
                    reply_markup=None)
            except Exception as strip_exc:
                log.debug("superseded preview card strip failed: error_type=%s",
                          type(strip_exc).__name__)
    # MARKET band verdict on the FIRST card: fetch the documented quote
    # before rendering so a band crossing is named here, not at approve.
    await refresh_market_quote(context, preview)
    clear_preview(context)
    context.user_data[PREVIEW_KEY] = preview
    try:
        sent = await message.reply_html(render_preview_card(preview), reply_markup=preview_keyboard(preview), **reply_kwargs)
    except Exception:
        if get_preview(context) is preview:
            clear_preview(context)
        raise
    preview["card_message_id"] = getattr(sent, "message_id", None)
    record_displayed_version(preview, preview["card_message_id"])


def preview_keyboard(preview: Dict[str, Any]) -> InlineKeyboardMarkup:
    pid = preview["pid"]
    mk = str(preview.get("market") or "").strip().lower()
    market_labels = {"Futures": "العقود الآجلة Futures", "Spot": "فوري Spot"}
    mk_row = [InlineKeyboardButton(("✅ " if mk == v.lower() else "") + market_labels[v],
                                   callback_data=f"txtrec:mk:{v}:{pid}") for v in _MARKETS]
    # Item 28: the WebApp edit button never stands alone — a silent WebApp
    # failure left no named reply, so the text edit path is always beside it.
    edit_rows = ([
        [InlineKeyboardButton(f"✏️ {_FIELD_LABELS[f]}", callback_data=f"txtrec:ed:{f}:{pid}") for f in chunk]
        for chunk in (_EDITABLE_FIELDS[:4], _EDITABLE_FIELDS[4:])
    ] if _is_forward(preview) else [[InlineKeyboardButton("✏️ تعديل القيم (صفحة Web)", web_app=WebAppInfo(url=form_url))],
                                    [InlineKeyboardButton("✏️ تعديل القيم نصياً", callback_data=f"txtrec:ed:values:{pid}")]]
        if (form_url := _preview_form_url(preview)) else
        [[InlineKeyboardButton("✏️ تعديل القيم نصياً", callback_data=f"txtrec:ed:values:{pid}")]])
    cancel_btn = InlineKeyboardButton("❌ إلغاء", callback_data=f"txtrec:no:{pid}")
    if preview.get("review_only") is True:
        stop_btn = InlineKeyboardButton("✏️ شرط الوقف", callback_data=f"txtrec:ed:stop_close:{pid}")
        confirm_btn = InlineKeyboardButton("✅ تأكيد القيم ومتابعة المحاكاة", callback_data=f"txtrec:cf:{pid}")
        web_rows = [[InlineKeyboardButton("🌐 تعديل عبر صفحة Web", web_app=WebAppInfo(url=form_url))]] if (form_url := _preview_form_url(preview)) else []
        return InlineKeyboardMarkup([mk_row] + edit_rows + [[stop_btn]] + web_rows + [[confirm_btn], [cancel_btn]])
    if _is_forward(preview):
        return InlineKeyboardMarkup([mk_row] + edit_rows + [
            [InlineKeyboardButton("🔁 إعادة المحاكاة", callback_data=f"txtrec:rr:{pid}"),
             InlineKeyboardButton("👁️ متابعة", callback_data=f"txtrec:fw:{pid}")], [cancel_btn]])
    share_rows = []
    if (shares_unstated(preview) or (preview.get("shares_choice") == "manual"
                                      and not manual_shares_complete(preview))) \
            and not shares_choice_satisfied(preview):
        share_rows = [
            [InlineKeyboardButton("حصص كما كُتبت ببقية معلنة", callback_data=f"txtrec:sh:as_written:{pid}")],
            [InlineKeyboardButton("سيناريو متساوٍ منفصل خارج المقام", callback_data=f"txtrec:sh:equal_separate:{pid}")],
            [InlineKeyboardButton("إكمال الحصص يدوياً", callback_data=f"txtrec:sh:manual:{pid}")],
        ]
    proceed = "✅ اعتماد ومراجعة النشر"
    # No approve button before the shares choice is complete: a press
    # queued before the choice must never approve after it.
    shares_incomplete = (shares_unstated(preview) or (preview.get("shares_choice") == "manual"
                                                      and not manual_shares_complete(preview))) \
        and not shares_choice_satisfied(preview)
    # Approve stands under ordinary missing-field blockers (pressing it
    # alerts the named blocker; older creation contracts keep the button
    # beside «تعديل القيم»). It hides under a stated-order conflict
    # — stated vs reading, or MARKET with multiple levels — and while
    # the order type itself is unresolved, where an approve press could
    # look like settling a structure the analyst has not chosen
    # (48878624 hid it under every blocker and broke five older
    # contracts; CI run 52865008875).
    _conflict_blocked = any(
        "يخالف قراءة المعاينة" in b or "يحتاج حسم بنية الدخول" in b
        or "اختر نوع الطلب" in b
        for b in preview_blockers(preview))
    actions = [[InlineKeyboardButton(proceed, callback_data=f"txtrec:ok:{pid}")]] \
        if not shares_incomplete and not _conflict_blocked \
        and (not _plan_needs_review(preview) or _plan_source_configured(preview)) else []
    retry_rows = [[InlineKeyboardButton("🔁 إعادة قراءة الذكاء", callback_data=f"txtrec:ai:{pid}")]] \
        if preview.get("reader_failure") else []
    return InlineKeyboardMarkup(retry_rows + edit_rows + share_rows + actions + [[cancel_btn]])


# ---------- the one verified read ----------

# Log vocabulary is fixed locally, never the model response or the draft text.
_PREVIEW_READER_REASONS = frozenset({
    "AI_NOT_CONFIGURED", "AI_NO_SIGNAL", "AI_NO_SIGNAL_SUSPECT", "AI_PROVIDER_UNAVAILABLE", "AI_PROVIDER_RATE_LIMITED",
    "AI_DEADLINE", "AI_MALFORMED_OUTPUT", "AI_MULTIPLE_SIGNALS", "AI_UNUSABLE_DATA",
    "SINGLE_TRUTH_PENDING", "SINGLE_TRUTH_READER_DISABLED", "SINGLE_TRUTH_UNREADABLE", "SINGLE_TRUTH_REVIEW",
})

_TRANSIENT_READER_FAILURES = frozenset({
    "AI_PROVIDER_UNAVAILABLE", "AI_PROVIDER_RATE_LIMITED", "AI_DEADLINE",
    "AI_MALFORMED_OUTPUT", "AI_UNUSABLE_DATA", "AI_NO_SIGNAL_SUSPECT",
})


async def read_signal_text(raw_text: str, user_id: int):
    """The same verified reader the historical path uses (SINGLE_TRUTH honored). Returns a
    RoutingDecision, or None when the reader is not configured and the caller must delegate
    to the historical path's honest states. One call: edits/approve never re-read."""
    from capitalguard.application.services.historical_single_truth import (
        single_truth_live, make_reader_call, route_text_single_truth)
    ai_url = os.getenv("AI_SERVICE_URL")
    if single_truth_live():
        if not ai_url:
            return None
        call = make_reader_call(user_id)
        if call is None:
            return None
        decision, record = await route_text_single_truth(raw_text, call, user_id)
        if decision.stage and record:
            data = dict(decision.data)
            terms = record.get("entries") or []
            reading = record.get("reading") or {}
            if kind := record.get("entry_kind"):
                data["entry_kind"] = kind
            if len(terms) > 1 or any(t.get("price_to") is not None for t in terms) or kind in {"LADDER", "ZONE"}:
                data["entry_terms"] = [{"price": term.get("price"), "price_to": term.get("price_to"),
                                        "weight": term.get("pct")} for term in terms]
            if reading.get("entry_high") is not None:
                data["entry_high"] = reading["entry_high"]
            if reading.get("stop_close"):
                data["stop_close"] = reading["stop_close"]
            if any(r.get("code") == "UNPRICED_ENTRY" for r in (record.get("reasons") or [])):
                data["entry_unread"] = True
            decision = replace(decision, data=data)
        return decision
    if not ai_url:
        return None
    from capitalguard.application.services.historical_ai_routing import (
        NO_LOCAL, make_http_ai_call, route_text_ai_first_verified)
    from capitalguard.application.services.historical_ai_shadow import make_ai_first_call
    _call, _model_info = make_ai_first_call(make_http_ai_call(ai_url, user_id, ai_only=True))
    decision, unread = await route_text_ai_first_verified(NO_LOCAL, raw_text, _call)
    if decision and decision.stage and unread:
        # Unread numbers stay named unread information for the analyst to
        # confirm; no entry-line template promotes one into an entry leg
        # (entry_unread comes only from the reading's own contract).
        decision = replace(decision, data=dict(decision.data, unread_numbers=list(unread)[:8]))
    return decision


def _readable(decision) -> bool:
    if decision is None or not getattr(decision, "stage", False):
        return False
    data = getattr(decision, "data", None) or {}
    return any(data.get(k) not in (None, "", []) for k in ("asset", "side", "entry", "stop_loss", "targets"))


async def _resolve_market_entry(raw_text: str, message_date, asset: Optional[str],
                                market: Optional[str] = None) -> Optional[dict]:
    """MARKET/ZONE entry without a number: post-time candle price, borrowed from the historical
    path's reader (display only; creation re-fetches the live price for MARKET at publish).
    ``market`` is the AI reading's market: its candle alone is requested,
    never another market's; absent, the historical FUTURES-then-SPOT order stands."""
    try:
        from capitalguard.interfaces.telegram.historical_forwarding_handler import market_entry_price_waiting
        found = await market_entry_price_waiting(raw_text, message_date, symbols=[asset] if asset else None,
                                                 market=market)
        if found and asset and str(found.get("asset", "")).upper() != str(asset).upper():
            return None
        return found
    except Exception as exc:
        log.warning("text-signal market-entry resolution failed: error_type=%s", type(exc).__name__)
        return None


_EXPLICIT_NOTES_RE = re.compile(
    r"^\s*(?:notes?|ملاحظات|الملاحظات|ملاحظة|الملاحظة)\s*[:：]\s*(.+?)\s*$",
    re.IGNORECASE | re.MULTILINE)


def _explicit_notes_line(raw_text: str) -> Optional[str]:
    """The author's own labeled Notes line, verbatim (item 15).

    The AI reading schema carries no notes field, so an explicit
    ``Notes: ...`` line the analyst typed was dropped before the preview
    while /editor saved it. Copying the labeled line exactly as written
    is not interpretation — no market/order/number is read here, the AI
    reading stays the record for every interpreted field — and the
    analyst reviews/edits the notes on the preview before approval,
    exactly like the editor path. Unlabeled prose is never harvested."""
    found = [m.group(1).strip() for m in _EXPLICIT_NOTES_RE.finditer(raw_text or "")]
    found = [line for line in found if line]
    return "\n".join(found) or None


async def build_preview_from_text(raw_text: str, user_id: int, message_id: Optional[int], message_date) -> Optional[Dict[str, Any]]:
    """Read + build the preview state. None => not previewable (caller delegates to the
    historical path's honest states)."""
    from capitalguard.application.services.signal_text_facts import (
        close_stop, draft_order_type_mentioned, entry_zone,
        explicit_market_reader_input, stated_leverage, typed_draft_reader_text,
    )
    pipe_text = typed_draft_reader_text(raw_text)
    reader_text = explicit_market_reader_input(pipe_text)
    layout = ("explicit_market_template" if reader_text != pipe_text else
              "pipe_template" if pipe_text != raw_text else "as_received")
    decision = await read_signal_text(reader_text, user_id)
    if not _readable(decision) and getattr(decision, "failure_class", None) in _TRANSIENT_READER_FAILURES:
        # One bounded retry for a transient provider/schema failure: the
        # 2026-12-29 live weighted text read empty three times in a row
        # while a later single read succeeded, so one immediate re-read
        # absorbs the common blip without looping on the provider.
        log.info("text-signal reader message_id=%s layout=%s result=RETRY_ONCE reason=%s",
                 message_id, layout, decision.failure_class)
        decision = await read_signal_text(reader_text, user_id)
    if not _readable(decision):
        failure = getattr(decision, "failure_class", None)
        reason = (failure if isinstance(failure, str) and failure in _PREVIEW_READER_REASONS else
                  "NO_READER_DECISION" if decision is None else "UNREADABLE_READER_DECISION")
        log.info("text-signal reader message_id=%s layout=%s result=%s", message_id, layout, reason)
        # Never a silent empty preview: the failure reason travels on the
        # preview, is named on the card in Arabic, and offers a re-read.
        return new_preview_state(raw_text, {"reader_failure": reason}, message_id, message_date)
    log.info("text-signal reader message_id=%s layout=%s result=PREVIEWABLE", message_id, layout)
    from capitalguard.application.services.stop_close_evidence import stop_line_close_frames

    data = dict(decision.data or {})
    # Owner correction (AI alone interprets; local interpreters abolished):
    # market and order_type are the AI reading's own fields, normalised in
    # form only. The deterministic explicit-selector detector no longer
    # writes, replaces or nulls them; the engine below only refuses a
    # proven logical conflict (e.g. SHORT/leverage on Spot) and applies
    # the owner's clue inference when the reading left a field unstated.
    data["market"] = {"SPOT": "Spot", "FUTURES": "Futures"}.get(
        str(data.get("market") or "").strip().upper())
    _order = re.sub(r"[ _-]+", "_", str(data.get("order_type") or "").strip().upper())
    reading_order_type = _order if _order in {"LIMIT", "MARKET", "STOP_MARKET", "BREAKOUT"} else None
    if not data.get("leverage"):
        # A leverage the author stated in words is source evidence; a reader
        # that dropped it must not erase it (it also proves Futures).
        data["leverage"] = stated_leverage(raw_text)
    if not (data.get("entry_terms") or data.get("entry_high")) and entry_zone(reader_text):
        data["entry_unread"] = True  # A source range does not permit release of its scalar projection.
    stated_close = close_stop(reader_text)
    if not data.get("stop_close") and (stop_line_close_frames(reader_text) or stated_close):
        data["stop_condition_unread"] = True  # Flag source evidence; never invent a timeframe for the model.
    if data.get("stop_close") and stated_close and stated_close["price"] == data.get("stop_loss"):
        data["stop_direction"] = stated_close["direction"]
    preview = new_preview_state(raw_text, data, message_id, message_date)
    if not preview.get("notes"):
        preview["notes"] = _explicit_notes_line(raw_text)
    if preview.get("entry") in (None, "") and preview.get("entry_terms"):
        # Scalar projection of a structured plan is its first written leg;
        # the terms themselves stay authoritative and unflattened.
        preview["entry"] = preview["entry_terms"][0].get("price")
    preview["order_type"] = reading_order_type
    scalar_entry = _canonical_number(preview.get("entry"))
    _typed_levels = bool(preview.get('entry_terms') or preview.get('entry_high'))
    # draft_order_type_mentioned is a do-not-guess guard only: it never
    # writes a value, it keeps an order type the reading left unresolved
    # (conflicting/malformed selector in the text) from being guessed LIMIT.
    if (reading_order_type is None and not draft_order_type_mentioned(raw_text)
            and isinstance(scalar_entry, Decimal) and scalar_entry.is_finite() and scalar_entry > 0
            and not preview.get('entry_unread') and not preview.get('unread_numbers')
            and str(preview.get('entry_kind') or '').upper() != 'MARKET'
            and (_typed_levels or str(preview.get('entry_kind') or '').upper() != 'ZONE')):
        # Written numeric levels (single, zone edges, weighted legs) wait
        # for their price: LIMIT by the same clue as a typed scalar entry.
        preview['order_type'] = 'LIMIT'
        preview['order_type_inferred'] = True
    _apply_clue_inference(preview)
    if (preview.get("order_type") != "MARKET" or "order_type" in (preview.get("inferred") or {})) \
            and preview.get("entry") in (None, "") and str(preview.get("entry_kind") or "").upper() in {"MARKET", "ZONE"}:
        resolved = await _resolve_market_entry(raw_text, message_date, preview.get("asset"),
                                              market=data.get("market"))
        if resolved and resolved.get("price"):
            # Keep the whole provenance {price, source, asset, market, at}, not the
            # price alone: the candle's market (the reading's market when it names
            # one, else Futures tried before Spot) must be named on the card, and a price
            # contradicting the reading is refused as an entry while the reading
            # itself is preserved for correction — as the historical path does.
            preview["entry_market_source"] = {
                **{key: resolved.get(key) for key in ("price", "source", "asset", "market", "at", "candle_at")},
                "interval": resolved.get("interval") or "1m",
            }
            conflicts = _candle_entry_conflicts(preview, resolved)
            if conflicts:
                preview["entry_market_conflict"] = "؛ ".join(conflicts)
            else:
                preview["entry"] = resolved["price"]
                preview["entry_resolved_from_market"] = True
    return preview


# ---------- role gate (fail closed to the historical path) ----------

def _resolve_db_user(update: Update):
    try:
        from capitalguard.infrastructure.db.uow import session_scope
        with session_scope() as session:
            from capitalguard.infrastructure.db.repository import UserRepository
            tg_id = getattr(update.effective_user, "id", None)
            return UserRepository(session).find_by_telegram_id(tg_id) if tg_id else None
    except Exception as exc:
        log.warning("text-signal role lookup failed: error_type=%s", type(exc).__name__)
        return None


def _is_analyst_user(update: Update, db_user) -> bool:
    """Preview gate == approve gate: ANALYST role only (require_analyst_user on the approve entry
    has no admin override, so the preview gate must not grant what approval would deny).
    Import path mirrors auth.py (UserType lives in infrastructure.db.models)."""
    try:
        from capitalguard.infrastructure.db.models import UserType
        return bool(db_user and db_user.is_active and db_user.user_type == UserType.ANALYST)
    except Exception as exc:
        log.warning("text-signal analyst check failed: error_type=%s", type(exc).__name__)
        return False


async def try_text_signal_preview_for_analyst(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """The Flow A fork, called from unrecognized_text.reply_if_unhandled. True = the update was
    consumed (preview shown or an honest reply sent); False = delegate to the historical path.
    Fails CLOSED: any error means False, so non-analysts and error paths keep today's behavior."""
    message = update.message
    message_id = getattr(message, "message_id", None)
    update_id = getattr(update, "update_id", None)
    phase = "role"
    try:
        db_user = _resolve_db_user(update)
        if not _is_analyst_user(update, db_user):
            reason = "ROLE_NOT_RESOLVED" if db_user is None else "ROLE_NOT_ANALYST"
        else:
            phase = "read"
            raw_text = (message.text or "").strip()
            preview = await build_preview_from_text(raw_text, db_user.id, message_id, message.date)
            if preview is None:
                preview = new_preview_state(raw_text, {}, message_id, message.date)
            phase = "send"
            await send_creation_preview(message, context, preview)
            log.info("text-signal route update_id=%s message_id=%s result=PREVIEW_SENT", update_id, message_id)
            return True
        log.info("text-signal route update_id=%s message_id=%s result=%s", update_id, message_id, reason)
    except Exception as exc:
        log.warning("text-signal route update_id=%s message_id=%s result=ERROR phase=%s error_type=%s",
                    update_id, message_id, phase, type(exc).__name__)
    return False


# ---------- callback handlers (group 1; the approve entry point lives in conversation_handlers) ----------

def _parse_cb(data: str):
    parts = (data or "").split(":")
    if len(parts) < 3 or parts[0] != CALLBACK_PREFIX:
        return None
    return parts  # [prefix, action, *rest, pid]


async def _guard_preview(query, context, pid: str, action: str = None) -> Optional[Dict[str, Any]]:
    preview = get_preview(context)
    if not pid_matches(preview, pid):
        await query.answer("⚠️ هذه بطاقة سابقة لم تعد صالحة. استخدم أحدث بطاقة معاينة أسفل المحادثة، أو أعد إرسال النص.", show_alert=True)
        await expire_pressed_card(query)
        return None
    if action != "back" and not displayed_version_matches(
            preview, getattr(getattr(query, "message", None), "message_id", None)):
        # The pressed card displays an older version than the current
        # preview (duplicate/stale card or a mutation it never showed):
        # refuse server-side and show that card expired.
        await query.answer("⚠️ تغيّرت قيم هذه المعاينة بعد عرض هذه البطاقة، فلا تُعتمد منها. استخدم أحدث بطاقة معاينة أسفل المحادثة.", show_alert=True)
        await expire_pressed_card(query)
        return None
    if preview.get("review_only") is True and not _review_actor_matches(preview, query.from_user, query.message):
        await query.answer("⚠️ هذه المعاينة ليست لك.", show_alert=True)
        return None
    if not preview_is_fresh(preview):
        saved_pid = save_draft(context, preview)
        clear_preview(context)
        _unregister_pid(pid)
        if saved_pid:
            await query.answer("انتهت المعاينة بعد 10 دقائق. حُفظت مسودتك.", show_alert=True)
            notice = ("⌛ انتهت هذه المعاينة (10 دقائق) ولم يُنشر شيء. مسودتك محفوظة كما هي؛ "
                      "استأنفها بمعاينة جديدة دون إعادة إدخال.")
            markup = InlineKeyboardMarkup([[
                InlineKeyboardButton("▶️ استئناف المسودة", callback_data=f"txtrec:resume:{saved_pid}")]])
        else:
            await query.answer("انتهت المعاينة بعد 10 دقائق.", show_alert=True)
            notice = ("⌛ انتهت هذه المعاينة (10 دقائق) ولم يُنشر شيء، وتعذّر حفظ مسودة منها؛ "
                      "ألصق النص من جديد أو أرسل /newrec.")
            markup = None
        try:
            await query.edit_message_text(notice, reply_markup=markup)
        except Exception as exc:
            log.debug("expiry notice edit failed: %s", type(exc).__name__)
        return None
    return preview


def save_draft(context, preview) -> Optional[str]:
    """Persist the draft values (user_data persistence survives restart).

    Item 28: the saved draft carries the identity (pid) of the preview it
    came from and the caller gets that identity back — or None when nothing
    was saved (review-only / forwarded preview) — so no caller may announce
    «مسودتك محفوظة» or offer a resume button for a save that never happened,
    and resume can prove it opens the announced draft, not an older one.
    Guided-creation drafts have no preview pid; their identity is "saved",
    matching the existing txtrec:resume:saved button.

    A chosen audience (target_channel_ids) is part of the draft values:
    a custom selection saved here must resume as that exact selection,
    not widen silently to every active channel. It is stored as a sorted
    list (persisted user_data) and only when a selection was actually
    made — absent stays absent so the declared default still applies."""
    if preview and preview.get("review_only") is not True and not _is_forward(preview):
        identity = str(preview.get("pid") or "saved")
        context.user_data[SAVED_DRAFT_KEY] = {
            **{k: preview.get(k) for k in
               ("raw_text", "asset", "side", "entry", "stop_loss", "targets", "market",
                "leverage", "order_type", "notes", "shares_choice", "entry_terms",
                "entry_high", "entry_kind", "valid_until", "market_slippage_pct")
               if preview.get(k) is not None},
            **({"target_channel_ids": preserved}
               if (preserved := preserved_channel_ids(
                   preview.get("target_channel_ids"))) is not None else {}),
            "pid": identity}
        return identity
    return None


async def text_signal_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session=None, db_user=None, **kwargs) -> None:
    """Edits / order-type / market / historical handoff / cancel. The approve action (txtrec:ok)
    is registered separately as a creation-conversation entry point."""
    query = update.callback_query
    parts = _parse_cb(query.data)
    if not parts:
        return
    action = parts[1]
    pid = parts[-1]
    if pid_matches(get_preview(context), pid) and preview_edit_in_progress(pid):
        await query.answer("انتظر حتى يكتمل تحديث المعاينة.", show_alert=True)
        return
    if action == "resume":
        saved = context.user_data.get(SAVED_DRAFT_KEY)
        await query.answer()
        if not saved:
            await query.edit_message_text("لا مسودة محفوظة للاستئناف. ألصق نص التوصية أو أرسل /newrec.")
            return
        # Drafts saved before item 28 carry no pid; their identity is
        # "saved", so only the generic resume button opens them directly.
        saved_pid = str(saved.get("pid") or "saved")
        if saved_pid != str(pid):
            # Item 28: never silently open a different (older) draft than the
            # one this button announced. Name what is actually saved and let
            # the user open it knowingly, under its own identity.
            label = " ".join(str(saved[k]) for k in ("asset", "side") if saved.get(k))
            await query.edit_message_text(
                "⚠️ المسودة التي طلبت استئنافها ليست هي المحفوظة الآن، فلم أفتح شيئاً. "
                + (f"المحفوظة حالياً: {label}. " if label else "توجد مسودة محفوظة أخرى. ")
                + "افتحها من الزر أسفل إن كانت هي مقصودك، أو ألصق النص من جديد أو أرسل /newrec.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("▶️ فتح المسودة المحفوظة" + (f" ({label})" if label else ""),
                                         callback_data=f"txtrec:resume:{saved_pid}")]]))
            return
        preview = new_preview_state(saved.get("raw_text") or "", dict(saved), None, None)
        for key in ("order_type", "notes", "shares_choice", "valid_until", "market_slippage_pct"):
            if saved.get(key) is not None:
                preview[key] = saved[key]
        preserved_channels = preserved_channel_ids(saved.get("target_channel_ids"))
        if preserved_channels is not None:
            preview["target_channel_ids"] = set(preserved_channels)
        await send_creation_preview(query.message, context, preview)
        return
    if action == "no":
        active = get_preview(context)
        if pid_matches(active, pid) and active.get("review_only") is True and not _review_actor_matches(active, query.from_user, query.message):
            await query.answer("⚠️ هذه المعاينة ليست لك.", show_alert=True)
            return
        saved_pid = None
        if pid_matches(active, pid):
            saved_pid = save_draft(context, active)
            clear_preview(context)
        _unregister_pid(pid)
        await query.answer()
        try:
            if saved_pid:
                await query.edit_message_text(
                    "❌ أُلغيت المعاينة ولم يُنشأ شيء. مسودتك محفوظة؛ استأنفها متى شئت.",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("▶️ استئناف المسودة", callback_data=f"txtrec:resume:{saved_pid}")]]))
            else:
                # Item 28: nothing was saved (the preview this button belonged
                # to is no longer the active one, e.g. replaced after a
                # direction-check rejection) — say so plainly instead of
                # announcing a saved draft and offering a resume button that
                # would open an older draft with different values.
                await query.edit_message_text(
                    "❌ أُلغيت المعاينة ولم يُنشأ شيء. تعذّر حفظ مسودة هذه المعاينة، فلا مسودة "
                    "للاستئناف منها؛ ألصق النص من جديد أو أرسل /newrec.")
        except Exception as exc:
            # A failed cancel edit must never leave a live-looking publish
            # button behind (witnessed 2026-12-31): expire/strip the card.
            log.debug("cancel card edit failed: error_type=%s", type(exc).__name__)
            await expire_pressed_card(query)
        return
    preview = await _guard_preview(query, context, pid, action)
    if preview is None:
        return
    if action == "ai":
        # Re-read the same raw text after a named reader failure; the AI
        # remains the only interpreter and the fresh preview replaces
        # the failed one in place.
        actor = db_user or _resolve_db_user(update)
        if not _is_analyst_user(update, actor):
            await query.answer("⚠️ إعادة القراءة للمحلل فقط.", show_alert=True)
            return
        await query.answer("تُعاد قراءة الذكاء…")
        # The saved message_date (ISO string) must travel into the re-read:
        # MARKET/ZONE candle entry resolution keys off the original moment,
        # and passing None silently breaks it.
        saved_date = preview.get("message_date")
        try:
            message_date = datetime.fromisoformat(str(saved_date)) if saved_date else None
        except ValueError:
            message_date = None
        fresh = await build_preview_from_text(
            preview.get("raw_text") or "", actor.id, preview.get("message_id"), message_date)
        if fresh is not None:
            # Edit the failed card in place: a new card would leave the old
            # one standing with stale buttons that no longer match any pid.
            if preview.get("form_actor"):
                fresh["form_actor"] = preview["form_actor"]
                if not _preview_form_url(fresh):
                    fresh.pop("form_actor")
            _unregister_pid(pid)
            await refresh_market_quote(context, fresh)
            clear_preview(context)
            context.user_data[PREVIEW_KEY] = fresh
            try:
                await query.edit_message_text(render_preview_card(fresh), parse_mode="HTML",
                                              reply_markup=preview_keyboard(fresh))
            except Exception:
                # The card cannot be edited (e.g. too old): strip its stale
                # buttons first, then send the fresh card as the only live one.
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception as exc:
                    log.debug("stale card button strip failed: %s", type(exc).__name__)
                await send_creation_preview(query.message, context, fresh)
            else:
                fresh["card_message_id"] = getattr(getattr(query, "message", None), "message_id", None)
                record_displayed_version(fresh, fresh["card_message_id"])
        return
    if action == "sh" and len(parts) == 4 and parts[2] in SHARES_CHOICES:
        preview["shares_choice"] = parts[2]
        # Every shares transition retires previously issued buttons
        # (including any queued txtrec:ok) by rotating the pid; manual
        # completion rotates again in save_preview_values.
        _unregister_pid(pid)
        preview["pid"] = uuid.uuid4().hex[:12]
        await query.answer("سُجّل اختيار الحصص.")
        if parts[2] == "manual":
            await _open_values_prompt(update, context, db_user, preview)
            return
        tracked = preview.get("card_message_id")
        await query.edit_message_text(render_preview_card(preview), parse_mode="HTML",
                                      reply_markup=preview_keyboard(preview))
        record_displayed_version(preview, query.message.message_id)
        # A duplicate card for the same preview (tracked id differs from
        # the pressed one) gets the same updated face, never left stale
        # with the old shares/approve buttons (item 23 repeat).
        if tracked and tracked != query.message.message_id:
            try:
                await context.bot.edit_message_text(
                    chat_id=query.message.chat_id, message_id=tracked,
                    text=render_preview_card(preview), parse_mode="HTML",
                    reply_markup=preview_keyboard(preview))
                record_displayed_version(preview, tracked, main=False)
            except Exception as exc:
                log.debug("duplicate preview card sync failed: error_type=%s", type(exc).__name__)
        return
    if action in {"ed", "mk", "ot"} and not _is_forward(preview):
        # Previously issued keyboard buttons lead to the same editor, never to a second writer.
        if len(parts) == 4:
            await _open_values_prompt(update, context, db_user, preview)
        else:
            await query.answer()
        return
    if action == "mk" and len(parts) == 4:
        value = parts[2]
        if value in _MARKETS:
            if preview.get("market") != value and (preview.get("entry_resolved_from_market")
                                                   or preview.get("entry_market_source")):
                # A candle price from the previous market choice never carries over.
                if preview.get("entry_resolved_from_market"):
                    preview["entry"] = None
                preview.pop("entry_resolved_from_market", None)
                preview.pop("entry_market_source", None)
                preview.pop("entry_market_conflict", None)
            preview["market"] = value
            if preview.get("review_only") is True:
                preview["review_missing"] = [f for f in preview.get("review_missing") or [] if f != "market"]
                preview["review_conflicts"] = [f for f in preview.get("review_conflicts") or [] if f != "market"]
                structure = dict(preview.get("review_structure") or {})
                structure["issues"] = [[c, f] for c, f in structure.get("issues") or []
                                       if not (f == "market" and c in {"MARKET_NOT_CARRIED", "MARKET_CONFLICT", "MISSING"})]
                preview["review_structure"] = structure
        await query.answer()
        await query.edit_message_text(render_preview_card(preview), parse_mode="HTML", reply_markup=preview_keyboard(preview))
        record_displayed_version(preview, query.message.message_id)
        return
    if action == "ed" and len(parts) == 4:
        field = parts[2]
        if field not in _EDITABLE_FIELDS and not (field == "stop_close" and preview.get("review_only") is True):
            await query.answer()
            return
        preview["awaiting_field"] = field
        await query.answer()
        extra = "\nأرسل «-» لمسح القيمة." if field in ("notes", "leverage") else ""
        if field == "stop_close":
            extra = "\nمثال: 1h لإغلاق ساعة. أرسل «-» لإزالة الشرط من المعاينة فقط."
        prompt = await query.message.reply_html(
            f"✏️ <b>تعديل {_FIELD_LABELS.get(field, 'شرط الوقف')}</b>\n<b>ردّ على هذه الرسالة</b> بالقيمة الجديدة:{extra}",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("↩️ إلغاء التعديل", callback_data=f"txtrec:back:{pid}")]]),
        )
        _register_edit_prompt(query.message.chat_id, prompt.message_id, pid, field)
        return
    if action == "skip":      # old cards: the reason is mandatory now, never skipped
        await query.answer("سبب التصحيح الموثق إلزامي؛ اكتبه رداً على رسالة الطلب.", show_alert=True)
        return
    if action == "back":
        if not _is_forward(preview):
            prompt = _EDIT_REGISTRY.get((query.message.chat_id, query.message.message_id))
            if not prompt or prompt["pid"] != pid or prompt.get("actor") != getattr(query.from_user, "id", None):
                await query.answer("هذا الطلب لم يعد صالحًا.", show_alert=True)
                return
        preview["awaiting_field"] = None
        _unregister_pid(pid)
        await query.answer()
        try:
            await query.message.delete()
        except Exception as exc:
            log.debug("text-signal edit-prompt delete failed: error_type=%s", type(exc).__name__)
        return
    if action == "cf":
        if preview.get("review_only") is not True:
            await query.answer("⚠️ التأكيد لمسودة تصحيح القراءة فقط.", show_alert=True)
            return
        blockers = correction_blockers(preview)
        if blockers:
            await query.answer("⚠️ " + blockers[0], show_alert=True)
            return
        if db_session is None or db_user is None:
            await query.answer("⚠️ تعذّرت متابعة المحاكاة الآن. المسودة باقية، أعد المحاولة.", show_alert=True)
            return
        await _handoff_to_historical(update, context, db_session, db_user, preview)
        return
    if preview.get("review_only") is True and action in {"rr", "fw"}:
        await query.answer("⚠️ هذه مسودة تصحيح غير قابلة للمحاكاة أو المتابعة.", show_alert=True)
        return
    if action == "fw":
        await _follow_forward_preview(query, context, db_session, db_user, preview)
        return
    if action == "rr":
        if not _is_forward(preview):
            await query.answer("⚠️ إعادة المحاكاة للرسالة المحوّلة فقط.", show_alert=True)
            return
        blockers = preview_blockers(preview)
        if blockers:
            await query.answer("⚠️ " + blockers[0], show_alert=True)
            return
        if not str(preview.get("edit_reason") or "").strip():
            await query.answer("اكتب سبب التصحيح الموثق أولاً؛ هو إلزامي ويُحفظ مع القيم.", show_alert=True)
            await send_edit_reason_prompt(query.message, preview)
            return
        await _handoff_to_historical(update, context, db_session, db_user, preview)
        return
    if action == "hist":  # Old cards may still carry this retired creation button.
        await query.answer("⚠️ المحاكاة متاحة في المسار التاريخي فقط.", show_alert=True)
        return
    await query.answer()


_FOLLOW_REFUSALS = {
    "PUBLISH_TIME_MISSING": "لا يوجد وقت نشر أصلي لهذه الرسالة.",
    "ENTRY_PENDING": "الدخول غير محدد. عدّله بزر «الدخول» ثم أعد المحاولة.",
    "MARKET_UNKNOWN": "السوق غير معروف. اختر السوق ثم أعد المحاولة.",
}


async def show_forward_draft(message, context: ContextTypes.DEFAULT_TYPE, preview: Dict[str, Any],
                             actor_id=None) -> None:
    """The one place a forwarded draft card is shown (built from the stored reading of a failed simulation).

    actor_id is the pressing user when the card is reopened from a bot message: identity binds to
    the presser, never to the bot author of the card message (that hid the Web edit button)."""
    if (current := get_preview(context)) and preview_edit_in_progress(current["pid"]):
        await message.reply_text("انتظر حتى يكتمل حفظ المعاينة الحالية.")
        return
    actor = _private_editor_actor(SimpleNamespace(id=actor_id) if actor_id else getattr(message, "from_user", None), message)
    if actor and (preview.get("review_only") is not True
                  or (actor == preview.get("review_actor") and message.chat_id == preview.get("review_chat"))):
        preview["form_actor"] = actor
        if not _preview_form_url(preview):
            preview.pop("form_actor")
    clear_preview(context)
    context.user_data[PREVIEW_KEY] = preview
    sent = await message.reply_html(render_preview_card(preview), reply_markup=preview_keyboard(preview))
    preview["card_message_id"] = getattr(sent, "message_id", None)
    record_displayed_version(preview, preview["card_message_id"])


async def send_edit_reason_prompt(message, preview: Dict[str, Any]) -> None:
    """D: the documented correction reason is mandatory before re-simulation.
    A reply is stored in preview['edit_reason'] and written to the edit log."""
    pid = preview["pid"]
    prompt = await message.reply_html(
        "اكتب سبب التصحيح الموثق رداً على هذه الرسالة (إلزامي): يُحفظ مع القيم المصححة في السجل، "
        "ولن تبدأ إعادة المحاكاة قبل كتابته. مثال: الوقف في الأصل 95500 لا 95000.")
    _register_edit_prompt(message.chat_id, prompt.message_id, pid, "edit_reason")


def forward_preview_from_reading(raw_text: str, reading: Dict[str, Any], message_id: Optional[int], published_at,
                                 channel_info: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Failure path (owner 80134611): the simulation of a forward failed, so the already-extracted values come back as the editable
    draft card (no second read). Same state builder as the reader-built draft."""
    preview = new_preview_state(raw_text, reading, message_id, published_at)
    preview["source"] = "forward"
    preview["channel_info"] = dict(channel_info) if channel_info else None
    return preview


def render_forward_text(preview: Dict[str, Any]) -> str:
    """The edited values as plain text for the ONE reader and the ONE historical path (an edit re-runs the simulation)."""
    lines = [f"{preview.get('asset') or ''} {preview.get('side') or ''}".strip()]
    if preview.get("market"):
        lines.append(f"Market: {preview['market']}")
    terms = [t for t in (preview.get("entry_terms") or []) if isinstance(t, dict) and t.get("price") is not None]
    if len(terms) > 1 and all(t.get("weight") is not None and not t.get("price_to") for t in terms):
        for i, term in enumerate(terms):
            lines.append(f"Entry{'' if i == 0 else f' {i + 1}'}: {term['price']} ({term['weight']}%)")
    else:
        lines.append(f"Entry: {preview.get('entry')}")
    lines.append(f"SL: {preview.get('stop_loss')}")
    if preview.get("leverage") not in (None, "", 0):
        lines.append(f"Leverage: {leverage_label(preview['leverage'])}")
    for i, t in enumerate(preview.get("targets") or [], start=1):
        price = t.get("price") if isinstance(t, dict) else t
        share = t.get("close_percent") if isinstance(t, dict) else None
        lines.append(f"TP{i}: {price}" + (f" ({share}%)" if share is not None else ""))
    if preview.get("stop_close"):
        lines.append(f"Stop close: {preview['stop_close']}")
    return "\n".join(lines)


class _ChannelOrigin:
    """Carries the stored channel and ORIGINAL publish time into the historical handler (its origin reader needs these)."""
    def __init__(self, chat_id, title, published_at, message_id=None):
        self.chat = SimpleNamespace(id=chat_id, title=title, username=None)
        self.date = published_at
        self.message_id = message_id


async def _follow_forward_preview(query, context, db_session, db_user, preview: Dict[str, Any]) -> None:
    """«متابعة»: WATCH only, through the existing creation_service.create_watch_from_review_async. Never publishes."""
    if not _is_forward(preview):
        await query.answer("⚠️ هذه المعاينة ليست لرسالة محوّلة.", show_alert=True)
        return
    blockers = preview_blockers(preview)
    if blockers:
        await query.answer("⚠️ " + blockers[0], show_alert=True)
        return
    if db_session is None or db_user is None:
        await query.answer("⚠️ تعذّرت المتابعة الآن. أعد المحاولة.", show_alert=True)
        return
    try:
        published_at = datetime.fromisoformat(str(preview.get("message_date")))
    except (TypeError, ValueError):
        published_at = None
    trade_data = {
        "asset": preview["asset"], "side": preview["side"], "entry": preview["entry"],
        "stop_loss": preview["stop_loss"], "targets": preview["targets"],
        "market": preview.get("market"), "entry_kind": preview.get("entry_kind"),
    }
    from capitalguard.application.services.trade_service import TradeService
    from capitalguard.interfaces.telegram.helpers import get_service
    trade_service = get_service(context, "trade_service", TradeService)
    await query.answer()
    try:
        result = await trade_service.create_watch_from_review_async(
            user_id=str(db_user.telegram_user_id), trade_data=trade_data, original_text=preview.get("raw_text"),
            original_published_at=published_at, channel_info=preview.get("channel_info"), db_session=db_session)
    except Exception as exc:
        log.warning("text-signal follow failed: error_type=%s", type(exc).__name__)
        result = {"success": False, "code": "ERROR"}
    if not result.get("success"):
        reason = _FOLLOW_REFUSALS.get(str(result.get("code")), "تعذّر إنشاء المتابعة. لم يُنشأ شيء.")
        await query.message.reply_html(f"❌ {_h(reason)}")
        return
    clear_preview(context)
    _unregister_pid(preview.get("pid"))
    try:
        await query.edit_message_text(
            f"👁️ <b>تمت المتابعة</b> (#{_h(str(result.get('trade_id')))})\nتُتابَع من وقت نشرها الأصلي ولم يُنشر شيء.",
            parse_mode="HTML")
    except Exception as exc:
        log.debug("text-signal follow card edit failed: error_type=%s", type(exc).__name__)


class HandoffNotAcknowledged(RuntimeError):
    """Delivery finished without a proven receipt/result reply; the draft must be kept."""


async def _handoff_to_historical(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, preview: Dict[str, Any]) -> None:
    """Explicit analyst choice: replay the stored text through today's historical audit path.
    A minimal message/update proxy carries only the already verified forwarded fields.

    The corrected draft is kept until the simulation receipt is acknowledged; a failed handoff
    restores the card for edit/retry and never loses the corrected values."""
    query = update.callback_query
    if not _is_forward(preview):
        await query.answer("⚠️ المحاكاة متاحة في المسار التاريخي فقط.", show_alert=True)
        return
    if db_session is None or db_user is None:
        await query.answer("⚠️ تعذّر التحويل الآن. المسودة باقية، أعد المحاولة.", show_alert=True)
        return
    if not claim_preview_handoff(preview.get("pid")):
        await query.answer("انتظر حتى يكتمل تسليم هذه المسودة.", show_alert=True)
        return
    await query.answer()
    try:
        await query.edit_message_text("🕓 يُعامل النص الآن كتدقيق تاريخي…")
    except Exception as exc:
        log.debug("text-signal hist handoff notice edit failed: error_type=%s", type(exc).__name__)
    try:
        await run_historical_handoff(context.bot, update.effective_chat.id, update.effective_user,
                                     db_session, db_user, preview, context=context, claimed=True,
                                     fallback_message_id=query.message.message_id)
    except Exception as exc:
        release_preview_handoff(preview.get("pid"))
        log.warning("text-signal historical handoff failed: error_type=%s", type(exc).__name__)
        reason = str(exc) if isinstance(exc, HandoffNotAcknowledged) else \
            "تعذّر تسليم القيم المصححة للمحاكاة. المسودة باقية بقيمها، أعد المحاولة."
        try:
            await query.edit_message_text(render_preview_card(preview), parse_mode="HTML",
                                          reply_markup=preview_keyboard(preview))
            record_displayed_version(preview, query.message.message_id)
        except Exception as edit_exc:
            log.debug("text-signal handoff card restore failed: error_type=%s", type(edit_exc).__name__)
        await context.bot.send_message(chat_id=update.effective_chat.id, text="⚠️ " + reason)
        return
    # Acknowledged receipt only now: the draft version is consumed exactly once.
    if get_preview(context) is preview:
        clear_preview(context)
    _unregister_pid(preview.get("pid"))
    try:
        _tgts = "، ".join(str(r.get("price")) + (f" بحصة {r.get('close_percent')}%" if r.get("close_percent") is not None else " بحصة غير مذكورة")
                            for r in (preview.get("targets") or []) if isinstance(r, dict))
        await query.edit_message_text(
            "✅ تم استلام القيم المصححة وبدأت المحاكاة التاريخية.\n"
            f"الأصل: {preview.get('asset')} · الدخول: {preview.get('entry')} · وقف الخسارة: {preview.get('stop_loss')}\n"
            f"الأهداف: {_tgts or 'غير مذكورة'}\n"
            f"سبب التصحيح الموثق: {preview.get('edit_reason') or 'غير مذكور'}\n"
            "المقام: يدوي كما كتبته؛ الحصص غير المذكورة لا تُستبدل ولا تدخل مقاماً رسمياً.")
    except Exception as exc:
        log.debug("text-signal handoff receipt edit failed: error_type=%s", type(exc).__name__)


async def run_historical_handoff(bot, chat_id, actor, db_session, db_user, preview, *, context=None,
                                 fallback_message_id=None, claimed=False) -> Dict[str, Any]:
    """The one historical-simulation handoff, shared by the bot confirm button and the Web edit page.

    Contract: db_session/db_user are passed to the decorated handler BY NAME (its transaction
    layer injects them by name; positional passing collides and raised TypeError/502). The
    context must carry the real job_queue so the direct-path result is scheduled. Success
    requires an EXPLICIT receipt or scheduling proof bound to THIS correction request: a
    fresh correction_request_id is minted per confirm attempt and passed to the handler,
    which carries it into the result job's data and into its duplicate acknowledgement.
    Only the progress receipt reply / queued-retry note sent through this request's own
    proxy message, a newly scheduled result job whose data carries this exact request id
    (observed only through the queue's public jobs() interface — the real
    python-telegram-bot JobQueue has __slots__ and must never be monkeypatched or vars()-ed),
    or a duplicate acknowledgement echoing this exact request id counts. A result job
    scheduled for another request in the same chat during this call is NOT an
    acknowledgement for this draft. Any other reply is a refusal: it is held back (never
    shown as a start), the draft is kept with its latest values, and one Arabic reason is
    raised for the caller."""
    msg_date = datetime.fromisoformat(str(preview["message_date"])) if preview.get("message_date") else None
    ci = preview.get("channel_info") or {}
    if not ci.get("id") or not msg_date:
        raise HandoffNotAcknowledged("سياق المصدر غير مكتمل: قناة المصدر أو وقت النشر الأصلي غير مثبت، فلا محاكاة تاريخية.")
    if context is None or not callable(getattr(getattr(context, "job_queue", None), "run_once", None)):
        raise HandoffNotAcknowledged("تعذّرت متابعة المحاكاة الآن: مجدول النتيجة غير متاح. المسودة باقية، أعد المحاولة.")
    if not claimed and not claim_preview_handoff(preview.get("pid")):
        raise HandoffNotAcknowledged("هذه المسودة قيد التسليم أو سُلّمت. انتظر نتيجتها.")
    if not hasattr(actor, "first_name") or not hasattr(actor, "username"):
        # Web confirm carries only the verified Telegram id; the auth layer reads these fields.
        actor = SimpleNamespace(id=actor.id, first_name=getattr(actor, "first_name", None),
                                username=getattr(actor, "username", None))
    chat = SimpleNamespace(id=chat_id, type="private")
    replies, held_replies, scheduled = [], [], []

    def _is_receipt(text) -> bool:
        # The only explicit receipt replies the simulation path sends: progress (result queued)
        # and the queued-retry processing note. Everything else is a refusal/review reply.
        return str(text or "").startswith("📥") or "جارٍ معالجة الرسالة" in str(text or "")

    async def _reply_text(text, **kw):
        replies.append(text)
        if _is_receipt(text):
            return await bot.send_message(chat_id=chat_id, text=text, **kw)
        held_replies.append((text, kw))  # a refusal is not forwarded as if it were a start
        return SimpleNamespace(message_id=None)

    source_message_id = preview.get("source_message_id") or ci.get("message_id")
    if isinstance(source_message_id, int) and source_message_id > 0:
        # The real channel origin (channel + source post + original time), so source identity,
        # dedup and the direct-path gates see exactly what a genuine forward carries.
        origin = MessageOriginChannel(
            chat=Chat(id=ci["id"], type="channel", title=ci.get("title")),
            message_id=source_message_id, date=msg_date)
    else:
        origin = _ChannelOrigin(ci["id"], ci.get("title"), msg_date)
    from capitalguard.interfaces.telegram.historical_forwarding_handler import direct_historical_forward_handler
    # No synthesized source text. The handler retrieves and verifies the exact original from its receipt.
    proxy_message = SimpleNamespace(
        text=None, caption=None, photo=[], forward_origin=origin,
        chat=chat, chat_id=chat_id, from_user=actor,
        # Stable receiver identity across bot/Web/retry: the same draft redelivers to the same
        # receipt (dedup), never a second run.
        message_id=preview.get("card_message_id") or fallback_message_id or preview.get("message_id"),
        date=msg_date, edit_date=None, reply_to_message=None,
        reply_text=_reply_text, reply_html=_reply_text)
    proxy_update = SimpleNamespace(message=proxy_message, effective_chat=chat,
                                   effective_user=actor, effective_message=proxy_message,
                                   callback_query=None)
    job_queue = context.job_queue
    # Identity of this correction request itself (one confirm attempt of this draft).
    # The handler must echo it in the result job's data / duplicate acknowledgement;
    # anything scheduled for another request in this chat cannot acknowledge this draft.
    correction_request_id = uuid.uuid4().hex

    def _job_snapshot() -> Dict[int, Any]:
        # Public interface only: JobQueue.jobs() in python-telegram-bot. The real queue object
        # has __slots__ (no __dict__), so wrapping run_once or reading vars() raises TypeError
        # before the handler even runs; a before/after snapshot of public jobs proves scheduling.
        jobs = getattr(job_queue, "jobs", None)
        if not callable(jobs):
            return {}
        try:
            snapshot = {}
            for job in jobs():
                data = getattr(job, "data", None)
                snapshot[id(job)] = (
                    str(getattr(job, "name", "") or ""),
                    data.get("correction_request_id") if isinstance(data, dict) else None,
                )
            return snapshot
        except Exception:
            return {}

    _jobs_before = _job_snapshot()
    try:
        handler_result = await direct_historical_forward_handler(
            proxy_update, context, db_session=db_session, db_user=db_user,
            correction_request_id=correction_request_id,
            original_source=preview.get("original_source"), corrected_reading=preview)
    except Exception:
        if not claimed:
            release_preview_handoff(preview.get("pid"))
        raise
    scheduled.extend(name for job_id, (name, request_id) in _job_snapshot().items()
                     if job_id not in _jobs_before
                     and request_id == correction_request_id
                     and name.startswith(f"frictionless-historical:{chat_id}:"))
    duplicate_ack = (isinstance(handler_result, dict)
                     and handler_result.get("accepted") is True
                     and handler_result.get("duplicate") is True
                     and handler_result.get("correction_request_id") == correction_request_id)
    if preview.get("original_source"):
        acknowledged = bool(scheduled) and isinstance(handler_result, dict) and (
            handler_result.get("accepted") is True
            and handler_result.get("correction_request_id") == correction_request_id
            and handler_result.get("receipt_id") == preview["original_source"].get("receipt_id"))
    else:
        # Legacy caller/mocks; real Direct refuses a correction lacking a persisted source binding.
        acknowledged = duplicate_ack or any(_is_receipt(t) for t in replies) or bool(scheduled)
    if not acknowledged:
        if not claimed:
            release_preview_handoff(preview.get("pid"))
        reason = ""
        if held_replies:
            first = str(held_replies[0][0] or "").strip().splitlines()
            candidate = first[0].strip().lstrip("⚠️ℹ️🚫 ").strip() if first else ""
            if any("\u0600" <= ch <= "\u06ff" for ch in candidate):
                reason = candidate[:300]
        raise HandoffNotAcknowledged(
            (reason + " " if reason else "")
            + "المسودة باقية بقيمها المصححة، عدّلها أو أعد المحاولة.")
    for text, kw in held_replies:  # accepted after all: nothing the path said is swallowed
        await bot.send_message(chat_id=chat_id, text=text, **kw)
    return {"accepted": True, "correction_request_id": correction_request_id,
            "replies": len(replies), "scheduled": scheduled,
            "duplicate": duplicate_ack,
            "batch_id": handler_result.get("batch_id") if isinstance(handler_result, dict) else None,
            "receipt_id": handler_result.get("receipt_id") if isinstance(handler_result, dict) else None,
            "source_message_id": source_message_id if isinstance(source_message_id, int) else None}


# ---------- field correction (preview-specific; shares only validation helpers) ----------

def validate_field_input(field: str, text: str):
    """(value, error). '-' clears notes/leverage. Shares validation helpers only — never the
    forward path's correction machinery."""
    from capitalguard.interfaces.telegram.parsers import parse_number, parse_targets_list
    from capitalguard.interfaces.telegram.leverage_text import strict_leverage
    raw = (text or "").strip()
    if field in ("notes", "leverage", "valid_until") and raw == "-":
        return None, None
    if field == "asset":
        value = raw.upper().lstrip("#")
        return (value, None) if 2 <= len(value) <= 20 and value.replace("/", "").isalnum() else (None, "رمز غير صالح.")
    if field == "side":
        value = {"شراء": "LONG", "لونج": "LONG", "LONG": "LONG", "BUY": "LONG",
                 "بيع": "SHORT", "شورت": "SHORT", "SHORT": "SHORT", "SELL": "SHORT"}.get(raw.upper())
        return (value, None) if value else (None, "الاتجاه يجب أن يكون LONG أو SHORT.")
    if field in ("entry", "stop_loss"):
        value = parse_number(raw)
        return (value, None) if value is not None and value > 0 else (None, "رقم غير صالح.")
    if field == "stop_close":
        if raw in ("-", "—"):
            return None, None
        value = raw.lower()
        return (value, None) if value in {"15m", "30m", "1h", "2h", "4h", "1d"} else (None, "شرط إغلاق غير معتمد. مثال: 1h")
    if field == "targets":
        value = parse_targets_list(raw.split())
        return (value, None) if value else (None, "أهداف غير صالحة. مثال: 61000 62000@50")
    if field == "leverage":
        value = strict_leverage(raw)
        return (value, None) if value is not None else (None, "رافعة غير صالحة (عدد صحيح 1..125).")
    if field == "valid_until":
        from datetime import datetime, timezone
        try:
            value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None, "موعد صلاحية غير صالح. مثال: 2026-12-24T09:04:00+00:00"
        if value.tzinfo is None or value <= datetime.now(timezone.utc):
            return None, "موعد الصلاحية يجب أن يكون مستقبلياً بمنطقة زمنية."
        return value.astimezone(timezone.utc).isoformat(), None
    if field == "notes":
        return (raw, None) if raw else (None, "ملاحظة فارغة.")
    if field == "edit_reason":
        return (raw[:500], None) if raw else (None, "سبب فارغ.")
    return None, "حقل غير معروف."


# One message, same preview and reply registry. Omitted or empty fields are unchanged.
_VALUE_FIELDS = ("asset", "side", "market", "order_type", "entry", "targets", "stop", "stop_condition", "leverage", "notes", "market_slippage_pct", "valid_until")


def _value_terms(preview):
    targets = preview.get("targets") or []
    terms = preview.get("entry_terms") or []
    entry = preview.get("entry")
    if len(terms) > 1 and all(t.get("price") and not t.get("price_to") for t in terms):
        entry = " ".join(f"{t['price']}@{t['weight'] if t.get('weight') is not None else '-'}" for t in terms)
    elif len(terms) == 1 and terms[0].get("price") and terms[0].get("price_to"):
        entry = f"{terms[0]['price']}..{terms[0]['price_to']}"
    elif preview.get("entry_high") is not None and entry is not None:
        entry = f"{entry}..{preview['entry_high']}"
    from capitalguard.domain.preview_binding import market_slippage_pct
    return {
        "market_slippage_pct": market_slippage_pct(preview.get('market_slippage_pct')) if not _is_forward(preview) and str(preview.get('order_type')).upper() == 'MARKET' else None,
        "asset": preview.get("asset"), "side": preview.get("side"), "market": preview.get("market"),
        "order_type": preview.get("order_type"),
        "entry": entry,
        # An unstated share templates as "@-", never "@0": a written zero and
        # an unstated share are different facts in the signed review.
        "targets": " ".join(
            f"{row['price']}@{row['close_percent'] if row.get('close_percent') is not None else '-'}"
            for row in targets if isinstance(row, dict) and row.get('price') is not None),
        "stop": preview.get("stop_loss"), "stop_condition": preview.get("stop_close") or (None if preview.get("stop_condition_unread") else "touch"),
        "leverage": preview.get("leverage"), "notes": preview.get("notes"),
        "valid_until": preview.get("valid_until"),
    }


def _template_value(value):
    return " ".join((format(value, "f") if isinstance(value, Decimal) else str(value or "")).splitlines())


def _weights(raw, *, max_rows, allow_unstated=False):
    """Read explicit shares using the existing numeric parser, without dropping invalid rows.

    Rows may carry "@-" for a share the author never stated; it stays None
    (never a written 0). Stated shares total at most 100; below 100 the
    remainder is declared, never normalized."""
    from capitalguard.interfaces.telegram.parsers import parse_number

    parts = raw.split()
    if not 1 <= len(parts) <= max_rows:
        raise ValueError("عدد المستويات غير صالح.")
    rows = []
    for part in parts:
        price_text, sep, share_text = part.partition("@")
        price = parse_number(price_text)
        # Only the deliberate "@-" marker means unstated. A stated but
        # malformed share ("@0,47", "@abc", "@") is refused here, before
        # any draft mutation; it must never fall through to the null that
        # "@-" carries.
        # Bare target (no "@") beside stated shares is unstated too —
        # Mini App preview generates exactly that form.
        unstated = bool(allow_unstated and (not sep or share_text.strip() == "-"))
        if unstated:
            share = None
        else:
            share = parse_number(share_text.removesuffix("%").removesuffix("٪")) if sep else (Decimal(100) if len(parts) == 1 else None)
        if price is None or price <= 0 or (share is None and not unstated) \
                or (share is not None and not 0 <= share <= 100):
            raise ValueError("صيغة المستوى: السعر@النسبة. مثل 100@60 95@40"
                             + ("، أو 95@- لحصة غير مذكورة." if allow_unstated else "."))
        rows.append((price, share))
    # Canonical precision refusal before the total check: a finer written
    # share is refused for its precision, never masked by a total message.
    from capitalguard.domain.value_objects import (
        SHARE_PRECISION_REFUSAL_AR, share_precision_is_storable)
    if any(share is not None and not share_precision_is_storable(share)
           for _, share in rows):
        raise ValueError(SHARE_PRECISION_REFUSAL_AR)
    stated = [share for _, share in rows if share is not None]
    if sum(stated, Decimal(0)) > 100 or len({p for p, _ in rows}) != len(rows):
        raise ValueError("مجموع النسب المذكورة لا يتجاوز 100% (والباقي معلن) والأسعار غير مكررة.")
    return rows


def _apply_values_text(preview, text):
    if len(text or "") > 2000:
        raise ValueError("رسالة التعديل طويلة.")
    parts = {}
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        name, sep, value = line.strip().partition("=")
        key = name.strip().lower()
        if not sep or key not in _VALUE_FIELDS or key in parts:
            raise ValueError("استخدم حقلاً واحدًا في كل سطر دون تكرار: field=value.")
        parts[key] = value.strip()
    return apply_preview_value_fields(preview, parts)


def _clear_resolved_unread_numbers(result, resolved_values) -> None:
    """Drop only the unread numbers the entered values themselves resolve.

    One entered value settles one unread occurrence of that value; every
    other unread number — an unresolved stop or target beside a confirmed
    entry, say — stays named and blocking. A cut-off number (``2.``) is
    never settled by entering its integer part."""
    unread = result.get("unread_numbers")
    if not unread or not resolved_values:
        return
    remaining = list(resolved_values)
    kept = []
    for number in unread:
        canonical = _canonical_number(number)
        if isinstance(canonical, Decimal) and not str(number).strip().endswith(".") \
                and canonical in remaining:
            remaining.remove(canonical)
        else:
            kept.append(number)
    if kept:
        result["unread_numbers"] = kept
    else:
        result.pop("unread_numbers", None)


def apply_preview_value_fields(preview, parts):
    """One existing draft validator for both Web controls and the hidden text fallback."""
    from capitalguard.application.services.stop_close_evidence import normalize_stop_close

    if not parts or any(key not in _VALUE_FIELDS or not isinstance(val, str) for key, val in parts.items()):
        raise ValueError("لا توجد حقول صالحة للتعديل.")
    base = _value_terms(preview)
    changes = {key: val for key, val in parts.items() if val and val != _template_value(base[key])}
    # Explicitly submitting entry/targets/stop is the analyst's documented
    # confirmation of those values even when unchanged: reapplying them
    # clears only the unread evidence those entered values themselves
    # resolve, never every unread number.
    for key in ("entry", "targets", "stop", "order_type"):
        if parts.get(key):
            changes.setdefault(key, parts[key])
    if not changes:
        raise ValueError("لا توجد قيم جديدة.")
    result = dict(preview, values_edited=True)
    if "order_type" in changes:
        result["order_type_chosen"] = True
    resolved_unread_values: List[Decimal] = []
    for key, val in changes.items():
        if key == "market":
            market = {v.lower(): v for v in _MARKETS}.get(val.lower())
            if not market:
                raise ValueError("السوق يجب أن يكون Spot أو Futures.")
            result["market"] = market
        elif key == "order_type":
            if val.upper() not in _ORDER_TYPES:
                raise ValueError("نوع الطلب: LIMIT أو MARKET أو STOP_MARKET.")
            result[key] = val.upper()
            result.pop('order_type_inferred', None)
        elif key == 'market_slippage_pct':
            from capitalguard.domain.preview_binding import market_slippage_pct
            result[key] = market_slippage_pct(val)
        elif key == "entry":
            if ".." in val:
                from capitalguard.interfaces.telegram.parsers import parse_number
                start, _, end = val.partition("..")
                lower, upper = parse_number(start), parse_number(end)
                if lower is None or upper is None or lower <= 0 or upper <= 0 or lower == upper:
                    raise ValueError("أدخل حدّين موجبين ومختلفين للنطاق. مثال: 95..100.")
                result.update(entry=lower, entry_high=upper, entry_kind="ZONE",
                              entry_terms=[{"price": lower, "price_to": upper}])
                resolved_unread_values += [lower, upper]
            else:
                rows = _weights(val, max_rows=12, allow_unstated=True)
                if any(w == 0 for _, w in rows if w is not None):
                    raise ValueError("وزن كل دخول مذكور يجب أن يكون أكبر من صفر؛ "
                                     "الصفر الصريح لا يموّل مستوى، احذفه أو اذكر حصته.")
                result["entry"] = rows[0][0]
                result["entry_kind"] = "LADDER" if len(rows) > 1 else "LIMIT"
                result.pop("entry_high", None)
                result.pop("entry_terms", None)
                if len(rows) > 1:
                    result["entry_terms"] = [{"price": p, "weight": w} for p, w in rows]
                resolved_unread_values += [p for p, _ in rows]
                if len(rows) > 1 and all(w is not None for _, w in rows):
                    # Confirming the legs also resolves a stated average
                    # derived from exactly those legs and weights.
                    planned = sum((w for _, w in rows), Decimal(0))
                    if planned > 0:
                        resolved_unread_values.append(
                            sum((p * w for p, w in rows), Decimal(0)) / planned)
            result.pop("entry_unread", None)
            result.pop("entry_note", None)  # Old range/ladder text would misdescribe an explicitly replaced entry.
            result.pop("entry_resolved_from_market", None)
            result.pop("entry_market_source", None)
            result.pop("entry_market_conflict", None)
        elif key == "targets":
            rows = _weights(val, max_rows=12, allow_unstated=True)
            targets = [{"price": p, "close_percent": float(w) if w is not None else None}
                       for p, w in rows]
            # Literal precision before float: finer than stored 0.01%
            # refuses with the canonical Arabic reason, never collapses.
            from capitalguard.domain.value_objects import (
                SHARE_PRECISION_REFUSAL_AR, share_precision_is_storable)
            if any(w is not None and not share_precision_is_storable(w) for _, w in rows):
                raise ValueError(SHARE_PRECISION_REFUSAL_AR)
            result["targets"] = targets
            resolved_unread_values += [p for p, _ in rows]
        elif key == "stop_condition":
            close = normalize_stop_close(val)
            if val.lower() != "touch" and (not close or int(close[:-1]) <= 0):
                raise ValueError("الوقف: touch أو إطار إغلاق مثل 1h.")
            result["stop_close"] = close
            result.pop("stop_direction", None)
            result.pop("stop_condition_unread", None)
        else:
            field = "stop_loss" if key == "stop" else key
            value, error = validate_field_input(field, val)
            if error:
                raise ValueError(error)
            if key == "notes" and value and len(value) > 500:
                raise ValueError("الملاحظات لا تتجاوز 500 حرف.")
            result[field] = value
            if key == "stop" and isinstance(value, Decimal):
                resolved_unread_values.append(value)
    _clear_resolved_unread_numbers(result, resolved_unread_values)
    if _is_forward(result) or str(result.get('order_type')).upper() != 'MARKET':
        if 'market_slippage_pct' in changes:
            raise ValueError('الانزلاق المسموح لأمر MARKET فقط.')
        result.pop('market_slippage_pct', None)
    if (result.get("entry_resolved_from_market") or result.get("entry_market_source")
            or result.get("entry_market_conflict")) \
            and any(result[k] != preview.get(k) for k in ("asset", "market")):
        # The original candle price, its provenance and any refusal of it belong
        # to the previous symbol/market; none may ride onto the new one.
        if result.get("entry_resolved_from_market"):
            result["entry"] = None
        result.pop("entry_resolved_from_market", None)
        result.pop("entry_market_source", None)
        result.pop("entry_market_conflict", None)
    inferred = dict(result.get("inferred") or {})
    for key in changes:
        inferred.pop({"stop": "stop_loss"}.get(key, key), None)
    result["inferred"] = inferred
    # Inference first, candle verdict second: the candle's market is compared
    # against the final market, chosen or inferred, never a still-empty one —
    # a Spot candle price must not become an approvable Futures entry when
    # leverage or SHORT infers Futures during the same edit.
    _apply_clue_inference(result)
    _reevaluate_candle_entry(result)
    if _is_spot(result) and (result.get("side") == "SHORT" or _has_leverage(result)):
        raise ValueError("Spot يدعم LONG فقط وبدون رافعة.")
    if blockers := _level_blockers(result):
        raise ValueError(blockers[0])
    # The documented quote belongs to one asset/market/order type: a change
    # to any of them voids it (the correction save fetches a fresh one for
    # that identity change, and the approve entry always refreshes; until
    # then the named unavailable blocker stands instead of a silent
    # approvable card). Slippage/stop/target edits keep the quote and
    # preview_blockers recomputes the band on it at once, with no live
    # fetch on the save.
    result.pop("core_review_refusal", None)
    if not _is_market_creation_preview(result):
        result.pop(MARKET_QUOTE_KEY, None)
        result.pop(MARKET_QUOTE_UNAVAILABLE_KEY, None)
    elif (str(result.get("asset") or "").upper() != str(preview.get("asset") or "").upper()
            or _market_preview_market(result) != _market_preview_market(preview)
            or str(preview.get("order_type") or "").upper() != "MARKET"):
        result.pop(MARKET_QUOTE_KEY, None)
        result[MARKET_QUOTE_UNAVAILABLE_KEY] = True
    return result


def _private_editor_actor(actor, message):
    uid = getattr(actor, "id", None)
    return uid if (uid and getattr(getattr(message, "chat", None), "type", None) == "private"
                   and getattr(message, "chat_id", None) == uid) else None


async def _open_values_prompt(update, context, db_user, preview):
    query = update.callback_query
    actor = _private_editor_actor(getattr(query, "from_user", None), query.message)
    if not actor or not _is_analyst_user(update, db_user) or not getattr(db_user, "is_active", False):
        await query.answer("⚠️ التعديل للمحلّل النشط في محادثته الخاصة فقط.", show_alert=True)
        return
    if not preview.get("card_message_id") or query.message.message_id != preview["card_message_id"]:
        await query.answer("⚠️ هذه بطاقة سابقة. افتح «تعديل القيم نصياً» من أحدث بطاقة معاينة أسفل المحادثة.", show_alert=True)
        return
    values = _value_terms(preview)
    template = "\n".join(f"{key}={_template_value(val)}" for key, val in values.items())
    await query.answer()
    prompt = await query.message.reply_html(
        "✏️ <b>تعديل القيم في رسالة واحدة</b>\n"
        "ردّ على هذه الرسالة بالأسطر التي تريد تغييرها فقط. احتفظ بأسماء الحقول كما هي.\n"
        "الدخول والأهداف: <code>100</code> لسعر واحد، أو مثل <code>\u2066100@40 95@35 90@25\u2069</code>. مجموع الأوزان أو الحصص لا يتجاوز 100 والباقي معلن. وللدخول بنطاق (أمر واحد 100% عند أول حافة): <code>\u206695..100\u2069</code>.\n"
        "الوقف: touch للمس السعر، أو مثل 1h لإغلاق الشمعة. اكتب - لمسح الملاحظات أو الرافعة.\n"
        "الردّ يحفظ المعاينة فقط. لا ينشر توصية.\n"
        + ("لاستبدال النطاق أو الدخول المتعدد بدخول مفرد من اختيارك، اكتب entry=السعر@100.\n"
           if preview.get("entry_high") or preview.get("entry_terms") or preview.get("entry_unread") or preview.get("unread_numbers")
           or str(preview.get("entry_kind")).upper() in {"ZONE", "LADDER"} else "")
        + "\n"
        f"<pre>{_h(template)}</pre>",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("↩️ إلغاء التعديل", callback_data=f"txtrec:back:{preview['pid']}")]]),
    )
    if get_preview(context) is preview and not preview_edit_in_progress(preview["pid"]):
        _unregister_pid(preview["pid"])
        preview["awaiting_field"] = "values"
        _register_edit_prompt(query.message.chat_id, prompt.message_id, preview['pid'], 'values')
        _EDIT_REGISTRY[(query.message.chat_id, prompt.message_id)].update(actor=actor, snapshot=values)


async def save_preview_values(user_data, bot, actor, preview, changed, *, replacement=None):
    """Edit the current Telegram card once. No recommendation or publication is written."""
    old_pid = preview["pid"]
    if user_data.get(PREVIEW_KEY) is not preview or preview_edit_in_progress(old_pid):
        return False
    _VALUE_SAVES.add(old_pid)
    try:
        changed.update(pid=uuid.uuid4().hex[:12], awaiting_field=None)
        body, keyboard = render_preview_card(changed), preview_keyboard(changed)
        try:
            await bot.edit_message_text(chat_id=actor, message_id=preview["card_message_id"],
                                        text=body, parse_mode="HTML", reply_markup=keyboard)
        except Exception as exc:
            log.debug("text-signal card re-render failed: error_type=%s", type(exc).__name__)
            if replacement is None or user_data.get(PREVIEW_KEY) is not preview:
                raise
            # The replacement is the only live card: strip the old
            # card's approve/edit buttons first, or they stay pressable
            # and answer with no instructions (live re-check cc524792).
            try:
                await bot.edit_message_reply_markup(
                    chat_id=actor, message_id=preview["card_message_id"],
                    reply_markup=None)
            except Exception as strip_exc:
                log.debug("old preview card strip failed: error_type=%s",
                          type(strip_exc).__name__)
            sent = await replacement(body, reply_markup=keyboard)
            changed["card_message_id"] = sent.message_id
        if user_data.get(PREVIEW_KEY) is not preview or not pid_matches(preview, old_pid):
            return False
        _unregister_pid(old_pid)
        preview.clear()
        preview.update(changed)
        record_displayed_version(preview, preview.get("card_message_id"))
        return True
    finally:
        _VALUE_SAVES.discard(old_pid)


async def text_signal_correction(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The reply filter guarantees only replies to a registered edit prompt
    arrive here, so plain typed text stays unowned. Updates the preview field and re-renders ONLY the
    preview card. Distinct state keys from the forward path — an in-flight forward review in the same
    chat is untouched."""
    message = update.message
    reply_to = getattr(message, "reply_to_message", None)
    entry = _EDIT_REGISTRY.get((message.chat_id, getattr(reply_to, "message_id", None)))
    if not entry or entry.get("saving"):
        return
    preview = get_preview(context)
    if preview and pid_matches(preview, entry["pid"]) and preview_edit_in_progress(entry["pid"]):
        await message.reply_text("انتظر حتى يكتمل تسليم هذه المسودة.")
        return
    if not preview or not pid_matches(preview, entry["pid"]) or not preview_is_fresh(preview):
        _unregister_edit_prompt(message.chat_id, reply_to.message_id)
        await message.reply_text("⌛ هذه المعاينة لم تعد صالحة. أعد إرسال النص.")
        return
    if preview.get("review_only") is True and not _review_actor_matches(preview, message.from_user, message):
        return
    field = entry["field"]
    if field == "values":
        if _private_editor_actor(getattr(message, "from_user", None), message) != entry.get("actor") or not entry.get("actor"):
            return
        db_user = _resolve_db_user(update)
        if not _is_analyst_user(update, db_user) or not getattr(db_user, "is_active", False):
            return
        if _is_forward(preview) or entry.get("snapshot") != _value_terms(preview):
            _unregister_edit_prompt(message.chat_id, reply_to.message_id)
            await message.reply_text("⌛ تغيّرت هذه المعاينة. افتح تعديل القيم منها مرة أخرى.")
            return
        try:
            changed = _apply_values_text(preview, message.text)
        except (ValueError, ArithmeticError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else "القيم الرقمية غير صالحة."
            await message.reply_text(f"❌ {reason} ردّ مرة أخرى على رسالة التعديل.")
            return
        # Fresh documented quote only when the quote's identity changed
        # (asset/market/order type); a stop/targets/slippage save
        # recomputes the band blocker on the stored quote instead of
        # fetching a live price, as a Web values save does.
        if _market_quote_refresh_needed(preview, changed):
            await refresh_market_quote(context, changed)
        try:
            if not await save_preview_values(context.user_data, context.bot, message.chat_id, preview, changed,
                                             replacement=message.reply_html):
                return
        except Exception as exc:
            log.debug("text-signal card save failed: error_type=%s", type(exc).__name__)
            await message.reply_text("لم تُحفظ القيم لأن البطاقة لم تتحدّث. ردّ مرة أخرى للمحاولة.")
            return
        try:
            await context.bot.delete_message(chat_id=message.chat_id, message_id=reply_to.message_id)
        except Exception as exc:
            log.debug("text-signal prompt cleanup failed: error_type=%s", type(exc).__name__)
        return
    if not _is_forward(preview):
        _unregister_edit_prompt(message.chat_id, reply_to.message_id)
        await message.reply_text("افتح «تعديل القيم نصياً» من بطاقة المعاينة.")
        return
    value, error = validate_field_input(field, message.text or "")
    if error:
        await message.reply_text(f"❌ {error} ردّ مرة أخرى على رسالة التعديل.")
        return
    preview[field] = value
    # The analyst's typed choice replaces any inference of that same field:
    # without dropping the tag, revalidation would silently rewrite a typed
    # LONG back to an inferred SHORT instead of exposing the conflict.
    inferred = dict(preview.get("inferred") or {})
    inferred.pop(field, None)
    preview["inferred"] = inferred
    if field != "entry":
        _apply_clue_inference(preview)
        _reevaluate_candle_entry(preview)
    if field == "entry":
        preview.pop("entry_resolved_from_market", None)  # a number the analyst typed is not a candle price
        preview.pop("entry_market_source", None)
        preview.pop("entry_market_conflict", None)
    preview["awaiting_field"] = None
    _unregister_edit_prompt(message.chat_id, reply_to.message_id)
    card_id = preview.get("card_message_id")
    if card_id:
        try:
            await context.bot.edit_message_text(
                chat_id=message.chat_id, message_id=card_id,
                text=render_preview_card(preview), parse_mode="HTML",
                reply_markup=preview_keyboard(preview))
            record_displayed_version(preview, card_id)
            try:
                await context.bot.delete_message(chat_id=message.chat_id, message_id=reply_to.message_id)
            except Exception as exc:
                log.debug("text-signal prompt cleanup failed: error_type=%s", type(exc).__name__)
            return
        except Exception as exc:
            log.debug("text-signal card re-render failed: error_type=%s", type(exc).__name__)
    sent = await message.reply_html(render_preview_card(preview), reply_markup=preview_keyboard(preview))
    record_displayed_version(preview, getattr(sent, "message_id", None))


# ---------- registration ----------

def register_text_signal_handlers(app: Application) -> None:
    from capitalguard.infrastructure.db.uow import uow_transaction
    from capitalguard.interfaces.telegram.auth import require_active_user
    guarded = uow_transaction(require_active_user(text_signal_callback))
    app.add_handler(CallbackQueryHandler(guarded, pattern=r"^txtrec:(ed|ot|mk|back|skip|hist|no|fw|rr|cf|resume|sh):"), group=1)
    async def consume_registered_reply(update, context):
        await text_signal_correction(update, context)
        raise ApplicationHandlerStop

    # An exact registered reply belongs to the preview, not an older creation
    # conversation or the fallback text reader. Ordinary text is never caught.
    app.add_handler(
        MessageHandler(filters.REPLY & filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE & _PREVIEW_EDIT_REPLY,
                       consume_registered_reply),
        group=0,
    )
