"""Prospective diagnostic: /events basis-flags line ; owner-only, flags only, no amounts/identity.

Synthetic fakes only; no DB, no network, no production. Proves:
- exact authorization: the owning analyst gets flags; a non-owner gets the identical
  refusal the events list already uses, with no flag leakage;
- the line carries status flags only (no prices, revisions, or record identifiers);
- the flags distinguish an incomplete native basis and a zero/invalid stored activation
  from a plain legacy record."""
import types
from decimal import Decimal

import pytest

from capitalguard.application.services.audit_service import AuditService
from capitalguard.interfaces.telegram.commands import (
    _basis_flags_line, _safe_value_error_text, _EVENTS_ERROR_PATTERNS,
)


def _event(t, data, ts=None):
    return types.SimpleNamespace(event_type=t, event_data=data, event_timestamp=ts, id=1)


def _rec(**kw):
    base = dict(id=25, analyst_id=1, entry=Decimal("47000"), exit_price=Decimal("46000"),
                native_order_kind=None, native_acceptance_revision=None, entry_activation_price=None)
    base.update(kw)
    return types.SimpleNamespace(**base)


class _UserRepo:
    def __init__(self, session):
        self.session = session

    def find_by_telegram_id(self, tid):
        return self.session.user if tid == 555 else None


class _RecRepo:
    def __init__(self, rec, events):
        self._rec, self._events = rec, events

    def get(self, session, rec_id):
        return self._rec if rec_id == self._rec.id else None

    def get_events_for_recommendation(self, session, rec_id):
        return list(self._events)


def _service(rec, events=()):
    session = types.SimpleNamespace(user=types.SimpleNamespace(id=1, telegram_user_id=555))
    return AuditService(rec_repo=_RecRepo(rec, events), user_repo_class=_UserRepo), session


def test_plain_legacy_record_reports_legacy_basis():
    svc, session = _service(_rec(), [_event("CREATED_ACTIVE", {"entry": "47000"}),
                                    _event("FINAL_CLOSE", {"price": 46000.0, "mode": "AUTO"})])
    _, flags = svc.get_recommendation_events_with_basis_for_user(25, "555", session=session)
    assert flags == {"activation_price_flag": "WRITTEN_ENTRY", "result_path": "LEGACY"}  # item 16: written entry is the basis
    line = _basis_flags_line(flags)
    assert "قياسي" in line and "أصيل" not in line


def test_native_record_closed_by_generic_auto_path_is_flagged_incomplete():
    svc, session = _service(
        _rec(native_order_kind="LIMIT", native_acceptance_revision="rev-secret-1"),
        [_event("CREATED_ACTIVE", {"entry": "47000"}),
         _event("FINAL_CLOSE", {"price": 46000.0, "reason": "SL_HIT", "mode": "AUTO"})])
    _, flags = svc.get_recommendation_events_with_basis_for_user(25, "555", session=session)
    assert flags["result_path"] == "NATIVE_INCOMPLETE_ACCOUNTING"
    line = _basis_flags_line(flags)
    assert "دليل العائد الأصيل غير كافٍ" in line


def test_zero_or_invalid_stored_activation_is_flagged_without_the_price():
    for bad in (Decimal("0"), Decimal("-3"), "not-a-number"):
        svc, session = _service(_rec(entry_activation_price=bad))
        _, flags = svc.get_recommendation_events_with_basis_for_user(25, "555", session=session)
        assert flags["activation_price_flag"] == "ZERO_OR_INVALID"
    line = _basis_flags_line({"native_kind": None, "native_revision_present": False,
                              "activation_price_flag": "ZERO_OR_INVALID", "result_path": "LEGACY"})
    assert "صفر أو غير صالح" in line


def test_stored_valid_activation_flags_present_only():
    svc, session = _service(_rec(entry_activation_price=Decimal("46900.5")))
    _, flags = svc.get_recommendation_events_with_basis_for_user(25, "555", session=session)
    assert flags["activation_price_flag"] == "STORED"
    assert "46900" not in _basis_flags_line(flags)


def test_non_owner_gets_the_identical_refusal_and_no_flags():
    svc, session = _service(_rec(analyst_id=99))
    with pytest.raises(ValueError) as exc:
        svc.get_recommendation_events_with_basis_for_user(25, "555", session=session)
    assert exc.value.args == ("Access denied. You do not own this recommendation.",)
    # The refusal renders through the existing exact-message allowlist, not a generic error.
    assert _safe_value_error_text(exc.value, _EVENTS_ERROR_PATTERNS) == exc.value.args[0]


def test_unknown_user_refused_before_any_record_read():
    svc, session = _service(_rec())
    with pytest.raises(ValueError) as exc:
        svc.get_recommendation_events_with_basis_for_user(25, "777", session=session)
    assert exc.value.args == ("User not found.",)


def test_flags_line_never_contains_amounts_identifiers_or_revisions():
    flags = {"native_kind": "BREAKOUT", "native_revision_present": True,
             "activation_price_flag": "STORED", "result_path": "NATIVE_WEIGHTED"}
    line = _basis_flags_line(flags)
    for forbidden in ("47000", "46000", "46900.5", "rev-secret-1", "25", "555"):
        assert forbidden not in line



def test_valid_native_evidence_reports_status_without_its_numeric_result():
    svc, session = _service(
        _rec(native_order_kind="LIMIT", native_acceptance_revision="synthetic-revision"),
        [_event("FINAL_CLOSE", {"mode": "NATIVE_LIMIT", "revision": "synthetic-revision",
                                "result_basis": "WEIGHTED_EXITS", "weighted_price_return_pct": "1.2345"})],
    )
    _, flags = svc.get_recommendation_events_with_basis_for_user(25, "555", session=session)
    assert flags == {"activation_price_flag": "NOT_ACTIVATED", "result_path": "NATIVE_WEIGHTED"}  # item 16: no activation event in this ledger
    assert "1.2345" not in _basis_flags_line(flags)
