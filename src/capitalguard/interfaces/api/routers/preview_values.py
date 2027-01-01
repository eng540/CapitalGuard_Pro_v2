"""Signed Telegram Mini App adapter for the current bot-owned draft; never a recommendation writer."""
import json
import logging
import re
from decimal import Decimal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from capitalguard.config import settings
from capitalguard.infrastructure.db.models import UserType
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.infrastructure.db.uow import session_scope
from capitalguard.interfaces.api.routers.webapp import validate_telegram_data
from capitalguard.interfaces.api.workspace_worker import run_workspace_db_read
from capitalguard.interfaces.telegram import text_signal_handler as editor

router = APIRouter(prefix="/api/webapp", tags=["WebApp"])
log = logging.getLogger(__name__)
_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_ERROR = "تعذّر فتح المعاينة الحالية. ارجع إلى البوت وافتح أحدث بطاقة."
_VALUE_ERROR = "راجع القيم المدخلة في النموذج."


def _deny(status, message):
    raise HTTPException(status_code=status, detail=message, headers=_NO_STORE)


async def _input(request):
    if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/json":
        _deny(415, _VALUE_ERROR)
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 16_384:
            _deny(413, _VALUE_ERROR)
        data.extend(chunk)
    try:
        parsed = json.loads(data)
    except (UnicodeDecodeError, ValueError, RecursionError):
        _deny(422, _VALUE_ERROR)
    if not isinstance(parsed, dict):
        _deny(422, _VALUE_ERROR)
    return parsed


async def _current_draft(request, body):
    init_data, pid = body.get("initData"), body.get("draft")
    if not isinstance(init_data, str) or not 0 < len(init_data) <= 10_000:
        _deny(403, "افتح المحرر من محادثة البوت في تيليجرام.")
    try:
        actor = validate_telegram_data(init_data, settings.TELEGRAM_BOT_TOKEN).get("id")
    except (HTTPException, AttributeError):
        _deny(403, "افتح المحرر من محادثة البوت في تيليجرام.")
    if type(actor) is not int or actor <= 0:
        _deny(403, _ERROR)
    if not isinstance(pid, str) or not re.fullmatch(r"[a-f0-9]{12}", pid):
        _deny(404, _ERROR)
    app = getattr(request.app.state, "ptb_app", None)
    if not app or not getattr(request.app.state, "ready", False):
        _deny(503, _ERROR)
    _, draft = _owned_draft(app, actor, pid)
    await run_workspace_db_read(request, _require_active_user if draft.get("review_only") is True
                                else _require_active_analyst, actor)
    # The database read yielded to the loop. Recheck draft identity, expiry and
    # edit state while still on the loop, never from a worker thread.
    user_data, preview = _owned_draft(app, actor, pid)
    return app, actor, user_data, preview


def _owned_draft(app, actor, pid):
    user_data = app.user_data.get(actor) or {}
    preview = user_data.get(editor.PREVIEW_KEY)
    if (not editor.pid_matches(preview, pid) or preview.get("form_actor") != actor
            or (editor._is_forward(preview) and preview.get("review_only") is not True)
            or (preview.get("review_only") is True and (preview.get("review_actor") != actor
                or preview.get("review_chat") != actor))
            or type(preview.get("card_message_id")) is not int or preview["card_message_id"] <= 0
            or not editor.preview_is_fresh(preview)):
        _deny(404, _ERROR)
    if editor.preview_edit_in_progress(pid):
        _deny(409, "انتظر حتى يكتمل حفظ المعاينة الحالية.")
    return user_data, preview


def _require_active_user(actor):
    with session_scope() as session:
        user = UserRepository(session).find_by_telegram_id(actor)
        if not user or not user.is_active:
            _deny(403, "التعديل للمستخدم النشط في محادثته الخاصة فقط.")


def _require_active_analyst(actor):
    with session_scope() as session:
        user = UserRepository(session).find_by_telegram_id(actor)
        if not user or not user.is_active or user.user_type != UserType.ANALYST:
            _deny(403, "التعديل للمحلّل النشط في محادثته الخاصة فقط.")


def _number(value):
    return format(value, "f") if isinstance(value, Decimal) else str(value) if value is not None else ""


def form_snapshot(preview):
    base = editor._value_terms(preview)
    levels = preview.get("entry_terms") or []
    if len(levels) > 1 and all(isinstance(x, dict) and not x.get("price_to") for x in levels):
        entry = {"mode": "weighted", "rows": [{"price": _number(x.get("price")), "share": _number(x.get("weight"))} for x in levels]}
    elif len(levels) == 1 and isinstance(levels[0], dict) and levels[0].get("price_to") is not None:
        entry = {"mode": "range", "price": _number(levels[0].get("price")), "other": _number(levels[0]["price_to"])}
    elif preview.get("entry_high") is not None:
        entry = {"mode": "range", "price": _number(preview.get("entry")), "other": _number(preview["entry_high"])}
    else:
        entry = {"mode": "single", "price": _number(preview.get("entry"))}
    return {**{key: _number(base[key]) for key in ("asset", "side", "market", "order_type", "stop", "stop_condition", "leverage", "notes", "market_slippage_pct")},
            "entry": entry,
            "targets": [{"price": _number(x.get("price")), "share": _number(x.get("close_percent"))}
                        for x in (preview.get("targets") or []) if isinstance(x, dict)],
            "mode": "correction" if preview.get("review_only") is True else "creation",
            "entry_unread": bool(preview.get("entry_unread")), "unread_numbers": list(preview.get("unread_numbers") or []),
            "stop_unread": bool(preview.get("stop_condition_unread")),
            "stop_direction": preview.get("stop_direction"), "market_derived_entry": bool(preview.get("entry_resolved_from_market"))}


def _scalar(value):
    if not isinstance(value, str) or len(value) > 48 or any(ch.isspace() for ch in value):
        raise ValueError(_VALUE_ERROR)
    return value


def _levels(value, limit):
    if not isinstance(value, list) or not 1 <= len(value) <= limit:
        raise ValueError(_VALUE_ERROR)
    out = []
    for row in value:
        if not isinstance(row, dict) or set(row) != {"price", "share"}:
            raise ValueError(_VALUE_ERROR)
        price, share = _scalar(row["price"]), _scalar(row["share"])
        if not price or "@" in price or "@" in share:
            raise ValueError(_VALUE_ERROR)
        # Empty share = bare target (unstated, D contract), never "@0".
        out.append(f"{price}@{share}" if share else price)
    return " ".join(out)


def _form_changes(fields):
    if not isinstance(fields, dict) or not fields or set(fields) - set(editor._VALUE_FIELDS):
        raise ValueError(_VALUE_ERROR)
    parts = {}
    for key, value in fields.items():
        if key == "entry":
            if not isinstance(value, dict):
                raise ValueError(_VALUE_ERROR)
            mode = value.get("mode")
            if mode == "single" and set(value) == {"mode", "price"}:
                price = _scalar(value["price"])
                if not price or any(symbol in price for symbol in ("@", "..")):
                    raise ValueError(_VALUE_ERROR)
                parts[key] = f"{price}@100"
            elif mode == "range" and set(value) == {"mode", "price", "other"}:
                values = [_scalar(value["price"]), _scalar(value["other"])]
                if any(not item or ".." in item or "@" in item for item in values):
                    raise ValueError(_VALUE_ERROR)
                parts[key] = "..".join(values)
            elif mode == "weighted" and set(value) == {"mode", "rows"} and isinstance(value["rows"], list) and 2 <= len(value["rows"]) <= 12:
                parts[key] = _levels(value["rows"], 12)
            else:
                raise ValueError(_VALUE_ERROR)
        elif key == "targets":
            parts[key] = _levels(value, 12)
        elif key == "notes":
            if not isinstance(value, str) or len(value) > 500:
                raise ValueError(_VALUE_ERROR)
            parts[key] = value.strip() or "-"
        else:
            scalar = _scalar(value)
            if not scalar and key != "leverage":
                raise ValueError(_VALUE_ERROR)
            parts[key] = scalar or "-"
    return parts


@router.post("/preview-values")
async def read_preview_values(request: Request):
    body = await _input(request)
    _, _, _, preview = await _current_draft(request, body)
    return JSONResponse(form_snapshot(preview), headers=_NO_STORE)


@router.put("/preview-values")
async def write_preview_values(request: Request):
    body = await _input(request)
    app, actor, user_data, preview = await _current_draft(request, body)
    if set(body) == {"initData", "draft", "fields", "confirm"} and body["confirm"] is True:
        return await _confirm_correction(app, actor, user_data, preview, body["fields"])
    try:
        if set(body) == {"initData", "draft", "fields"}:
            changes = editor.apply_preview_value_fields(preview, _form_changes(body["fields"]))
        elif set(body) == {"initData", "draft", "fallback"} and isinstance(body["fallback"], str):
            changes = editor._apply_values_text(preview, body["fallback"])
        else:
            raise ValueError(_VALUE_ERROR)
    except ValueError as exc:
        _deny(422, str(exc))
    except (TypeError, ArithmeticError):
        _deny(422, _VALUE_ERROR)
    try:
        saved = await editor.save_preview_values(user_data, app.bot, actor, preview, changes)
    except Exception as exc:
        log.warning("Preview card edit not confirmed (%s)", type(exc).__name__)
        _deny(502, "لم يؤكّد تيليجرام تحديث البطاقة. ارجع إلى المعاينة وتحقق منها قبل المحاولة.")
    if not saved:
        _deny(409, _ERROR)
    return JSONResponse({"ok": True}, headers=_NO_STORE)


async def _confirm_correction(app, actor, user_data, preview, fields):
    """Web correction confirm: semantic re-check, then the one historical-simulation handoff.

    The draft version is claimed once (shared with the bot), the latest corrected values are
    written back to the server-side draft on any blocker/failure so reopening returns them, and
    the draft is removed only after the simulation receipt is acknowledged."""
    if preview.get("review_only") is not True:
        _deny(404, _ERROR)
    if not editor.claim_preview_handoff(preview.get("pid")):
        _deny(409, "هذه المسودة قيد التسليم أو سُلّمت. انتظر نتيجتها.")
    try:
        try:
            candidate = dict(preview)
            if fields:
                candidate = editor.apply_preview_value_fields(preview, _form_changes(fields))
        except ValueError as exc:
            _deny(422, str(exc))
        except (TypeError, ArithmeticError):
            _deny(422, _VALUE_ERROR)
        if candidate.get("market"):
            candidate["review_missing"] = [f for f in candidate.get("review_missing") or [] if f != "market"]
            candidate["review_conflicts"] = [f for f in candidate.get("review_conflicts") or [] if f != "market"]
            structure = dict(candidate.get("review_structure") or {})
            structure["issues"] = [[c, f] for c, f in structure.get("issues") or []
                                   if not (f == "market" and c in {"MARKET_NOT_CARRIED", "MARKET_CONFLICT", "MISSING"})]
            candidate["review_structure"] = structure
        blockers = editor.correction_blockers(candidate)
        if blockers:
            await _keep_latest(app, actor, user_data, preview, candidate)
            _deny(422, blockers[0])
        from types import SimpleNamespace
        # The real direct-path context: bot + job_queue scheduler + the owner's user_data, so the
        # simulation result is scheduled exactly as on the bot path.
        context = SimpleNamespace(bot=app.bot, job_queue=getattr(app, "job_queue", None),
                                  user_data=user_data, application=app)
        try:
            with session_scope() as session:
                db_user = UserRepository(session).find_by_telegram_id(actor)
                if not db_user or not db_user.is_active:
                    _deny(403, "التعديل للمستخدم النشط في محادثته الخاصة فقط.")
                await editor.run_historical_handoff(app.bot, actor, SimpleNamespace(id=actor, first_name=None, username=None),
                                                    session, db_user, candidate,
                                                    context=context, claimed=True)
        except HTTPException:
            await _keep_latest(app, actor, user_data, preview, candidate)
            raise
        except Exception as exc:
            await _keep_latest(app, actor, user_data, preview, candidate)
            log.warning("Web correction handoff failed (%s)", type(exc).__name__)
            reason = str(exc) if isinstance(exc, editor.HandoffNotAcknowledged) else \
                "تعذّرت متابعة المحاكاة الآن. المسودة باقية بقيمها المصححة، أعد المحاولة."
            _deny(502, reason)
    except BaseException:
        editor.release_preview_handoff(preview.get("pid"))
        raise
    if user_data.get(editor.PREVIEW_KEY) is preview:
        user_data.pop(editor.PREVIEW_KEY, None)
    editor._unregister_pid(preview.get("pid"))
    return JSONResponse({"ok": True, "simulation": True}, headers=_NO_STORE)


async def _keep_latest(app, actor, user_data, preview, candidate):
    """Latest corrected values stay on the server-side draft after a failure,
    and the Telegram card is re-rendered to display exactly those values
    (recorded version). If the card cannot be re-rendered, the pid rotates
    so the stale card can never confirm values it does not display."""
    if user_data.get(editor.PREVIEW_KEY) is not preview:
        return
    preview.clear()
    preview.update(candidate)
    card_id = preview.get("card_message_id")
    try:
        await app.bot.edit_message_text(
            chat_id=actor, message_id=card_id,
            text=editor.render_preview_card(preview), parse_mode="HTML",
            reply_markup=editor.preview_keyboard(preview))
    except Exception as exc:
        log.debug("correction card re-render failed: error_type=%s", type(exc).__name__)
        import uuid
        preview["pid"] = uuid.uuid4().hex[:12]
    else:
        editor.record_displayed_version(preview, card_id)
