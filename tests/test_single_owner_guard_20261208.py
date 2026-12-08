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
ADAPTER = "interfaces/telegram/presentation_adapter.py"

# name -> (approved definitions, approved callers)
OWNERS = {
    # reader: one definition each; the verified router is called by the live forward path, the typed-text preview and the shadow audit
    "route_text_ai_first": ({ROUTING: 1}, {ROUTING: 1}),
    "route_text_ai_first_verified": ({ROUTING: 1}, {H: 1, T: 1, "application/services/historical_ai_shadow.py": 1}),
    # historical engine: one full evaluator
    "replay_candles": ({REPLAY: 1}, {REPLAY: 4, LIFE: 1}),   # LIFE: the Follow gap fill (evaluate_follow_gap), the same evaluator, rolled back
    # PR3+M4: the second WATCH evaluator is deleted; a followed item adopts the historical run's boundary (no definition, no caller)
    "replay_watch_candles": ({}, {}),
    "replay_watch_item_async": ({}, {}),
    # presentation: one single-result card builder, called only by the historical handler
    "build_single_result_card": ({ADAPTER: 1}, {H: 2}),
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
    "application/services/historical_web_intake_service.py": 3,
    "application/services/historical_evidence_ingestion_service.py": 1,
    "application/services/publication_outbox_service.py": 4,
    REPLAY: 13,
    LIFE: 15,
}


def test_every_owner_has_exactly_the_approved_definitions():
    for name, (defs, _callers) in OWNERS.items():
        assert _defs(SRC, name) == defs, name


def test_every_owner_has_exactly_the_approved_callers():
    for name, (_defs_, callers) in OWNERS.items():
        assert _scan(SRC, name) == callers, name


def test_status_writes_are_the_baseline_and_lifecycle_service_is_the_writer_for_recommendations_and_trades():
    assert _status_writes(SRC) == STATUS_WRITES


def test_the_definition_scanner_sees_a_second_definition(tmp_path):
    (tmp_path / "a.py").write_text("async def route_text_ai_first(x):\n    return x\n")
    (tmp_path / "b.py").write_text("class C:\n    def route_text_ai_first(self):\n        pass\n# def route_text_ai_first(): pass\n")
    assert _defs(tmp_path, "route_text_ai_first") == {"a.py": 1, "b.py": 1}


def test_the_status_scanner_counts_attribute_writes_only(tmp_path):
    (tmp_path / "a.py").write_text("def f(r):\n    r.status = 'X'\n    r.status += 'Y'\n    status = 1\n    d['status'] = 2\n")
    assert _status_writes(tmp_path) == {"a.py": 2}


def test_the_owner_list_names_every_requested_owner():
    assert {"route_text_ai_first", "replay_candles", "build_single_result_card", "show_forward_draft"} <= set(OWNERS)
