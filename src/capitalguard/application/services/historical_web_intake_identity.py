"""Exact request identity for future authenticated Web historical intake."""
from dataclasses import dataclass
import hashlib
import json
import re


_KEY = re.compile(r'[A-Za-z0-9._:-]{16,128}')
_VERSION = 'historical-web-intake-v1'


@dataclass(frozen=True)
class HistoricalWebIntakeIdentity:
    storage_key: str
    payload_fingerprint: str


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def is_historical_web_intake_key(value):
    return isinstance(value, str) and _KEY.fullmatch(value) is not None


def historical_web_intake_identity(*, authenticated_actor_id, idempotency_key, validated_payload):
    """Hash the exact validated JSON operation, not a subset or inferred retry.

    Use the already-authenticated internal actor ID, and exact API model dump
    excluding the actor and idempotency key. Do not accept raw actor claims here.
    Dict ordering is immaterial; item ordering and every admitted value matter.
    """
    if type(authenticated_actor_id) is not int or authenticated_actor_id <= 0:
        raise ValueError('Invalid authenticated intake actor')
    if not is_historical_web_intake_key(idempotency_key):
        raise ValueError('Invalid historical intake idempotency key')
    if not isinstance(validated_payload, dict) or {'actor_telegram_id', 'idempotency_key'} & validated_payload.keys():
        raise ValueError('Invalid historical intake request envelope')
    try:
        fingerprint = _digest([_VERSION, authenticated_actor_id, validated_payload])
    except (UnicodeError, ValueError, TypeError, OverflowError):
        raise ValueError('Invalid historical intake request envelope') from None
    return HistoricalWebIntakeIdentity(
        storage_key=_VERSION + ':' + _digest([_VERSION, authenticated_actor_id, idempotency_key]),
        payload_fingerprint=fingerprint,
    )
