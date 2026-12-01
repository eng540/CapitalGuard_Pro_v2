from capitalguard.application.services.historical_semantic_materialization_service import semantic_sanity_issues as f


def codes(c):
    return {i["code"] for i in f(c)}


def test_receipt_104_wrong_side_targets_flagged():
    assert "TARGET_WRONG_SIDE" in codes({"direction": "LONG", "entry": "92000.00", "stop_loss": "91000.00", "targets": ["91500.00", "91700.00"]})


def test_receipt_101_hour_value_flagged_as_implausible():
    assert "TARGET_IMPLAUSIBLE" in codes({"direction": "LONG", "entry": "88246.80", "stop_loss": "87000", "targets": ["11", "89000", "90000"]})


def test_clean_long_and_short_pass():
    assert codes({"direction": "LONG", "entry": "100", "stop_loss": "95", "targets": ["105", "110"]}) == set()
    assert codes({"direction": "SHORT", "entry": "100", "stop_loss": "105", "targets": ["95", "90"]}) == set()


def test_stop_wrong_side_and_unreadable_values_never_raise():
    assert "STOP_WRONG_SIDE" in codes({"direction": "SHORT", "entry": "100", "stop_loss": "95", "targets": ["90"]})
    assert f({"direction": "LONG", "entry": "abc", "targets": None}) == []
    assert f({}) == []


import itertools
import capitalguard.application.services.historical_semantic_materialization_service as mod
from tests.test_historical_semantic_materialization_service import _revision

_SALT = itertools.cycle("abcdef0123456789")
WRONG_SIDE = "#BTCUSDT LONG Entry 92000 Stop 91000 TP1: 91500 TP2: 91700"


_MSG = itertools.count(1000)


def _mat(db_session, text=WRONG_SIDE):
    from tests.test_historical_evidence_ingestion_service import make_reviewed_batch
    batch = getattr(db_session, "_sanity_batch", None)
    if batch is None:
        batch, _ = make_reviewed_batch(db_session)
        db_session._sanity_batch = batch
    rev = _revision(db_session, text, next(_SALT), batch=batch, receiver_message_id=next(_MSG))
    return mod.HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=rev.id, default_market="FUTURES")


def test_enforce_unset_result_identical_except_recorded_issues(db_session, monkeypatch):
    monkeypatch.delenv("HISTORICAL_SEMANTIC_SANITY_ENFORCE", raising=False)
    with_issues = _mat(db_session)
    monkeypatch.setattr(mod, "semantic_sanity_issues", lambda c: [])
    baseline = _mat(db_session, WRONG_SIDE + " ok")
    assert any(i["code"] == "TARGET_WRONG_SIDE" for i in with_issues["semantic_issues"])
    assert "semantic_issues" not in baseline
    stripped = {k: v for k, v in with_issues.items() if k != "semantic_issues"}
    assert stripped["status"] == baseline["status"] and stripped["conflicting_fields"] == baseline["conflicting_fields"]
    assert stripped["canonical"] == baseline["canonical"]
    assert "semantic_sanity" not in with_issues["conflicting_fields"]


def test_enforce_on_makes_conflict_with_named_field(db_session, monkeypatch):
    monkeypatch.setenv("HISTORICAL_SEMANTIC_SANITY_ENFORCE", "1")
    r = _mat(db_session)
    assert r["status"] == "CONFLICT" and "semantic_sanity" in r["conflicting_fields"]
    assert all(i["reason_ar"] for i in r["semantic_issues"])
