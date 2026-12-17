"""Telegram initData rejection logging: one bounded reason code per genuine branch.

Each rejection branch of validate_telegram_data must log exactly its fixed
allowlisted code (missing_hash / signature_mismatch / expired_init_data /
malformed_init_data) so operations can tell signature, format and freshness
failures apart, and must log nothing else: no raw exception text, no initData,
no bot token and no user payload. The client contract is unchanged: every
rejection stays HTTP 403 "Authentication Failed" and validation is not relaxed.
"""
import hashlib
import hmac
import json
import logging
import time
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from capitalguard.interfaces.api.main import app
from capitalguard.interfaces.api.routers.webapp import (
    TelegramAuthRejectReason,
    validate_telegram_data,
)


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)

TOK = "123:fake_test_token"
CANARY = "CANARYSECRET-initdata-fragment"


def _fields(**overrides):
    fields = {
        "auth_date": str(int(time.time())),
        "query_id": "AAtest",
        "user": json.dumps({"id": 111, "first_name": "Test"}),
    }
    fields.update(overrides)
    return fields


def _sign(fields, token=TOK):
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    sk = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    signed = dict(fields)
    signed["hash"] = hmac.new(sk, dcs.encode(), hashlib.sha256).hexdigest()
    return urlencode(signed)


def _service_records(caplog):
    return [r for r in caplog.records if r.name.startswith("capitalguard")]


def _auth_error_records(caplog):
    return [r for r in _service_records(caplog) if r.getMessage().startswith("Auth Error (")]


def _assert_single_reason(caplog, reason):
    records = _auth_error_records(caplog)
    assert len(records) == 1, f"expected one Auth Error record, got: {[r.getMessage() for r in records]}"
    assert records[0].getMessage() == f"Auth Error ({reason})"
    assert all(r.exc_info is None for r in _service_records(caplog))


def test_valid_init_data_still_accepted_without_rejection_log(caplog):
    with caplog.at_level(logging.DEBUG):
        assert validate_telegram_data(_sign(_fields()), TOK)["id"] == 111
    assert _auth_error_records(caplog) == []


def test_missing_hash_logs_missing_hash(caplog):
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HTTPException) as exc_info:
            validate_telegram_data(urlencode(_fields()), TOK)
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Authentication Failed"
    _assert_single_reason(caplog, TelegramAuthRejectReason.MISSING_HASH.value)


def test_tampered_hash_logs_signature_mismatch(caplog):
    tampered = _sign(_fields()).replace("hash=", "hash=0", 1)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HTTPException) as exc_info:
            validate_telegram_data(tampered, TOK)
    assert exc_info.value.status_code == 403
    _assert_single_reason(caplog, TelegramAuthRejectReason.SIGNATURE_MISMATCH.value)


def test_non_ascii_hash_logs_signature_mismatch_not_500(caplog):
    """A sender-controlled malformed hash (non-ASCII after percent-decoding)
    must stay on the bounded rejection path; compare_digest only accepts
    ASCII str and would otherwise raise TypeError (an unhandled 500)."""
    tampered = _sign(_fields())
    tampered = tampered[:tampered.index("hash=") + 5] + "%D8%AA" + tampered[tampered.index("hash=") + 5 + 64:]
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HTTPException) as exc_info:
            validate_telegram_data(tampered, TOK)
    assert exc_info.value.status_code == 403
    _assert_single_reason(caplog, TelegramAuthRejectReason.SIGNATURE_MISMATCH.value)


def test_wrong_bot_token_logs_signature_mismatch(caplog):
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HTTPException) as exc_info:
            validate_telegram_data(_sign(_fields()), "999:other_bot_token")
    assert exc_info.value.status_code == 403
    _assert_single_reason(caplog, TelegramAuthRejectReason.SIGNATURE_MISMATCH.value)


def test_stale_auth_date_logs_expired(caplog):
    stale = _fields(auth_date=str(int(time.time()) - 90000))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HTTPException) as exc_info:
            validate_telegram_data(_sign(stale), TOK)
    assert exc_info.value.status_code == 403
    _assert_single_reason(caplog, TelegramAuthRejectReason.EXPIRED_INIT_DATA.value)


def test_extreme_magnitude_auth_date_logs_expired_not_500(caplog):
    """A sender-controlled auth_date of extreme magnitude parses as an int
    but must be rejected by comparison alone; a float subtraction over it
    would raise OverflowError (an unhandled 500)."""
    extreme = _fields(auth_date="9" * 400)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HTTPException) as exc_info:
            validate_telegram_data(_sign(extreme), TOK)
    assert exc_info.value.status_code == 403
    _assert_single_reason(caplog, TelegramAuthRejectReason.EXPIRED_INIT_DATA.value)


def test_real_valued_freshness_threshold_unchanged(caplog):
    fresh = _fields(auth_date=str(int(time.time()) - 86390))
    assert validate_telegram_data(_sign(fresh), TOK)["id"] == 111
    just_stale = _fields(auth_date=str(int(time.time()) - 86410))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HTTPException) as exc_info:
            validate_telegram_data(_sign(just_stale), TOK)
    assert exc_info.value.status_code == 403
    _assert_single_reason(caplog, TelegramAuthRejectReason.EXPIRED_INIT_DATA.value)
    future = _fields(auth_date=str(int(time.time()) + 90000))
    with pytest.raises(HTTPException) as exc_info:
        validate_telegram_data(_sign(future), TOK)
    assert exc_info.value.status_code == 403


def test_non_numeric_auth_date_logs_malformed_not_expired(caplog):
    malformed = _fields(auth_date="not-a-timestamp")
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HTTPException) as exc_info:
            validate_telegram_data(_sign(malformed), TOK)
    assert exc_info.value.status_code == 403
    _assert_single_reason(caplog, TelegramAuthRejectReason.MALFORMED_INIT_DATA.value)


def test_missing_user_field_logs_malformed(caplog):
    fields = _fields()
    fields.pop("user")
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HTTPException) as exc_info:
            validate_telegram_data(_sign(fields), TOK)
    assert exc_info.value.status_code == 403
    _assert_single_reason(caplog, TelegramAuthRejectReason.MALFORMED_INIT_DATA.value)


def test_decoded_user_must_be_an_object(caplog):
    for bad_user in ("[111]", "111", "\"text\"", "null"):
        with caplog.at_level(logging.DEBUG):
            with pytest.raises(HTTPException) as exc_info:
                validate_telegram_data(_sign(_fields(user=bad_user)), TOK)
        assert exc_info.value.status_code == 403
        _assert_single_reason(caplog, TelegramAuthRejectReason.MALFORMED_INIT_DATA.value)
        caplog.clear()


def test_decoded_user_identity_must_be_a_strict_positive_int(caplog):
    bad_identities = (
        {},
        {"id": "111"},
        {"id": True},
        {"id": -5},
        {"id": 0},
        {"id": 1.5},
    )
    for bad_user in bad_identities:
        with caplog.at_level(logging.DEBUG):
            with pytest.raises(HTTPException) as exc_info:
                validate_telegram_data(_sign(_fields(user=json.dumps(bad_user))), TOK)
        assert exc_info.value.status_code == 403
        _assert_single_reason(caplog, TelegramAuthRejectReason.MALFORMED_INIT_DATA.value)
        caplog.clear()


def test_rejection_logs_never_carry_secrets_or_payload(capsys, caplog):
    """A signed payload whose user field is a non-JSON canary must reject as
    malformed without the canary, the token or any raw exception text reaching
    logs or captured output."""
    fields = _fields(user=CANARY)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HTTPException) as exc_info:
            validate_telegram_data(_sign(fields), TOK)
    assert exc_info.value.status_code == 403
    out, err = capsys.readouterr()
    records = _service_records(caplog)
    assert records, "no service log records captured"
    for blob in ("\n".join(r.getMessage() for r in records), out, err):
        assert CANARY not in blob
        assert TOK not in blob
        assert "fake_test_token" not in blob
        assert "JSONDecodeError" not in blob
        assert "ValueError" not in blob
    _assert_single_reason(caplog, TelegramAuthRejectReason.MALFORMED_INIT_DATA.value)


def _patched_verify_route(monkeypatch):
    from contextlib import nullcontext

    from capitalguard.config import settings
    from capitalguard.interfaces.api.routers import webapp

    monkeypatch.setattr(settings, "API_KEY", "core-service-test-key")
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", TOK)
    monkeypatch.setattr(webapp, "independent_read_session", nullcontext)
    monkeypatch.setattr(webapp.UserRepository, "find_by_telegram_id", lambda *_: None)
    return {"Authorization": "Bearer core-service-test-key"}


def test_route_rejects_malformed_decoded_user_with_generic_403(client, monkeypatch, caplog):
    headers = _patched_verify_route(monkeypatch)
    with caplog.at_level(logging.DEBUG):
        response = client.post(
            "/api/webapp/telegram/verify",
            headers=headers,
            json={"init_data": _sign(_fields(user="[111]"))},
        )
    assert response.status_code == 403
    assert response.json()["detail"] == "Authentication Failed"
    _assert_single_reason(caplog, TelegramAuthRejectReason.MALFORMED_INIT_DATA.value)


def test_route_accepts_legitimate_signed_payload(client, monkeypatch):
    """Producer control: a correctly signed, well-formed payload still verifies."""
    headers = _patched_verify_route(monkeypatch)
    response = client.post(
        "/api/webapp/telegram/verify",
        headers=headers,
        json={"init_data": _sign(_fields())},
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True, "telegram_id": 111, "role": "trader"}


def test_rejection_reasons_are_a_bounded_allowlist():
    assert {reason.value for reason in TelegramAuthRejectReason} == {
        "missing_hash",
        "signature_mismatch",
        "expired_init_data",
        "malformed_init_data",
    }
