"""B4a: Telegram WebApp initData hash must be checked with hmac.compare_digest.

Behavioral: valid initData accepted, tampered rejected, and the comparison
provably goes through hmac.compare_digest (spy), not '=='. The auth_date
freshness window is B4b and stays owner-gated (A1) - not covered here.
"""
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException

from capitalguard.interfaces.api.routers.webapp import validate_telegram_data

TOK = "123:fake_test_token"


def _fields():
    return {
        "auth_date": str(int(time.time())),
        "query_id": "AAtest",
        "user": json.dumps({"id": 111, "first_name": "Test"}),
    }


def _sign(fields, token=TOK):
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    sk = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    f = dict(fields)
    f["hash"] = hmac.new(sk, dcs.encode(), hashlib.sha256).hexdigest()
    return urlencode(f)


def test_valid_init_data_accepted():
    assert validate_telegram_data(_sign(_fields()), TOK)["id"] == 111


def test_tampered_hash_rejected_403():
    bad = _sign(_fields()).replace("hash=", "hash=0", 1)
    with pytest.raises(HTTPException) as exc_info:
        validate_telegram_data(bad, TOK)
    assert exc_info.value.status_code == 403


def test_missing_hash_rejected_403():
    no_hash = urlencode(_fields())
    with pytest.raises(HTTPException) as exc_info:
        validate_telegram_data(no_hash, TOK)
    assert exc_info.value.status_code == 403


def test_hash_comparison_uses_compare_digest(monkeypatch):
    calls = []
    real = hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy)
    assert validate_telegram_data(_sign(_fields()), TOK)["id"] == 111
    assert calls, "validate_telegram_data did not use hmac.compare_digest"


def test_stale_or_missing_auth_date_rejected_fresh_accepted():
    old = _fields(); old["auth_date"] = str(int(time.time()) - 90000)
    with pytest.raises(HTTPException):
        validate_telegram_data(_sign(old), TOK)
    none = _fields(); none.pop("auth_date")
    with pytest.raises(HTTPException):
        validate_telegram_data(_sign(none), TOK)
    ok = _fields(); ok["auth_date"] = str(int(time.time()) - 3600)
    assert validate_telegram_data(_sign(ok), TOK)["id"] == 111
