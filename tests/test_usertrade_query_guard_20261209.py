"""v4.1 M1c risk 1 (WATCH items must not leak into portfolio reads): a STATIC guard over every function that queries UserTrade.
HONEST SCOPE: this is a TEXT/AST scan, not a runtime proof. It reads each function under src/capitalguard (models excluded), and
flags a function that contains `query(UserTrade...)` / `select(UserTrade...)` (also func.x(UserTrade...)) but never mentions
is_personal or tracking_kind anywhere in its body (or applies the verified shared personal population to a SQL WHERE). Granularity is the FUNCTION, not the single query: a function with one guarded and
one unguarded query passes. Queries built dynamically (variables, relationship loads, raw SQL) are not seen.
Every flagged function must be in ALLOWED with a stated reason, so a NEW unguarded UserTrade query fails here until someone
declares it. An ALLOWED entry that no longer matches (function guarded, renamed or removed) also fails, so the list cannot rot.
Categories: BY_REF (acts on one row found by id/public_ref; the row's own status rules apply), INDEX (price subscriptions: WATCH is
wanted), ADMIN (diagnostic counts), INVARIANT (relies only on 'a WATCH row is never ACTIVATED'), (none now)."""
import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "src" / "capitalguard"
QUERY = re.compile(r"\b(query|select)\(\s*(?:func\.\w+\(\s*)?(?:[A-Za-z_.]*\.)?UserTrade\b")
GUARD = re.compile(r"is_personal|tracking_kind")
POPULATION_FILE = "infrastructure/db/performance_repository.py"
POPULATION_MODULE = "capitalguard.infrastructure.db.performance_repository"
POPULATION = "personal_performance_population"


def _verified_population(files):
    # Recognize only the actual Core predicate, with is_personal as a required conjunction.
    # An arbitrary same-named helper, a comment, or a bare call does not grant an exception.
    tree = ast.parse(files.get(POPULATION_FILE, ""))
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef) or fn.name != POPULATION:
            continue
        statements = [n for n in fn.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
        if len(statements) != 1 or not isinstance(ret := statements[0], ast.Return):
            return False
        call = ret.value
        return (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "and_"
                and any(isinstance(n, ast.Attribute) and n.attr == "is_personal"
                        and isinstance(n.value, ast.Name) and n.value.id == "UserTrade" for n in call.args))
    return False


def _applies_population(ch, src):
    for node in ast.walk(ch):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "where" or not QUERY.search(ast.get_source_segment(src, node.func.value) or ""):
            continue
        if any(isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name) and arg.func.id == POPULATION
               for arg in node.args):
            return True
    return False


A = "application/services/"
ALLOWED = {
    (A + "audit_service.py", "AuditService.get_user_trade_events_for_user"): "BY_REF: events of one trade of the actor",
    (A + "historical_inspect_service.py", "active_user_counts"): "ADMIN: distinct user ids for a diagnostic report",
    (A + "historical_inspect_service.py", "ops_counters"): "ADMIN: global CLOSED count; a WATCH row never reaches CLOSED (terminal state is CANCELLED)",
    (A + "lifecycle_service.py", "LifecycleService._has_linked_recommendation_delivery_or_follower"):
        "BY_REF: reject any follower linked to the exact locked native recommendation; no portfolio query or UserTrade change",
    (A + "lifecycle_service.py", "LifecycleService.stage_verified_recommendation_closure"):
        "BY_REF: lock only followers of the same recommendation, prove their chronology, then use the existing mirror writer",
    (A + "lifecycle_service.py", "LifecycleService._sync_tracked_trades_from_recommendation"): "BY_REF: followers of one TRACKED_RECOMMENDATION",
    (A + "lifecycle_service.py", "LifecycleService.close_user_trade_async"): "INVARIANT: ACTIVATED-only; WATCH is never ACTIVATED",
    (A + "lifecycle_service.py", "LifecycleService.partial_close_user_trade_async"): "INVARIANT: ACTIVATED-only; WATCH is never ACTIVATED",
    (A + "lifecycle_service.py", "LifecycleService.move_user_trade_stop_to_breakeven_async"): "INVARIANT: ACTIVATED-only; WATCH is never ACTIVATED",
    (A + "lifecycle_service.py", "LifecycleService.user_trade_be_identity"): "BY_REF: identity read for a breakeven request",
    (A + "web_command_service.py", "WebCommandService.activate_continuum_user_trade"): "BY_REF: lifecycle refuses a non-personal row downstream",
    (A + "web_command_service.py", "WebCommandService.cancel_pending_user_trade"): "BY_REF: the lifecycle refuses a WATCH row (is_personal guard); the web layer wraps its ValueError as a 409",
    (A + "web_command_service.py", "WebCommandService.update_pending_user_trade_entry"): "BY_REF: the lifecycle refuses a WATCH row (is_personal guard); the web layer wraps its ValueError as a 409",
    (A + "web_command_service.py", "WebCommandService.close_user_trade"): "INVARIANT: lifecycle accepts ACTIVATED only",
    (A + "web_command_service.py", "WebCommandService.partial_close_user_trade"): "INVARIANT: lifecycle accepts ACTIVATED only",
    (A + "web_command_service.py", "WebCommandService.move_user_trade_stop_to_breakeven"): "INVARIANT: lifecycle accepts ACTIVATED only",
    ("infrastructure/db/repository.py", "RecommendationRepository.find_user_trade_by_source_id"):
        "BY_REF: only caller is create_trade_from_recommendation; the WATCH writer never sets source_recommendation_id",
    ("infrastructure/db/repository.py", "RecommendationRepository.get_user_trade_by_id"): "BY_REF: one row by id",
    ("infrastructure/sched/price_streamer.py", "PriceStreamer._load_initial_symbols"): "INDEX: price subscriptions include WATCHLIST on purpose",
}


def unguarded_functions(root=ROOT, sources=None):
    found = set()
    files = sources if sources is not None else {p.relative_to(ROOT).as_posix(): p.read_text() for p in sorted(root.rglob("*.py"))
                                                  if "infrastructure/db/models" not in p.as_posix() and p.name != "models.py"}
    valid_population = _verified_population(files)
    for rel, src in files.items():
        if "UserTrade" not in src:
            continue

        tree = ast.parse(src)
        has_population = valid_population and (rel == POPULATION_FILE or any(
            isinstance(node, ast.ImportFrom) and node.module == POPULATION_MODULE
            and any(alias.name == POPULATION and alias.asname is None for alias in node.names)
            for node in tree.body
        ))

        def walk(node, prefix=""):
            for ch in ast.iter_child_nodes(node):
                if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    seg = ast.get_source_segment(src, ch) or ""
                    if (QUERY.search(seg) and not GUARD.search(seg)
                            and not (has_population and _applies_population(ch, src))):
                        found.add((rel, prefix + ch.name))
                    walk(ch, prefix + ch.name + ".")
                elif isinstance(ch, ast.ClassDef):
                    walk(ch, prefix + ch.name + ".")
        walk(tree)
    return found


def test_every_unguarded_usertrade_query_function_is_declared():
    new = unguarded_functions() - set(ALLOWED)
    assert not new, f"UserTrade query without is_personal/tracking_kind and not declared in ALLOWED: {sorted(new)}"


def test_the_allowed_list_has_no_stale_entries():
    stale = set(ALLOWED) - unguarded_functions()
    assert not stale, f"ALLOWED entries that are now guarded, renamed or removed (update the list): {sorted(stale)}"


def test_the_scan_catches_a_new_unguarded_query_and_ignores_a_guarded_one():
    bad = "def leak(s, uid):\n    return s.query(UserTrade).filter(UserTrade.user_id == uid).all()\n"
    ok = "def fine(s, uid):\n    return s.query(UserTrade).filter(UserTrade.user_id == uid, UserTrade.is_personal).all()\n"
    agg = "def count(s):\n    return s.query(func.count(UserTrade.id)).scalar()\n"
    assert unguarded_functions(sources={"x.py": "from m import UserTrade\n" + bad}) == {("x.py", "leak")}
    assert unguarded_functions(sources={"x.py": "from m import UserTrade\n" + ok}) == set()
    assert unguarded_functions(sources={"x.py": "from m import UserTrade\n" + agg}) == {("x.py", "count")}


def test_shared_population_only_counts_for_the_canonical_positive_where_clause():
    source = "def personal_performance_population(uid):\n    return and_(UserTrade.user_id == uid, UserTrade.is_personal)\n"
    imported = f"from {POPULATION_MODULE} import {POPULATION}\n"
    scoped = "def read(uid):\n    return select(UserTrade).where(personal_performance_population(uid))\n"
    assert unguarded_functions(sources={POPULATION_FILE: source, "scoped.py": imported + scoped}) == set()
    for candidate in (
        scoped.replace(".where(personal_performance_population(uid))", ""),
        scoped.replace("return select", "personal_performance_population(uid)\n    return select").replace(".where(personal_performance_population(uid))", ""),
        scoped.replace("where(personal_", "where(~personal_"),
        scoped.replace("where(personal_performance_population(uid))", "where(other_predicate(personal_performance_population(uid)))"),
    ):
        assert unguarded_functions(sources={POPULATION_FILE: source, "scoped.py": imported + candidate}) == {("scoped.py", "read")}
    assert unguarded_functions(sources={POPULATION_FILE: source.replace("UserTrade.is_personal", "True"),
                                        "scoped.py": imported + scoped}) == {("scoped.py", "read")}
    assert unguarded_functions(sources={POPULATION_FILE: source, "scoped.py": scoped}) == {("scoped.py", "read")}
