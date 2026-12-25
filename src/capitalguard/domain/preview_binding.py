"""W4: preview-to-confirm binding.

A confirmation is accepted only for the exact content the actor previewed. Core issues a
stateless HMAC token at preview and verifies it at confirm, so a confirmation can never be
bound to content the actor did not see, never replayed into different content, and expires
quickly. The token carries no state and writes nothing: preview stays read-only.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext

from capitalguard.domain.financial_metrics import planned_reward_risk

PREVIEW_TOKEN_TTL_SECONDS = 600  # 10 minutes: re-preview after that
_PURPOSE = "cg-preview-binding-v1"


class PreviewBindingError(ValueError):
    """The confirmation did not match a fresh preview of the same content."""


_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def _decimal_identity(value) -> str:
    # A share the author never stated stays explicitly unstated in the signed
    # content (distinct from a written 0); it must not make signing fail.
    if value is None:
        return "unstated"
    try:
        from capitalguard.domain.value_objects import parse_grouped_decimal
        number = parse_grouped_decimal(value)
    except InvalidOperation as exc:
        raise PreviewBindingError("invalid numeric content") from exc
    if not number.is_finite():
        raise PreviewBindingError("nonfinite content")
    if not number:
        return "0"
    sign, digits, exponent = number.as_tuple()
    coefficient = "".join(map(str, digits))
    compact = coefficient.rstrip("0")
    return f"{sign}:{compact}:{exponent + len(coefficient) - len(compact)}"



_PRICE = re.compile(r"[0-9]{1,24}(?:\.[0-9]{1,24})?")


DEFAULT_MARKET_SLIPPAGE_PCT = '0.10'
MIN_MARKET_SLIPPAGE_PCT = Decimal('0.01')
MAX_MARKET_SLIPPAGE_PCT = Decimal('1.00')
MARKET_SLIPPAGE_INPUT_ERROR = 'الانزلاق المسموح: أدخل نسبة بين 0.01% و1.00%، شاملة الطرفين، حتى ست منازل عشرية.'
_SLIPPAGE = re.compile(r'[0-9]{1,2}(?:\.[0-9]{1,6})?', re.ASCII)


def market_slippage_pct(raw=None) -> str:
    if raw is None:
        return DEFAULT_MARKET_SLIPPAGE_PCT
    if not isinstance(raw, str) or not _SLIPPAGE.fullmatch(raw) or not MIN_MARKET_SLIPPAGE_PCT <= Decimal(raw) <= MAX_MARKET_SLIPPAGE_PCT:
        raise PreviewBindingError(MARKET_SLIPPAGE_INPUT_ERROR)
    value = format(Decimal(raw), 'f')
    if '.' in value:
        value = value.rstrip('0').rstrip('.')
    return DEFAULT_MARKET_SLIPPAGE_PCT if Decimal(value) == Decimal(DEFAULT_MARKET_SLIPPAGE_PCT) else value


def market_review_terms(raw, entry: Decimal, side: str, stop: Decimal, targets: list[Decimal]):
    """One authoritative Core calculation for preview and both confirmation boundaries."""
    pct = market_slippage_pct(raw)
    if not targets or not entry.is_finite() or entry <= 0 or not stop.is_finite() or stop <= 0 or any(
            not target.is_finite() or target <= 0 for target in targets):
        raise PreviewBindingError('أدخل وقفاً وأهدافاً رقمية أكبر من صفر.')
    side = side.strip().upper()
    with localcontext() as ctx:
        ctx.prec = 80
        span = entry * Decimal(pct) / 100
        lower, upper = entry - span, entry + span
        if side == 'LONG' and stop < lower and upper < min(targets):
            ratio = planned_reward_risk(upper, stop, min(targets), side)
        elif side == 'SHORT' and max(targets) < lower and upper < stop:
            ratio = planned_reward_risk(lower, stop, max(targets), side)
        else:
            raise PreviewBindingError('نطاق الانزلاق يتجاوز الوقف أو أقرب هدف. عدّل الانزلاق أو مستويات الأسعار.')
        return pct, lower, upper, format(ratio.quantize(Decimal('.0001')), 'f')


def price_in_market_review_band(price: Decimal, lower: Decimal, upper: Decimal) -> bool:
    """Both quoted slippage boundaries are accepted; stops and targets never are."""
    return lower <= price <= upper


def market_outside_review_message(reviewed, current, pct):
    return (f'لم تُنشأ توصية: سعر المعاينة {format(reviewed, "f")}، السعر الحالي {format(current, "f")}، '
            f'الانزلاق المسموح {pct}%. السعر خارج النطاق. اطلب معاينة جديدة.')


def exact_price_delta(observed: Decimal, reviewed: Decimal) -> str:
    with localcontext() as ctx:
        ctx.prec = 80
        return format(observed - reviewed, "f")


def market_band_width_pct(lower: Decimal, upper: Decimal, entry: Decimal) -> str:
    with localcontext() as ctx:
        ctx.prec = 80
        return format(((upper - lower) * 100 / entry).quantize(Decimal(".0001")), "f")


def recommendation_content_hash(recommendation: dict, reviewed_market_entry: str | None = None) -> str:
    """One canonical content identity for a recommendation payload, shared by preview and
    confirm. Covers every financial field, including leverage and channel selection."""
    # Stored share precision is enforced before signing, on every surface
    # that binds a preview: a finer share is refused here, never signed and
    # then rounded by the NUMERIC(5,2) open-size column after publication.
    from capitalguard.domain.value_objects import targets_share_precision_error
    precision_error = targets_share_precision_error(recommendation.get("targets"))
    if precision_error:
        raise PreviewBindingError(precision_error)
    canonical = {
        "asset": str(recommendation["asset"]).strip().upper(),
        "side": str(recommendation["side"]).strip().upper(),
        "market": str(recommendation.get("market") or "Futures").strip().upper(),
        "order_type": str(recommendation["order_type"]).strip().upper(),
        "entry": "0" if str(recommendation["order_type"]).strip().upper() == "MARKET" else _decimal_identity(recommendation["entry"]),
        "reviewed_market_entry": _decimal_identity(reviewed_market_entry) if reviewed_market_entry is not None else None,
        "stop_loss": _decimal_identity(recommendation["stop_loss"]),
        "targets": [
            {"price": _decimal_identity(target["price"]), "close_percent": _decimal_identity(target.get("close_percent", 0.0))}
            for target in recommendation["targets"]
        ],
        "notes": recommendation.get("notes") or "",
        "leverage_x": str(recommendation["leverage_x"]) if recommendation.get("leverage_x") is not None else None,
        "target_channel_ids": sorted({int(c) for c in recommendation.get("target_channel_ids", set())}),
    }
    if canonical['order_type'] == 'MARKET':
        canonical['market_slippage_pct'] = _decimal_identity(market_slippage_pct(recommendation.get('market_slippage_pct')))
    if recommendation.get('valid_until') is not None:
        raw = recommendation['valid_until']
        canonical['valid_until'] = raw.isoformat() if hasattr(raw, 'isoformat') else str(raw)
    if recommendation.get('source_draft_ref') is not None:
        canonical['source_draft_ref'] = recommendation['source_draft_ref']
    if recommendation.get('entry_plan_terms') is not None:
        # Structured Telegram plans already use normalized JSON terms. Bind them within
        # the same signed content identity; scalar identities stay byte-for-byte stable.
        canonical['entry_plan_terms'] = recommendation['entry_plan_terms']
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def issue_preview_token(secret: str | None, actor_telegram_id: int, content_hash: str, *, now: float | None = None,
                        market_observation: dict | None = None) -> str:
    if not secret:
        raise PreviewBindingError("unavailable")
    issued = int(now if now is not None else time.time())
    nonce = secrets.token_hex(16)
    body = _b64(json.dumps({
        "p": _PURPOSE,
        "a": int(actor_telegram_id),
        "h": content_hash,
        "exp": issued + PREVIEW_TOKEN_TTL_SECONDS,
        "nonce": nonce,
        "r": preview_attempt_ref(actor_telegram_id, content_hash, nonce),
        **({"market_observation": market_observation} if market_observation is not None else {}),
    }, sort_keys=True, separators=(",", ":")).encode())
    signature = hmac.new(secret.encode(), f"{_PURPOSE}:{body}".encode(), hashlib.sha256).hexdigest()
    return f"{body}.{signature}"


def verify_preview_token(secret: str | None, token: str, actor_telegram_id: int, content_hash: str, *, now: float | None = None, allow_expired: bool = False) -> dict:
    """Raise PreviewBindingError unless the token is a fresh preview proof for exactly this
    actor and exactly this content."""
    if not secret or not isinstance(token, str) or len(token) > 1024 or not token.isascii() or "." not in token:
        raise PreviewBindingError("malformed")
    body, signature = token.rsplit(".", 1)
    expected = hmac.new(secret.encode(), f"{_PURPOSE}:{body}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise PreviewBindingError("signature")
    try:
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except Exception as exc:  # noqa: BLE001 - a malformed body is an invalid binding, never a crash
        raise PreviewBindingError("body") from exc
    if not isinstance(claims, dict) or claims.get("p") != _PURPOSE:
        raise PreviewBindingError("purpose")
    if claims.get("a") != int(actor_telegram_id):
        raise PreviewBindingError("actor")
    if claims.get("h") != content_hash:
        raise PreviewBindingError("content")
    current = int(now if now is not None else time.time())
    nonce = claims.get("nonce")
    if not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{32}", nonce) or (
            claims.get("r") != preview_attempt_ref(actor_telegram_id, content_hash, nonce)):
        raise PreviewBindingError("attempt reference")
    if not isinstance(claims.get("exp"), int) or (not allow_expired and claims["exp"] <= current):
        raise PreviewBindingError("expired")
    return claims


@dataclass(frozen=True, slots=True)
class VerifiedRecommendationPreview:
    """Internal admission issued by Core, never a wire or client-supplied value."""

    actor: int
    content_hash: str
    reviewed_market_entry: str | None
    attempt_ref: str
    expires_at: int
    market_observation: dict | None

    def require_current(self) -> None:
        if self.expires_at <= int(time.time()):
            raise PreviewBindingError('expired')

    def require_terms(self, actor: int, recommendation: dict) -> None:
        if self.actor != actor or self.content_hash != recommendation_content_hash(recommendation, self.reviewed_market_entry):
            raise PreviewBindingError('content')
        self.require_current()


def verify_recommendation_preview(secret, token, actor, recommendation, reviewed_market_entry=None):
    """Verify the signature once; expiry is enforced before any new admission/write."""
    content_hash = recommendation_content_hash(recommendation, reviewed_market_entry)
    claims = verify_preview_token(secret, token, actor, content_hash, allow_expired=True)
    return VerifiedRecommendationPreview(actor, content_hash, reviewed_market_entry, claims['r'],
                                         claims['exp'], claims.get('market_observation'))


def bind_analyst_preview(secret: str | None, actor: int, recommendation: dict, preview: dict) -> dict:
    """Return the same signed preview envelope to both HTTP and Telegram chat."""
    visible = dict(preview)
    observation = visible.pop("_market_observation", None)
    issued = int(time.time())
    market_entry = visible["entry"] if visible["order_type"] == "MARKET" else None
    expiry = datetime.fromtimestamp(issued + PREVIEW_TOKEN_TTL_SECONDS, timezone.utc).isoformat()
    visible['preview_expires_at'] = expiry
    if market_entry is not None:
        if observation is None:
            raise PreviewBindingError("unavailable MARKET observation")
        visible['initial_lifecycle_status'] = 'ACTIVE'
        visible["market_review_expires_at"] = expiry
    if visible['order_type'] in ('LIMIT', 'STOP_MARKET'):
        # This is the prescribed starting state after a valid LIMIT confirmation, not a row read.
        visible['initial_lifecycle_status'] = 'PENDING'
    content_hash = recommendation_content_hash(recommendation, market_entry)
    token = issue_preview_token(secret, actor, content_hash, now=issued, market_observation=observation)
    return {"preview": visible, "preview_token": token, "attempt_ref": preview_command_key(token)}


def preview_attempt_ref(actor_telegram_id: int, content_hash: str, nonce: str) -> str:
    """One stable command identity per signed issuance (not per equivalent payload)."""
    # Keep the opaque reference's existing wire shape so prior receipts remain readable.
    return "preview-v1-" + hashlib.sha256(f"{_PURPOSE}:{actor_telegram_id}:{content_hash}:{nonce}".encode()).hexdigest()


def preview_command_key(token: str) -> str:
    """Read a token's reference for trusted callers; never a substitute for signature verification."""
    import re
    try:
        body = token.rsplit(".", 1)[0]
        ref = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["r"]
    except (ValueError, KeyError, TypeError) as exc:
        raise PreviewBindingError("attempt reference") from exc
    if not isinstance(ref, str) or not re.fullmatch(r"preview-v1-[0-9a-f]{64}", ref):
        raise PreviewBindingError("attempt reference")
    return ref
