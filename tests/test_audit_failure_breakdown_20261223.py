"""Failure-stage separation for channel audit (reviewer spec 2026-12-23).

Display-only: the classifier derives at GET from saved rows; denominator,
publication gate, audit_state and the retry list must not move.
"""
from capitalguard.application.services import channel_audit_service as audit
from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.infrastructure.db.models import ChannelAuditRetryJob, HistoricalForwardReceipt
from tests.test_channel_audit_engines import AT, SOURCE, isolated  # noqa: F401


def _item(state, reason, **extra):
    return {"message_id": extra.pop("message_id", "1"), "state": state,
            "reason": reason, **extra}


def test_public_audit_failure_breakdown_does_not_mix_replay_budget_reader_or_pending():
    items = [
        _item("NON_AUDITABLE", "EXTRACTION_RATE_LIMITED", message_id="1",
              audit_detail="READER_REQUEST_LIMIT"),
        _item("NON_AUDITABLE", "EXTRACTION_UNAVAILABLE", message_id="2",
              audit_detail="READER_TIMED_OUT"),
        _item("NON_AUDITABLE", "EDIT_MARKER_VISIBLE", message_id="3"),
        _item("NON_AUDITABLE", "STANDALONE_LEVELS_NOT_PROVEN", message_id="4",
              partial_reasons=["direction_missing"]),
        _item("NON_AUDITABLE", "CORE_REPLAY_UNAVAILABLE", message_id="5"),
        _item("NON_AUDITABLE", "REPLAY_NOT_FULLY_RESOLVED", message_id="6"),
        _item("NON_AUDITABLE", "AUDIT_TIME_BUDGET", message_id="7", ai_read_sends=0),
        _item("NON_AUDITABLE", "EXTRACTION_UNAVAILABLE", message_id="8"),  # no detail: unproven
        _item("NON_AUDITABLE", "AUDIT_INTERRUPTED", message_id="9"),
        _item("PENDING", "WAITING", message_id="10"),
        _item("EXCLUDED", "SUCCESS_CLAIM", message_id="11"),
        _item("FULL_REPLAY", "CLOSED_TARGETS", message_id="12"),
    ]
    report = audit._summarize(items, scope_complete=False, phase="FINISHED")
    breakdown = report["failure_breakdown"]
    stages = breakdown["stages"]
    assert breakdown["total"] == report["non_auditable"] == 9
    assert sum(s["count"] for s in stages.values()) == 9
    for stage in stages.values():
        assert sum(stage["reasons"].values()) == stage["count"]
    assert stages["READER"]["reasons"] == {
        "EXTRACTION_RATE_LIMITED": 1, "EXTRACTION_UNAVAILABLE": 1}
    assert stages["SOURCE_OR_TERMS"]["count"] == 2
    assert stages["REPLAY"]["reasons"] == {
        "CORE_REPLAY_UNAVAILABLE": 1, "REPLAY_NOT_FULLY_RESOLVED": 1}
    assert stages["BUDGET"]["count"] == 1
    assert stages["OTHER_OR_UNKNOWN"]["count"] == 2
    # Pending is not a failure and excluded stays outside both sides.
    assert report["observed"] == report["excluded"] + report["denominator"]
    assert report["denominator"] == (
        report["fully_replayed"] + report["pending"] + report["non_auditable"])
    # One stage tag per NON_AUDITABLE row, none for the other states.
    tagged = [audit._with_failure_stage(i) for i in items]
    assert all("failure_stage" in i for i in tagged if i["state"] == "NON_AUDITABLE")
    assert all("failure_stage" not in i for i in tagged if i["state"] != "NON_AUDITABLE")


def test_budget_display_distinguishes_zero_send_saved_response_sent_only_and_legacy_unknown():
    cases = [
        ({"ai_read_sends": 0}, "NO_SEND_PROVEN"),
        ({"ai_read_sends": 2, "reading": {"asset": "BTCUSDT"}}, "SAVED_RESPONSE"),
        ({"ai_read_sends": 1}, "SENT_NO_SAVED_RESPONSE"),
        ({}, "EVIDENCE_INSUFFICIENT"),                       # legacy: no stamp
        ({"ai_read_sends": 0, "reading": {"asset": "BTCUSDT"}},
         "EVIDENCE_INSUFFICIENT"),                           # contradictory stamp
        ({"ai_read_sends": True}, "EVIDENCE_INSUFFICIENT"),  # bool is not a count
    ]
    items = [_item("NON_AUDITABLE", "AUDIT_TIME_BUDGET", message_id=str(n), **extra)
             for n, (extra, _expected) in enumerate(cases, 1)]
    for item, (_extra, expected) in zip(items, cases):
        assert audit._failure_stage(item) == ("BUDGET", expected)
        assert audit._with_failure_stage(item)["budget_evidence"] == expected
    evidence = audit._failure_breakdown(items)["stages"]["BUDGET"]["budget_evidence"]
    assert evidence == {"NO_SEND_PROVEN": 1, "SAVED_RESPONSE": 1,
                        "SENT_NO_SAVED_RESPONSE": 1, "EVIDENCE_INSUFFICIENT": 3}
    # A generic extraction code with no saved detail invents no stage, and
    # display classification never changes who may spend a resume send.
    generic = _item("NON_AUDITABLE", "EXTRACTION_UNAVAILABLE")
    assert audit._failure_stage(generic) == ("OTHER_OR_UNKNOWN", None)
    retryable_before = [audit._retryable_unread(i) for i in items + [generic]]
    audit._failure_breakdown(items + [generic])
    assert [audit._retryable_unread(i) for i in items + [generic]] == retryable_before
    # Existing retry semantics, unchanged: a missing stamp already counted
    # as no-send there; the display layer now names it unproven instead.
    assert retryable_before == [True, False, False, True, True, False, True]


def _saved_batch(session, actor, rows):
    batch = HistoricalSignalService().create_import_batch(
        session, source_kind="PUBLIC_CHANNEL_PREVIEW", manifest=[],
        requested_by_user_id=actor,
        metadata={"channel_audit": {"link": SOURCE.canonical_url, "phase": "FINISHED",
                                    "observed_at": AT.isoformat(), "scope_complete": True}})
    for n, row in enumerate(rows, 1):
        session.add(HistoricalForwardReceipt(
            batch_id=batch.id, forwarding_user_id=actor, receiver_chat_id=111 * actor,
            receiver_message_id=n, source_origin_type="PUBLIC_PREVIEW",
            source_message_id=n, raw_text="private fixture text", content_hash="a" * 64,
            metadata_json={"channel_audit_item": row}))
    session.flush()
    return batch.id


def test_owned_audit_history_breakdown_matches_exact_saved_receipt_without_side_effects(isolated):  # noqa: F811
    rows = [
        _item("FULL_REPLAY", "CLOSED_TARGETS", message_id="1"),
        _item("NON_AUDITABLE", "CORE_REPLAY_UNAVAILABLE", message_id="2"),
        _item("NON_AUDITABLE", "AUDIT_TIME_BUDGET", message_id="3", ai_read_sends=1),
        _item("NON_AUDITABLE", "EXTRACTION_UNAVAILABLE", message_id="4",
              audit_detail="READER_NOT_AVAILABLE"),
    ]
    with isolated() as session:
        owned_id = _saved_batch(session, 1, rows)
        foreign_id = _saved_batch(session, 2, rows)
        before = [(r.id, dict(r.metadata_json)) for r in
                  session.query(HistoricalForwardReceipt).order_by(HistoricalForwardReceipt.id)]
        status = audit.public_audit_status(session, actor_id=1, audit_id=owned_id)
        history = audit.list_owned_public_audits(session, actor_id=1)
        foreign_history = audit.list_owned_public_audits(session, actor_id=2)
        after = [(r.id, dict(r.metadata_json)) for r in
                 session.query(HistoricalForwardReceipt).order_by(HistoricalForwardReceipt.id)]
        retry_jobs = session.query(ChannelAuditRetryJob).count()
    # Same receipt, same breakdown; the other account never sees this row.
    [row] = history["audits"]
    assert row["id"] == owned_id
    assert row["failure_breakdown"] == status["report"]["failure_breakdown"]
    assert [r["id"] for r in foreign_history["audits"]] == [foreign_id]
    # The history page carries the summary only: no item rows, no texts.
    assert "items" not in row and "private fixture text" not in str(row)
    # Reading saved evidence writes nothing and schedules nothing.
    assert after == before and retry_jobs == 0
    stages = {i["message_id"]: i.get("failure_stage") for i in status["items"]}
    assert stages == {"1": None, "2": "REPLAY", "3": "BUDGET", "4": "READER"}


def test_failure_breakdown_never_changes_sample_publication_gate():
    def snapshot(full, non_auditable, pending=0):
        items = ([_item("FULL_REPLAY", "CLOSED_TARGETS", message_id=f"f{n}")
                  for n in range(full)]
                 + [_item("NON_AUDITABLE", "CORE_REPLAY_UNAVAILABLE", message_id=f"n{n}")
                    for n in range(non_auditable)]
                 + [_item("PENDING", "WAITING", message_id=f"p{n}")
                    for n in range(pending)])
        return audit._summarize(items, scope_complete=True, phase="FINISHED")

    # Denominator fixed at 196: count floor and 80% both bind (157/196).
    for full, allowed in ((30, False), (156, False), (157, True)):
        report = snapshot(full, 196 - full)
        assert report["denominator"] == 196
        assert report["channel_verdict_allowed"] is allowed
        assert (report["sample_outcomes"] is not None) is allowed
        assert report["failure_breakdown"]["total"] == 196 - full
    # Above 80% but under the 30 floor: still no verdict.
    small = snapshot(29, 1)
    assert small["denominator"] == 30 and small["channel_verdict_allowed"] is False
    assert small["sample_outcomes"] is None
    # Pending blocks even a numerically sufficient sample.
    pending = snapshot(157, 38, pending=1)
    assert pending["denominator"] == 196
    assert pending["channel_verdict_allowed"] is False
    assert pending["sample_outcomes"] is None
    # The breakdown is the only new key; every gate input is byte-identical
    # to a recomputation without it. No rate on successes alone.
    report = snapshot(157, 39)
    without = {k: v for k, v in report.items() if k != "failure_breakdown"}
    assert without["coverage"] == {"numerator": 157, "denominator": 196}
    assert without["sample_outcomes"] == {"CLOSED_TARGETS": 157}


def test_conflicting_reason_detail_pairs_are_unproven_and_keep_both_codes():
    # Reviewer item (4) on the duplicate branch, proven on main too: the
    # classifier ignored audit_detail outside EXTRACTION_UNAVAILABLE, so
    # these pairs claimed a stage their own codes contradict.
    conflicts = [
        _item("NON_AUDITABLE", "CORE_REPLAY_UNAVAILABLE", message_id="1",
              audit_detail="OWNER_PAUSED"),
        _item("NON_AUDITABLE", "EXTRACTION_RATE_LIMITED", message_id="2",
              audit_detail="READER_TIMED_OUT"),
        # The rule is general, not the two named pairs: budget, source and
        # partial-terms reasons likewise earn no stage beside a foreign or
        # unknown detail, and no budget evidence is claimed either.
        _item("NON_AUDITABLE", "AUDIT_TIME_BUDGET", message_id="3",
              audit_detail="READER_TIMED_OUT", ai_read_sends=0),
        _item("NON_AUDITABLE", "TEXT_OR_TIMESTAMP_UNAVAILABLE", message_id="4",
              audit_detail="READER_NOT_AVAILABLE"),
        _item("NON_AUDITABLE", "DIRECTION_MISSING", message_id="5",
              audit_detail="OWNER_PAUSED", partial_reasons=["direction_missing"]),
        _item("NON_AUDITABLE", "REPLAY_NOT_FULLY_RESOLVED", message_id="6",
              audit_detail="NOT_A_KNOWN_DETAIL"),
    ]
    for item in conflicts:
        assert audit._failure_stage(item) == ("OTHER_OR_UNKNOWN", None), item
        tagged = audit._with_failure_stage(item)
        # Both original codes survive untouched on the row.
        assert tagged["reason"] == item["reason"]
        assert tagged["audit_detail"] == item["audit_detail"]
        assert tagged["failure_stage"] == "OTHER_OR_UNKNOWN"
        assert "budget_evidence" not in tagged
    breakdown = audit._failure_breakdown(conflicts)
    assert breakdown["total"] == len(conflicts)
    assert breakdown["stages"]["OTHER_OR_UNKNOWN"]["count"] == len(conflicts)
    # The histogram keeps each original reason code under the unproven stage.
    assert breakdown["stages"]["OTHER_OR_UNKNOWN"]["reasons"] == {
        item["reason"]: 1 for item in conflicts}
    for stage in ("READER", "SOURCE_OR_TERMS", "REPLAY", "BUDGET"):
        assert breakdown["stages"][stage]["count"] == 0
    # Compatible pairs keep exactly their accepted main stages, including
    # OWNER_PAUSED beside its own reason staying unproven (not a provider
    # failure and not a replay claim).
    compatible = [
        (_item("NON_AUDITABLE", "EXTRACTION_RATE_LIMITED",
               audit_detail="READER_REQUEST_LIMIT"), ("READER", None)),
        (_item("NON_AUDITABLE", "EXTRACTION_RATE_LIMITED",
               audit_detail="READ_SKIPPED_REQUEST_LIMIT"), ("READER", None)),
        (_item("NON_AUDITABLE", "EXTRACTION_UNAVAILABLE",
               audit_detail="READER_TIMED_OUT"), ("READER", None)),
        (_item("NON_AUDITABLE", "EXTRACTION_UNAVAILABLE",
               audit_detail="OWNER_PAUSED"), ("OTHER_OR_UNKNOWN", None)),
        (_item("NON_AUDITABLE", "TEXT_OR_TIMESTAMP_UNAVAILABLE",
               audit_detail="PUBLIC_TEXT_MISSING"), ("SOURCE_OR_TERMS", None)),
        (_item("NON_AUDITABLE", "STANDALONE_LEVELS_NOT_PROVEN",
               audit_detail="READER_NO_STANDALONE_PLAN"), ("SOURCE_OR_TERMS", None)),
        (_item("NON_AUDITABLE", "AUDIT_TIME_BUDGET", ai_read_sends=0),
         ("BUDGET", "NO_SEND_PROVEN")),
        (_item("NON_AUDITABLE", "CORE_REPLAY_UNAVAILABLE"), ("REPLAY", None)),
    ]
    for item, expected in compatible:
        assert audit._failure_stage(item) == expected, item
