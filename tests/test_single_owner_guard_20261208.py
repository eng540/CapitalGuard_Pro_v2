"""Single-owner guard (owner rule: no duplicate engines, functions, layers or parallel systems; reviewer request).
One owner per function. Extends the AST pattern of test_creation_hinge_callers_20261208.py: every definition and every caller of the
owners below is an exact, reviewed list, so a second path fails this test and has to be approved here, in the open.

Owners: reader (route_text_ai_first[_verified], historical_ai_routing), historical engine (HistoricalMarketReplayService.replay_candles),
creation hinge (test_creation_hinge_callers_20261208), single result card (presentation_adapter.build_single_result_card), state
transitions (lifecycle_service; status writes elsewhere are the declared baseline), forward draft card (text_signal_handler.show_forward_draft).
Entries marked DEBT are known second paths that exist today; they are pinned so they cannot grow, and removal is a tracked step."""
import ast
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
from test_creation_hinge_callers_20261208 import SRC, _scan  # noqa: E402  (the existing scanner, reused)


def _defs(root: Path, name: str) -> dict:
    found = {}
    for p in root.rglob("*.py"):
        n = sum(1 for x in ast.walk(ast.parse(p.read_text(encoding="utf-8")))
                if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef)) and x.name == name)
        if n:
            found[p.relative_to(root).as_posix()] = n
    return found


def _status_writes(root: Path) -> dict:
    found = {}
    for p in root.rglob("*.py"):
        n = 0
        for x in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(x, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                targets = x.targets if isinstance(x, ast.Assign) else [x.target]
                n += sum(1 for t in targets if isinstance(t, ast.Attribute) and t.attr == "status")
        if n:
            found[p.relative_to(root).as_posix()] = n
    return found


H = "interfaces/telegram/historical_forwarding_handler.py"
T = "interfaces/telegram/text_signal_handler.py"
ROUTING = "application/services/historical_ai_routing.py"
REPLAY = "application/services/historical_market_replay_service.py"
LIFE = "application/services/lifecycle_service.py"
SIM_COMPLETE = "application/services/simulation_completion_service.py"
ADAPTER = "interfaces/telegram/presentation_adapter.py"

# name -> (approved definitions, approved callers)
OWNERS = {
    # reader: one definition each; the verified router is called by the live forward path, the typed-text preview and the shadow audit
    "route_text_ai_first": ({ROUTING: 1}, {ROUTING: 1}),
    "route_text_ai_first_verified": ({ROUTING: 1}, {H: 1, T: 1, "application/services/historical_ai_shadow.py": 1}),
    # historical engine: one full evaluator
    "replay_candles": ({REPLAY: 1}, {REPLAY: 4, LIFE: 1, SIM_COMPLETE: 1}),   # LIFE: the Follow gap fill (evaluate_follow_gap), rolled back; SIM_COMPLETE: the ق-9 completion owner, the same evaluator, committing
    # PR3+M4: the second WATCH evaluator is deleted; a followed item adopts the historical run's boundary (no definition, no caller)
    "replay_watch_candles": ({}, {}),
    "replay_watch_item_async": ({}, {}),
    # presentation: one single-result card builder, called only by the historical handler
    # (4 call sites in that one file since stages 6-7/phase-10: single card,
    # batch item cards and the summary-linked card; still one owner, one caller file)
    "build_single_result_card": ({ADAPTER: 1}, {H: 4}),
    # PR3+M4: the WATCH replay notice card is deleted (the result card is shown once, by build_single_result_card)
    "render_watch_replay_card": ({}, {}),
    # forward draft card: ONE display; the reader-built entry points were dead since historical-first and are deleted (no definition, no caller)
    "show_forward_draft": ({T: 1}, {H: 1}),
    "try_forward_draft_card": ({}, {}),
    "build_forward_preview": ({}, {}),
}

# State transitions: LifecycleService is the owner. Every other `.status =` write below is a different state machine (historical
# import/replay/outbox batches, the entity) and is the baseline at this commit: a new file or a higher count fails.
STATUS_WRITES = {
    "domain/entities.py": 2,
    "application/services/historical_signal_service.py": 3,
    "application/services/historical_forwarding_service.py": 7,
    "application/services/historical_owner_review_service.py": 1,
    "application/services/frictionless_ingestion_service.py": 1,
    "application/services/historical_import_service.py": 1,
    "application/services/tradingview_intake.py": 1,  # Consumes one WebCommandAudit source draft, not a trade or recommendation.
    "application/services/web_command_service.py": 1,  # One WebCommandAudit terminal write; no trade or recommendation status write.
    "application/services/historical_web_intake_service.py": 4,  # +1: WebCommandAudit completion; no trade write
    "application/services/historical_evidence_ingestion_service.py": 1,
    # outbox_reconciliation.py is NOT in this file/count baseline: its
    # status writes are guarded by model below (PublicationDelivery
    # only, SENT/PENDING only), so a future write is judged by the
    # model it touches, never by a bumped count in this map.
    "application/services/publication_outbox_service.py": 13,  # outputs-C: delivery-row state machine only (supersede/recovery/alarm); all 13 write PublicationDelivery.status, no trade or recommendation status write. 13th (review11): a channel notice saved after a later event already stands yields as FAILED/SUPERSEDED on its own delivery row.
    "interfaces/telegram/commands.py": 2,  # outputs-D: analyst-upgrade request decision (approved/rejected) on its own row; no trade or recommendation status write.
    "application/services/channel_audit_service.py": 3,  # PARTIAL resume job state machine (SCHEDULED/DONE/EXHAUSTED); no trade or recommendation status write.
    "application/services/progress_checkpoints.py": 5,  # EvidenceManifest archive state machine only (QUARANTINED, COMMITTED x2, ORPHAN, MISSING_INCIDENT; receiver and values guarded by model below); no trade or recommendation status write.
    REPLAY: 12,   # 86489571: the ENTRY_EXPIRED termination branch (one COMPLETED write) removed with automatic expiry
    LIFE: 23,  # outputs-E: +2 stuck-settlement writes in the lifecycle owner; +2 analyst-validity expiry transitions in the lifecycle owner (locked sweep + activation guard)
    #           +2, settle_retro_user_trade (ruling 85437728: a rejected retry settles the row CLOSED at the end price with realized
    #           partials, or CANCELS it outright when nothing was written; both by the one writer under explicit keyed events)
}


def test_every_owner_has_exactly_the_approved_definitions():
    for name, (defs, _callers) in OWNERS.items():
        assert _defs(SRC, name) == defs, name


def test_every_owner_has_exactly_the_approved_callers():
    for name, (_defs_, callers) in OWNERS.items():
        assert _scan(SRC, name) == callers, name


MODEL_GUARDED_STATUS_WRITES = "application/services/outbox_reconciliation.py"


def test_status_writes_are_the_baseline_and_lifecycle_service_is_the_writer_for_recommendations_and_trades():
    found = _status_writes(SRC)
    # The model-guarded file is asserted by model below, not by count.
    assert found.pop(MODEL_GUARDED_STATUS_WRITES, 0) > 0
    assert found == STATUS_WRITES


def _status_write_models(path: Path) -> list:
    """(receiver model annotation, assigned status) per .status write.

    The model comes from the receiver parameter's annotation in the
    enclosing function and the status from the assigned enum member,
    so the guard names what a write touches -- a file/count baseline
    cannot tell a PublicationDelivery write from a UserTrade one.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    writes = []

    def visit(node, annotations):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            annotations = {
                arg.arg: ast.unparse(arg.annotation)
                for arg in (*node.args.posonlyargs, *node.args.args,
                            *node.args.kwonlyargs)
                if arg.annotation is not None}
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if (isinstance(target, ast.Attribute)
                        and target.attr == "status"
                        and isinstance(target.value, ast.Name)):
                    writes.append((
                        annotations.get(target.value.id),
                        ast.unparse(node.value) if node.value else None))
        for child in ast.iter_child_nodes(node):
            visit(child, annotations)

    visit(tree, {})
    return writes


def test_outbox_reconciliation_status_writes_are_publication_delivery_only():
    writes = _status_write_models(SRC / MODEL_GUARDED_STATUS_WRITES)
    assert writes, "model guard found no status writes to judge"
    for model, assigned in writes:
        assert model == "PublicationDelivery", (model, assigned)
        assert assigned in (
            "PublicationDeliveryStatus.SENT.value",
            "PublicationDeliveryStatus.PENDING.value"), assigned


def test_the_model_scanner_names_a_trade_status_write(tmp_path):
    (tmp_path / "a.py").write_text(
        "def settle(row: UserTrade):\n"
        "    row.status = UserTradeStatusEnum.CLOSED\n"
        "def record(row: PublicationDelivery):\n"
        "    row.status = PublicationDeliveryStatus.SENT.value\n")
    assert _status_write_models(tmp_path / "a.py") == [
        ("UserTrade", "UserTradeStatusEnum.CLOSED"),
        ("PublicationDelivery", "PublicationDeliveryStatus.SENT.value")]


EVIDENCE_MANIFEST_STATUS_WRITES = "application/services/progress_checkpoints.py"


def _evidence_manifest_status_writes(path: Path) -> list:
    """(provenance, assigned status) per .status write, in source order.

    Provenance is "EvidenceManifest" only when the receiver is bound,
    in the same function, to a select(EvidenceManifest) query -- directly
    or as the loop variable over its scalars. Any other receiver is
    None, so a write the guard cannot prove is an EvidenceManifest
    fails by name instead of passing on the file/count baseline.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    writes = []
    for func in (x for x in ast.walk(tree)
                 if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef))):
        # ast.walk descends into nested functions; drop their nodes so a
        # nested write is judged once, in its own scope.
        all_nodes = list(ast.walk(func))
        nested = {id(y) for x in all_nodes if x is not func
                  and isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef))
                  for y in ast.walk(x)}
        nodes = [x for x in all_nodes if id(x) not in nested]
        singles, collections = set(), set()
        for node in nodes:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                value = ast.unparse(node.value) if node.value else ""
                if "select(EvidenceManifest)" in value:
                    targets = node.targets if isinstance(node, ast.Assign) \
                        else [node.target]
                    bound = collections if ".scalars()" in value else singles
                    bound.update(t.id for t in targets
                                 if isinstance(t, ast.Name))
            if isinstance(node, (ast.For, ast.AsyncFor)) \
                    and isinstance(node.iter, ast.Name) \
                    and node.iter.id in collections \
                    and isinstance(node.target, ast.Name):
                singles.add(node.target.id)
        for node in nodes:
            if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) \
                    else [node.target]
                for target in targets:
                    if isinstance(target, ast.Attribute) \
                            and target.attr == "status":
                        receiver = target.value.id if isinstance(
                            target.value, ast.Name) else None
                        assigned = node.value.value if isinstance(
                            node.value, ast.Constant) else (
                            ast.unparse(node.value) if node.value else None)
                        writes.append((node.lineno,
                                       "EvidenceManifest"
                                       if receiver in singles else None,
                                       assigned))
    return [(provenance, assigned)
            for _lineno, provenance, assigned in sorted(writes)]


def test_progress_checkpoints_status_writes_are_evidence_manifest_only():
    # The five baseline writes above, named: the archive manifest's own
    # state machine (quarantine on read-back mismatch, commit after
    # verified read-back, orphan adoption/expiry at boot reconcile,
    # missing-object incident). A sixth write, or one on any other
    # model, fails here and in the count baseline.
    assert _evidence_manifest_status_writes(
        SRC / EVIDENCE_MANIFEST_STATUS_WRITES) == [
        ("EvidenceManifest", "QUARANTINED"),
        ("EvidenceManifest", "COMMITTED"),
        ("EvidenceManifest", "COMMITTED"),
        ("EvidenceManifest", "ORPHAN"),
        ("EvidenceManifest", "MISSING_INCIDENT")]


def test_the_evidence_manifest_scanner_names_an_unproven_receiver(tmp_path):
    (tmp_path / "a.py").write_text(
        "def commit(session):\n"
        "    manifest = session.execute(\n"
        "        select(EvidenceManifest)).scalar_one_or_none()\n"
        "    manifest.status = 'COMMITTED'\n"
        "def reconcile(session, trade):\n"
        "    manifests = session.execute(\n"
        "        select(EvidenceManifest)).scalars().all()\n"
        "    for manifest in manifests:\n"
        "        manifest.status = 'ORPHAN'\n"
        "    trade.status = 'CLOSED'\n")
    assert _evidence_manifest_status_writes(tmp_path / "a.py") == [
        ("EvidenceManifest", "COMMITTED"),
        ("EvidenceManifest", "ORPHAN"),
        (None, "CLOSED")]


def test_the_definition_scanner_sees_a_second_definition(tmp_path):
    (tmp_path / "a.py").write_text("async def route_text_ai_first(x):\n    return x\n")
    (tmp_path / "b.py").write_text("class C:\n    def route_text_ai_first(self):\n        pass\n# def route_text_ai_first(): pass\n")
    assert _defs(tmp_path, "route_text_ai_first") == {"a.py": 1, "b.py": 1}


def test_the_status_scanner_counts_attribute_writes_only(tmp_path):
    (tmp_path / "a.py").write_text("def f(r):\n    r.status = 'X'\n    r.status += 'Y'\n    status = 1\n    d['status'] = 2\n")
    assert _status_writes(tmp_path) == {"a.py": 2}


def test_the_owner_list_names_every_requested_owner():
    assert {"route_text_ai_first", "replay_candles", "build_single_result_card", "show_forward_draft"} <= set(OWNERS)


# M3 (c): the attribute scan above misses three other ways to write a trade/recommendation status. Their approved baseline is EMPTY:
# a Core/Query UPDATE on UserTrade or Recommendation that sets status, setattr(obj, "status", ...), and raw SQL text.
import re  # noqa: E402

_ENTITIES = ("UserTrade", "Recommendation")
_RAW_SQL = re.compile(r"update\s+(user_trades|recommendations)\b[^;]*\bset\b[^;]*\bstatus\b", re.I | re.S)


def _indirect_status_writes(root: Path) -> dict:
    found = {}
    for p in root.rglob("*.py"):
        n = 0
        for x in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(x, ast.Constant) and isinstance(x.value, str) and _RAW_SQL.search(x.value):
                n += 1
            if not isinstance(x, ast.Call):
                continue
            f = x.func
            if isinstance(f, ast.Name) and f.id == "setattr" and len(x.args) >= 2 and isinstance(x.args[1], ast.Constant) and x.args[1].value == "status":
                n += 1
            if isinstance(f, ast.Attribute) and f.attr in ("values", "update") and any(e in ast.unparse(f.value) for e in _ENTITIES):
                keys = {k.arg for k in x.keywords} | {k.value for a in x.args if isinstance(a, ast.Dict) for k in a.keys if isinstance(k, ast.Constant)}
                if "status" in keys:
                    n += 1
        if n:
            found[p.relative_to(root).as_posix()] = n
    return found


def test_no_indirect_status_write_on_a_trade_or_recommendation():
    assert _indirect_status_writes(SRC) == {}, (
        "A UserTrade/Recommendation status is written by UPDATE, setattr or raw SQL. Status changes go only through LifecycleService "
        "(lifecycle_service.py); creation goes only through the single creation hinge create_trade_from_forwarding_async.")


def test_the_indirect_scanner_sees_each_form_and_ignores_other_tables(tmp_path):
    (tmp_path / "a.py").write_text(
        "def f(s, t):\n"
        "    s.execute(update(UserTrade).where(UserTrade.id == 1).values(status='X'))\n"      # Core UPDATE
        "    s.query(Recommendation).filter().update({'status': 'X'})\n"                      # Query UPDATE
        "    setattr(t, 'status', 'X')\n"                                                     # setattr
        "    s.execute(text(\"UPDATE user_trades SET status = 'X' WHERE id = 1\"))\n"          # raw SQL
    )
    (tmp_path / "b.py").write_text(
        "def g(s, item):\n"
        "    s.execute(update(AiRetryJob).where(AiRetryJob.id == 1).values(status='DONE'))\n"  # another table
        "    s.execute(update(UserTrade).where(UserTrade.id == 1).values(arrival_price=1))\n"   # not status
        "    item.update({'status': 'X'})\n"                                                    # a plain dict
        "    setattr(t, 'orm_status_value', 'X')\n"                                             # not status
    )
    assert _indirect_status_writes(tmp_path) == {"a.py": 4}


# INSERT sites: creating a row with an initial status is not a transition, but a new site is a new creator, so the list is exact.
# creation_service.py: (1) the analyst Recommendation create: a DISCLOSED site (v4.1 does not list it; it creates the analyst's
# published recommendation, not a user trade), (2) the single creation hinge (create_trade_from_forwarding_async), (3) the
# analyst-recommendation UserTrade: the fourth user-trade creation, declared in v4.1 section 4هـ "نطاق M3" (line 214); whether
# the exception stays is still an open [U] owner question.
INSERTS_WITH_STATUS = {"application/services/creation_service.py": 3}


def _inserts_with_status(root: Path) -> dict:
    found = {}
    for p in root.rglob("*.py"):
        n = 0
        for x in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(x, ast.Call) and getattr(x.func, "id", getattr(x.func, "attr", "")) in _ENTITIES and any(k.arg == "status" for k in x.keywords):
                n += 1
        if n:
            found[p.relative_to(root).as_posix()] = n
    return found


def test_trade_and_recommendation_inserts_with_a_status_are_the_declared_sites():
    assert _inserts_with_status(SRC) == INSERTS_WITH_STATUS, (
        "A UserTrade/Recommendation is created with a status in a place that is not an allowed INSERT site. Allowed sites: "
        + ", ".join(f"{k} x{v}" for k, v in INSERTS_WITH_STATUS.items())
        + " (Recommendation create, the single creation hinge create_trade_from_forwarding_async, the analyst-recommendation UserTrade). "
        "Create trades through the single creation hinge and change status only through LifecycleService.")


def test_the_insert_scanner_counts_only_status_constructors(tmp_path):
    (tmp_path / "a.py").write_text("def f():\n    UserTrade(status=1)\n    m.Recommendation(status=2)\n    UserTrade(asset='X')\n    Other(status=3)\n")
    assert _inserts_with_status(tmp_path) == {"a.py": 2}


# Alembic migrations are EXCLUDED by path from the src scans above: a migration is a one-off schema/data step, not a runtime writer.
# The only two that set a trade/recommendation status are the 2025-11-19 historical enum repairs (status -> CLOSED). A third one
# fails here so it is reviewed in the open.
ALEMBIC = Path(__file__).resolve().parents[1] / "alembic" / "versions"
_MIGRATION_SET = re.compile(r"update\s+(user_trades|recommendations)\s+set\b(.*?)(?:\bwhere\b|\"\"\"|;)", re.I | re.S)
APPROVED_STATUS_MIGRATIONS = {"20251119_add_status_constraints.py", "20251119_fix_enum_statuses.py"}


def _status_setting_migrations(root: Path) -> set:
    return {p.name for p in root.glob("*.py")
            if any(re.search(r"(?<![\w.])status\s*=", m.group(2), re.I) for m in _MIGRATION_SET.finditer(p.read_text(encoding="utf-8")))}


def test_only_the_two_historical_enum_repairs_set_a_status_in_a_migration():
    assert _status_setting_migrations(ALEMBIC) == APPROVED_STATUS_MIGRATIONS, (
        "A migration sets user_trades/recommendations status. Status changes belong to LifecycleService; a data repair needs review here.")


def test_the_migration_scanner_sees_a_status_set_and_ignores_a_status_filter(tmp_path):
    (tmp_path / "a.py").write_text("op.execute(\"UPDATE user_trades SET status = 'CLOSED' WHERE x\")\n")
    (tmp_path / "b.py").write_text("op.execute(\"UPDATE user_trades SET open_size_percent = 0 WHERE status = 'CLOSED'\")\n")
    assert _status_setting_migrations(tmp_path) == {"a.py"}
