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
import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from html import escape as _h
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, ContextTypes, MessageHandler, filters

log = logging.getLogger(__name__)

PREVIEW_KEY = "txtsig_preview"
PREVIEW_TTL_SECONDS = 1800  # matches CONVERSATION_TIMEOUT_CREATION
CALLBACK_PREFIX = "txtrec"

_EDITABLE_FIELDS = ("asset", "side", "entry", "stop_loss", "targets", "leverage", "notes")
_FIELD_LABELS = {
    "asset": "الأصل", "side": "الاتجاه", "entry": "الدخول", "stop_loss": "الوقف",
    "targets": "الأهداف", "leverage": "الرافعة", "notes": "الملاحظات",
}
_ORDER_TYPES = ("LIMIT", "MARKET", "STOP_MARKET")
_MARKETS = ("Futures", "Spot")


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


def _unregister_pid(pid: str) -> None:
    for key in [k for k, v in _EDIT_REGISTRY.items() if v.get("pid") == pid]:
        _EDIT_REGISTRY.pop(key, None)


class _PreviewEditReplyFilter(filters.BaseFilter):
    def filter(self, update) -> bool:
        m = getattr(update, "message", None)
        r = getattr(m, "reply_to_message", None) if m else None
        return bool(r) and (m.chat_id, r.message_id) in _EDIT_REGISTRY


_PREVIEW_EDIT_REPLY = _PreviewEditReplyFilter()


# ---------- preview state ----------

def new_preview_state(raw_text: str, data: Dict[str, Any], message_id: Optional[int], message_date) -> Dict[str, Any]:
    """One preview per chat: the parsed reading, exactly as returned, plus explicit user choices
    (order_type/market start UNSET when the reading did not state them — never pre-chosen)."""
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
        "targets": list(data.get("targets") or []),
        "market": data.get("market"),          # as read; None => analyst must choose
        "leverage": data.get("leverage"),      # as read; None => no leverage line
        "entry_kind": data.get("entry_kind"),
        "entry_note": data.get("entry_note"),  # range/ladder note, shown like the historical path
        "notes": None,
        "order_type": None,                    # never pre-chosen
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


# ---------- validation (shared by the card renderer and the approve entry: defense in depth) ----------

def _is_spot(preview: Dict[str, Any]) -> bool:
    return str(preview.get("market") or "").strip().lower() == "spot"


def _has_leverage(preview: Dict[str, Any]) -> bool:
    lev = preview.get("leverage")
    return lev not in (None, "", 0)


def _is_forward(preview: Dict[str, Any]) -> bool:
    """A forwarded-text draft: it can only be FOLLOWED (a watch item). It never publishes."""
    return preview.get("source") == "forward"


def preview_blockers(preview: Dict[str, Any]) -> List[str]:
    """Arabic, user-visible reasons the preview cannot be approved yet. Empty list = approvable."""
    blockers: List[str] = []
    missing = [lbl for key, lbl in (("asset", "الأصل"), ("side", "الاتجاه"), ("entry", "الدخول"),
                                    ("stop_loss", "الوقف"), ("targets", "الأهداف"))
               if preview.get(key) in (None, "", [])]
    if missing:
        blockers.append("حقول ناقصة: " + "، ".join(missing))
    if not preview.get("market") and not _is_forward(preview):
        blockers.append("اختر السوق (Futures أو Spot)")
    if not preview.get("order_type") and not _is_forward(preview):
        blockers.append("اختر نوع الطلب (LIMIT أو MARKET أو STOP_MARKET)")
    if _is_spot(preview) and str(preview.get("side") or "").upper() == "SHORT":
        blockers.append("سبوت يدعم الاتجاه LONG فقط — عدّل الاتجاه أو السوق")
    if _is_spot(preview) and _has_leverage(preview):
        blockers.append("الرافعة للفيوتشر فقط — احذف الرافعة أو اختر Futures")
    blockers.extend(_level_blockers(preview))
    return blockers


def _level_blockers(preview: Dict[str, Any]) -> List[str]:
    """Entry/stop/target order for the read side, with the same rules the core applies at publish
    (LONG: stop < entry < targets; SHORT: targets < entry < stop). MARKET is skipped: the core uses the live
    price as its entry. Missing or unreadable values are reported by the missing-fields blocker, not here."""
    side = str(preview.get("side") or "").upper()
    if side not in ("LONG", "SHORT") or str(preview.get("order_type") or "").upper() == "MARKET":
        return []
    try:
        entry, stop = Decimal(str(preview["entry"])), Decimal(str(preview["stop_loss"]))
        prices = [Decimal(str(t["price"])) for t in (preview.get("targets") or [])]
    except (KeyError, TypeError, ArithmeticError, ValueError):
        return []
    if not prices:
        return []
    if side == "LONG":
        if stop >= entry:
            return ["مستويات غير متسقة: في LONG يجب أن يكون الوقف أقل من الدخول"]
        if any(p <= entry for p in prices):
            return ["مستويات غير متسقة: في LONG يجب أن تكون الأهداف أعلى من الدخول"]
    else:
        if stop <= entry:
            return ["مستويات غير متسقة: في SHORT يجب أن يكون الوقف أعلى من الدخول"]
        if any(p >= entry for p in prices):
            return ["مستويات غير متسقة: في SHORT يجب أن تكون الأهداف أقل من الدخول"]
    return []


def seed_draft_from_preview(preview: Dict[str, Any]) -> Dict[str, Any]:
    """The complete draft written into DRAFT_KEY by the approve entry point. order_type and market
    are always present (approval is blocked until both are chosen). leverage_x only when stated."""
    draft: Dict[str, Any] = {
        "input_mode": "text_signal",
        "asset": str(preview["asset"]).strip().upper(),
        "side": str(preview["side"]).strip().upper(),
        "entry": preview["entry"],
        "stop_loss": preview["stop_loss"],
        "targets": preview["targets"],
        "market": "Spot" if _is_spot(preview) else "Futures",
        "order_type": str(preview["order_type"]).strip().upper(),
    }
    if _has_leverage(preview):
        from capitalguard.interfaces.telegram.leverage_text import strict_leverage
        lev = strict_leverage(str(preview["leverage"]).lower().replace("x", ""))
        if lev is not None:
            draft["leverage_x"] = lev
    if preview.get("notes"):
        draft["notes"] = preview["notes"]
    return draft


# ---------- rendering ----------

def _fmt(value: Any) -> str:
    if value in (None, "", []):
        return "—"
    if isinstance(value, (int, float, Decimal)):
        # Trailing zeros are noise ('1422.10000000' from a Decimal column); normalize() drops them, 'f' avoids exponents.
        return _h(format(Decimal(str(value)).normalize(), "f"))
    return _h(str(value))


def _fmt_targets(targets: List[Dict[str, Any]]) -> str:
    if not targets:
        return "—"
    parts = []
    for t in targets:
        pct = t.get("close_percent") or 0
        tag = f" ({int(pct)}%)" if pct else ""
        parts.append(_fmt(t.get("price")) + tag)
    return "، ".join(parts)


def render_preview_card(preview: Dict[str, Any]) -> str:
    side = str(preview.get("side") or "").upper()
    icon = "🟢" if side == "LONG" else "🔴" if side == "SHORT" else "⚪"
    entry = _fmt(preview.get("entry"))
    if preview.get("entry") in (None, "") and str(preview.get("entry_kind") or "").upper() in {"MARKET", "ZONE"}:
        entry = "بالسعر الحالي (لم يُحدَّد رقم)"
    fwd = _is_forward(preview)
    lines = [
        ("🔎 <b>معاينة رسالة محوّلة — «متابعة» تتبّعها فقط ولا تنشر شيئًا</b>" if fwd
         else "🔎 <b>معاينة فقط — لن يُنشر شيء قبل اعتمادك</b>"),
        *([f"📣 القناة: <b>{_h(str((preview.get('channel_info') or {}).get('title') or 'غير معروفة'))}</b>"] if fwd else []),
        *(["🖼 مسودة من صورة شارت: يظهر فقط ما كان مكتوبًا عليها، والباقي فارغ لتكمله بأزرار التعديل."]
          if preview.get("source") == "image" else []),
        "",
        f"💎 الأصل: <b>{_fmt(preview.get('asset'))}</b>",
        f"الاتجاه: {icon} <b>{_fmt(preview.get('side'))}</b>",
        f"السوق: <b>{_fmt(preview.get('market'))}</b>",
        *([] if fwd else [f"نوع الطلب: <b>{_fmt(preview.get('order_type'))}</b>"]),
        f"الدخول: <code>{entry}</code>",
    ]
    if preview.get("entry_resolved_from_market"):
        lines.append("ℹ️ الدخول مأخوذ من سعر السوق وقت الرسالة (شمعة)، وليس رقمًا قرأته من النص. عدّله بزر «الدخول» إن أردت رقمًا آخر.")
    if preview.get("entry_note"):
        lines.append(f"ℹ️ {_h(str(preview['entry_note']))}")
    lines += [
        f"الوقف: <code>{_fmt(preview.get('stop_loss'))}</code>",
        f"الأهداف: {_fmt_targets(preview.get('targets') or [])}",
        f"الرافعة: <b>{(_fmt(str(preview['leverage']) + 'x') if _has_leverage(preview) else '—')}</b>",
        f"الملاحظات: {_fmt(preview.get('notes'))}",
    ]
    blockers = preview_blockers(preview)
    if blockers:
        lines.append("")
        lines.extend("⚠️ " + b for b in blockers)
    else:
        lines.append("")
        lines.append("اضغط «متابعة» لتتبّع هذه التوصية من وقت نشرها الأصلي (لا تُنشر)." if fwd
                     else "اضغط «إنشاء التوصية» للانتقال إلى بطاقة المراجعة النهائية (اختيار القنوات ثم النشر).")
    return "\n".join(lines)


def preview_keyboard(preview: Dict[str, Any]) -> InlineKeyboardMarkup:
    pid = preview["pid"]
    ot = str(preview.get("order_type") or "").upper()
    mk = str(preview.get("market") or "").strip().lower()
    ot_row = [InlineKeyboardButton(("✅ " if ot == v else "") + v, callback_data=f"txtrec:ot:{v}:{pid}") for v in _ORDER_TYPES]
    mk_row = [InlineKeyboardButton(("✅ " if mk == v.lower() else "") + v, callback_data=f"txtrec:mk:{v}:{pid}") for v in _MARKETS]
    edit_rows = [
        [InlineKeyboardButton(f"✏️ {_FIELD_LABELS[f]}", callback_data=f"txtrec:ed:{f}:{pid}") for f in chunk]
        for chunk in (_EDITABLE_FIELDS[:4], _EDITABLE_FIELDS[4:])
    ]
    cancel_btn = InlineKeyboardButton("❌ إلغاء", callback_data=f"txtrec:no:{pid}")
    if _is_forward(preview):
        return InlineKeyboardMarkup([mk_row] + edit_rows + [
            [InlineKeyboardButton("🔁 إعادة المحاكاة", callback_data=f"txtrec:rr:{pid}"),
             InlineKeyboardButton("👁️ متابعة", callback_data=f"txtrec:fw:{pid}")], [cancel_btn]])
    # The historical handoff replays the stored TEXT; an image draft has none, so it gets no such button.
    last_row = [cancel_btn] if preview.get("source") == "image" else [
        InlineKeyboardButton("🕓 تدقيق تاريخي", callback_data=f"txtrec:hist:{pid}"), cancel_btn]
    actions = [
        [InlineKeyboardButton("✅ إنشاء التوصية", callback_data=f"txtrec:ok:{pid}")],
        last_row,
    ]
    return InlineKeyboardMarkup([ot_row, mk_row] + edit_rows + actions)


# ---------- the one verified read ----------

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
        decision, _live_rec = await route_text_single_truth(raw_text, call, user_id)
        return decision
    if not ai_url:
        return None
    from capitalguard.application.services.historical_ai_routing import (
        NO_LOCAL, make_http_ai_call, route_text_ai_first_verified)
    from capitalguard.application.services.historical_ai_shadow import make_ai_first_call
    _call, _model_info = make_ai_first_call(make_http_ai_call(ai_url, user_id, ai_only=True))
    decision, _unread = await route_text_ai_first_verified(NO_LOCAL, raw_text, _call)
    return decision


def _readable(decision) -> bool:
    if decision is None or not getattr(decision, "stage", False):
        return False
    data = getattr(decision, "data", None) or {}
    return any(data.get(k) not in (None, "", []) for k in ("asset", "side", "entry", "stop_loss", "targets"))


async def _resolve_market_entry(raw_text: str, message_date, asset: Optional[str]) -> Optional[dict]:
    """MARKET/ZONE entry without a number: post-time candle price, borrowed from the historical
    path's reader (display only; creation re-fetches the live price for MARKET at publish)."""
    try:
        from capitalguard.interfaces.telegram.historical_forwarding_handler import market_entry_price_waiting
        found = await market_entry_price_waiting(raw_text, message_date, symbols=[asset] if asset else None)
        if found and asset and str(found.get("asset", "")).upper() != str(asset).upper():
            return None
        return found
    except Exception as exc:
        log.warning("text-signal market-entry resolution failed: error_type=%s", type(exc).__name__)
        return None


async def build_preview_from_text(raw_text: str, user_id: int, message_id: Optional[int], message_date) -> Optional[Dict[str, Any]]:
    """Read + build the preview state. None => not previewable (caller delegates to the
    historical path's honest states)."""
    decision = await read_signal_text(raw_text, user_id)
    if not _readable(decision):
        return None
    data = dict(decision.data or {})
    preview = new_preview_state(raw_text, data, message_id, message_date)
    if preview.get("entry") in (None, "") and str(preview.get("entry_kind") or "").upper() in {"MARKET", "ZONE"}:
        resolved = await _resolve_market_entry(raw_text, message_date, preview.get("asset"))
        if resolved and resolved.get("price"):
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
        return bool(db_user and db_user.user_type == UserType.ANALYST)
    except Exception as exc:
        log.warning("text-signal analyst check failed: error_type=%s", type(exc).__name__)
        return False


async def try_text_signal_preview_for_analyst(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """The Flow A fork, called from unrecognized_text.reply_if_unhandled. True = the update was
    consumed (preview shown or an honest reply sent); False = delegate to the historical path.
    Fails CLOSED: any error means False, so non-analysts and error paths keep today's behavior."""
    try:
        db_user = _resolve_db_user(update)
        if not _is_analyst_user(update, db_user):
            return False
        message = update.message
        raw_text = (message.text or "").strip()
        preview = await build_preview_from_text(raw_text, db_user.id, message.message_id, message.date)
        if preview is None:
            return False  # unreadable / reader not configured: historical honest states handle it
        clear_preview(context)
        context.user_data[PREVIEW_KEY] = preview
        sent = await message.reply_html(render_preview_card(preview), reply_markup=preview_keyboard(preview))
        preview["card_message_id"] = getattr(sent, "message_id", None)
        return True
    except Exception as exc:
        log.warning("text-signal preview failed: error_type=%s", type(exc).__name__)
        return False


# ---------- callback handlers (group 1; the approve entry point lives in conversation_handlers) ----------

def _parse_cb(data: str):
    parts = (data or "").split(":")
    if len(parts) < 3 or parts[0] != CALLBACK_PREFIX:
        return None
    return parts  # [prefix, action, *rest, pid]


async def _guard_preview(query, context, pid: str) -> Optional[Dict[str, Any]]:
    preview = get_preview(context)
    if not pid_matches(preview, pid):
        await query.answer("⚠️ هذه المعاينة لم تعد صالحة.", show_alert=True)
        return None
    if not preview_is_fresh(preview):
        clear_preview(context)
        _unregister_pid(pid)
        await query.answer("⌛ انتهت صلاحية المعاينة. أعد إرسال النص.", show_alert=True)
        return None
    return preview


async def text_signal_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session=None, db_user=None, **kwargs) -> None:
    """Edits / order-type / market / historical handoff / cancel. The approve action (txtrec:ok)
    is registered separately as a creation-conversation entry point."""
    query = update.callback_query
    parts = _parse_cb(query.data)
    if not parts:
        return
    action = parts[1]
    pid = parts[-1]
    if action == "no":
        if pid_matches(get_preview(context), pid):
            clear_preview(context)
        _unregister_pid(pid)
        await query.answer()
        await query.edit_message_text("❌ تم إلغاء المعاينة. لم يُنشأ شيء.")
        return
    preview = await _guard_preview(query, context, pid)
    if preview is None:
        return
    if action == "ot":
        value = parts[2].upper()
        if value in _ORDER_TYPES:
            preview["order_type"] = value
        await query.answer()
        await query.edit_message_text(render_preview_card(preview), parse_mode="HTML", reply_markup=preview_keyboard(preview))
        return
    if action == "mk":
        value = parts[2]
        if value in _MARKETS:
            preview["market"] = value
        await query.answer()
        await query.edit_message_text(render_preview_card(preview), parse_mode="HTML", reply_markup=preview_keyboard(preview))
        return
    if action == "ed":
        field = parts[2]
        if field not in _EDITABLE_FIELDS:
            await query.answer()
            return
        preview["awaiting_field"] = field
        await query.answer()
        extra = "\nأرسل «-» لمسح القيمة." if field in ("notes", "leverage") else ""
        prompt = await query.message.reply_html(
            f"✏️ <b>تعديل {_FIELD_LABELS[field]}</b>\n<b>ردّ على هذه الرسالة</b> بالقيمة الجديدة:{extra}",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("↩️ إلغاء التعديل", callback_data=f"txtrec:back:{pid}")]]),
        )
        _register_edit_prompt(query.message.chat_id, prompt.message_id, pid, field)
        return
    if action == "back":
        preview["awaiting_field"] = None
        _unregister_pid(pid)
        await query.answer()
        try:
            await query.message.delete()
        except Exception as exc:
            log.debug("text-signal edit-prompt delete failed: error_type=%s", type(exc).__name__)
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
        await _handoff_to_historical(update, context, db_session, db_user, preview)
        return
    if action == "hist":
        if _is_forward(preview):
            await query.answer("⚠️ الرسالة المحوّلة تُتابَع فقط.", show_alert=True)
            return
        if preview.get("source") == "image":
            await query.answer("⚠️ المسودة من صورة ولا نص لها للتدقيق التاريخي.", show_alert=True)
            return
        await _handoff_to_historical(update, context, db_session, db_user, preview)
        return
    await query.answer()


_FOLLOW_REFUSALS = {
    "PUBLISH_TIME_MISSING": "لا يوجد وقت نشر أصلي لهذه الرسالة.",
    "ENTRY_PENDING": "الدخول غير محدد. عدّله بزر «الدخول» ثم أعد المحاولة.",
    "MARKET_UNKNOWN": "السوق غير معروف. اختر السوق ثم أعد المحاولة.",
}


async def build_forward_preview(raw_text: str, user_id: int, message_id: Optional[int], published_at,
                                channel_info: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The forwarded-text draft: the SAME reader and builder as typed text, dated at the ORIGINAL publish time
    (a market entry is the candle price then, labelled). None => not readable; the caller keeps the legacy review card."""
    preview = await build_preview_from_text(raw_text, user_id, message_id, published_at)
    if preview is None:
        return None
    preview["source"] = "forward"
    preview["channel_info"] = dict(channel_info) if channel_info else None
    return preview


async def try_forward_draft_card(update: Update, context: ContextTypes.DEFAULT_TYPE, raw_text: str, details: Dict[str, Any], db_user) -> bool:
    """Called by the live forward handler (historical_forwarding_handler.direct_historical_forward_handler) for a forwarded TEXT with an
    original publish time. True = the draft card was shown and the update is handled; False (unreadable, no reader, any error) =
    the caller continues with its own historical path unchanged. Never raises."""
    try:
        published_at = details.get("source_timestamp")
        message = update.message
        if not (raw_text and published_at and message and db_user):
            return False
        channel_info = {"id": details.get("source_chat_id"), "title": details.get("source_title") or "Unknown Channel"} if details.get("source_chat_id") else None
        preview = await build_forward_preview(raw_text, db_user.id, message.message_id, published_at, channel_info)
        if preview is None:
            return False
        await show_forward_draft(message, context, preview)
        return True
    except Exception as exc:
        clear_preview(context)
        log.warning("forward draft card failed, historical path continues: error_type=%s", type(exc).__name__)
        return False


async def show_forward_draft(message, context: ContextTypes.DEFAULT_TYPE, preview: Dict[str, Any]) -> None:
    """The one place a forwarded draft card is shown (reader-built or built from a stored reading)."""
    clear_preview(context)
    context.user_data[PREVIEW_KEY] = preview
    sent = await message.reply_html(render_preview_card(preview), reply_markup=preview_keyboard(preview))
    preview["card_message_id"] = getattr(sent, "message_id", None)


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
    lines.append(f"Entry: {preview.get('entry')}")
    lines.append(f"SL: {preview.get('stop_loss')}")
    for i, t in enumerate(preview.get("targets") or [], start=1):
        price = t.get("price") if isinstance(t, dict) else t
        lines.append(f"TP{i}: {price}")
    return "\n".join(lines)


class _ChannelOrigin:
    """Carries the stored channel and ORIGINAL publish time into the historical handler (its origin reader needs these)."""
    def __init__(self, chat_id, title, published_at):
        self.chat = SimpleNamespace(id=chat_id, title=title, username=None)
        self.date = published_at
        self.message_id = None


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


async def _handoff_to_historical(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, preview: Dict[str, Any]) -> None:
    """Explicit analyst choice: replay the stored text through today's historical audit path.
    A minimal message/update proxy carries ONLY the stored fields; the historical handler is
    not modified and runs exactly as it does for typed text."""
    query = update.callback_query
    if db_session is None or db_user is None:
        await query.answer("⚠️ تعذّر التحويل الآن. أعد إرسال النص.", show_alert=True)
        return
    clear_preview(context)
    _unregister_pid(preview.get("pid"))
    await query.answer()
    try:
        await query.edit_message_text("🕓 يُعامل النص الآن كتدقيق تاريخي…")
    except Exception as exc:
        log.debug("text-signal hist handoff notice edit failed: error_type=%s", type(exc).__name__)
    try:
        msg_date = None
        if preview.get("message_date"):
            msg_date = datetime.fromisoformat(str(preview["message_date"]))
        bot = context.bot
        chat = update.effective_chat

        async def _reply_text(text, **kw):
            return await bot.send_message(chat_id=chat.id, text=text, **kw)

        origin = None
        text = preview.get("raw_text") or ""
        if _is_forward(preview):
            ci = preview.get("channel_info") or {}
            origin = _ChannelOrigin(ci.get("id"), ci.get("title"), msg_date) if ci.get("id") and msg_date else None
            if origin is None:
                raise ValueError("forward preview has no stored channel or publish time")
            text = render_forward_text(preview)
            from capitalguard.interfaces.telegram.historical_forwarding_handler import record_forward_edit
            record_forward_edit(db_session, db_user, preview)
        proxy_message = SimpleNamespace(
            text=text,
            caption=None,
            photo=[],
            forward_origin=origin,
            chat=chat,
            chat_id=chat.id,
            from_user=update.effective_user,
            message_id=preview.get("message_id") or query.message.message_id,
            date=msg_date,
            edit_date=None,
            reply_to_message=None,
            reply_text=_reply_text,
        )
        proxy_update = SimpleNamespace(message=proxy_message, effective_chat=chat, effective_user=update.effective_user)
        from capitalguard.interfaces.telegram.historical_forwarding_handler import direct_historical_forward_handler
        await direct_historical_forward_handler(proxy_update, context, db_session, db_user)
    except Exception as exc:
        log.warning("text-signal historical handoff failed: error_type=%s", type(exc).__name__)
        await context.bot.send_message(chat_id=update.effective_chat.id, text="⚠️ تعذّر التحويل للتدقيق التاريخي. أعد إرسال النص مباشرة.")


# ---------- field correction (preview-specific; shares only validation helpers) ----------

def validate_field_input(field: str, text: str):
    """(value, error). '-' clears notes/leverage. Shares validation helpers only — never the
    forward path's correction machinery."""
    from capitalguard.interfaces.telegram.parsers import parse_number, parse_targets_list
    from capitalguard.interfaces.telegram.leverage_text import strict_leverage
    raw = (text or "").strip()
    if field in ("notes", "leverage") and raw == "-":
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
    if field == "targets":
        value = parse_targets_list(raw.split())
        return (value, None) if value else (None, "أهداف غير صالحة. مثال: 61000 62000@50")
    if field == "leverage":
        value = strict_leverage(raw)
        return (value, None) if value is not None else (None, "رافعة غير صالحة (عدد صحيح 1..125).")
    if field == "notes":
        return (raw, None) if raw else (None, "ملاحظة فارغة.")
    return None, "حقل غير معروف."


async def text_signal_correction(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group-1 REPLY handler: the reply filter guarantees only replies to a registered edit prompt
    arrive here, so plain typed text stays unowned. Updates the preview field and re-renders ONLY the
    preview card. Distinct state keys from the forward path — an in-flight forward review in the same
    chat is untouched."""
    message = update.message
    reply_to = getattr(message, "reply_to_message", None)
    entry = _EDIT_REGISTRY.get((message.chat_id, getattr(reply_to, "message_id", None)))
    if not entry:
        return
    preview = get_preview(context)
    if not preview or not pid_matches(preview, entry["pid"]) or not preview_is_fresh(preview):
        _unregister_edit_prompt(message.chat_id, reply_to.message_id)
        await message.reply_text("⌛ هذه المعاينة لم تعد صالحة. أعد إرسال النص.")
        return
    field = entry["field"]
    value, error = validate_field_input(field, message.text or "")
    if error:
        await message.reply_text(f"❌ {error} ردّ مرة أخرى على رسالة التعديل.")
        return
    preview[field] = value
    preview["awaiting_field"] = None
    if field == "entry":
        preview.pop("entry_resolved_from_market", None)  # a number the analyst typed is not a candle price
    _unregister_edit_prompt(message.chat_id, reply_to.message_id)
    card_id = preview.get("card_message_id")
    if card_id:
        try:
            await context.bot.edit_message_text(
                chat_id=message.chat_id, message_id=card_id,
                text=render_preview_card(preview), parse_mode="HTML",
                reply_markup=preview_keyboard(preview))
            try:
                await context.bot.delete_message(chat_id=message.chat_id, message_id=reply_to.message_id)
            except Exception as exc:
                log.debug("text-signal prompt cleanup failed: error_type=%s", type(exc).__name__)
            return
        except Exception as exc:
            log.debug("text-signal card re-render failed: error_type=%s", type(exc).__name__)
    await message.reply_html(render_preview_card(preview), reply_markup=preview_keyboard(preview))


# ---------- registration ----------

def register_text_signal_handlers(app: Application) -> None:
    from capitalguard.infrastructure.db.uow import uow_transaction
    from capitalguard.interfaces.telegram.auth import require_active_user
    guarded = uow_transaction(require_active_user(text_signal_callback))
    app.add_handler(CallbackQueryHandler(guarded, pattern=r"^txtrec:(ed|ot|mk|back|hist|no|fw|rr):"), group=1)
    app.add_handler(
        MessageHandler(
            filters.REPLY & filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE & _PREVIEW_EDIT_REPLY,
            text_signal_correction),
        group=1,
    )
