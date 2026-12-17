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
import secrets
import time

PREVIEW_TOKEN_TTL_SECONDS = 600  # 10 minutes: re-preview after that
_PURPOSE = "cg-preview-binding-v1"


class PreviewBindingError(ValueError):
    """The confirmation did not match a fresh preview of the same content."""


def recommendation_content_hash(recommendation: dict, reviewed_market_entry: str | None = None) -> str:
    """One canonical content identity for a recommendation payload, shared by preview and
    confirm. Covers every financial field, including leverage and channel selection."""
    canonical = {
        "asset": str(recommendation["asset"]).strip().upper(),
        "side": str(recommendation["side"]).strip().upper(),
        "market": str(recommendation.get("market") or "Futures").strip(),
        "order_type": str(recommendation["order_type"]).strip().upper(),
        "entry": str(recommendation["entry"]),
        "reviewed_market_entry": reviewed_market_entry,
        "stop_loss": str(recommendation["stop_loss"]),
        "targets": [
            {"price": str(target["price"]), "close_percent": str(target.get("close_percent", 0.0))}
            for target in recommendation["targets"]
        ],
        "notes": recommendation.get("notes") or "",
        "leverage_x": str(recommendation["leverage_x"]) if recommendation.get("leverage_x") is not None else None,
        "target_channel_ids": sorted({int(c) for c in recommendation.get("target_channel_ids", set())}),
    }
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def issue_preview_token(secret: str | None, actor_telegram_id: int, content_hash: str, *, now: float | None = None) -> str:
    if not secret:
        raise PreviewBindingError("unavailable")
    issued = int(now if now is not None else time.time())
    body = _b64(json.dumps({
        "p": _PURPOSE,
        "a": int(actor_telegram_id),
        "h": content_hash,
        "exp": issued + PREVIEW_TOKEN_TTL_SECONDS,
        "nonce": secrets.token_hex(16),
    }, sort_keys=True, separators=(",", ":")).encode())
    signature = hmac.new(secret.encode(), f"{_PURPOSE}:{body}".encode(), hashlib.sha256).hexdigest()
    return f"{body}.{signature}"


def verify_preview_token(secret: str | None, token: str, actor_telegram_id: int, content_hash: str, *, now: float | None = None) -> None:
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
    if not isinstance(claims.get("exp"), int) or claims["exp"] <= current:
        raise PreviewBindingError("expired")


def preview_command_key(token: str) -> str:
    """One transaction key per issued preview, independent of retrying clients."""
    return "preview-v1-" + hashlib.sha256(token.encode()).hexdigest()
