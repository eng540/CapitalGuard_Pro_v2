"""Decisive live-wiring acceptance for the architecture chain.

Owner order 2027-01-01 (Abdulmajeed): one runnable acceptance that
decides whether the merged architecture actually operates in the
live path, covering

  market event -> durable log -> path partition -> evaluation ->
  financial result / progress checkpoint -> boot resume with no
  loss and no financial duplicate,
  a failing/saturated symbol isolated from a healthy one,
  ownership transfer with the stale owner's write rejected whole,
  a market gap recovered selectively in true agg order,
  on PostgreSQL where dialect behaviour matters (lease CAS and
  database-clock expiry, checkpoint fencing locks).

Two kinds of evidence, kept apart on purpose:

* WIRING GATES (static reachability): BootProgressResumer,
  WorkerLeaseStore and SelectiveRecoveryService must be reachable
  from the production entry points (API startup, build_services,
  AlertService.start, PriceStreamer) through real references in
  ``src``.  A component that exists only as a library exercised by
  its own unit tests is NOT wired, however green those tests are.
  On main 60adcb87 these gates FAIL: that failure is the recorded
  gap evidence, not a defect of this file.  They are designed to
  pass only after the three wiring heads (worker isolation,
  selective recovery, startup resumer) are merged.  Dynamic
  dispatch (getattr/importlib strings) does not satisfy a gate:
  wiring must keep an explicit typed reference (construction,
  annotation, or an explicitly named attribute) so the live path
  stays auditable.

* BEHAVIOURAL CHAIN (dynamic): the production components composed
  in the order the wiring must compose them, against a real
  database file (SQLite) and, when configured, a real PostgreSQL.
  "Kill" is logical: every engine/session is disposed and the same
  database reopened, exactly as a restarted process finds it.
  Fixture prices are deterministic acceptance inputs; nothing here
  claims a live Binance feed, a live process, or Telegram
  delivery.  The evaluator callback is the harness standing where
  the existing engine stands in production wiring: it reads the
  persisted log rows of the interval and stages the transition the
  written levels dictate (stop 95 / target 110 for the fixture
  recommendation); it invents no price and no result.

PostgreSQL: set CG_TEST_PG_URL (loopback/socket, database name
starting ``cg_test``) plus CG_TEST_PG_CLUSTER_ID equal to the
cluster system_identifier -- the same destructive-test guard as
the other PG suites, because this file truncates its tables.
Without it the PostgreSQL parameter skips.  With
CG_LIVE_ACCEPTANCE_REQUIRE_PG=1 a missing/invalid PostgreSQL is a
FAILURE, so the post-merge gate cannot silently skip the dialect
that production runs.

Run:
  python -m pytest tests/test_live_acceptance_decisive_20270101.py -q
"""
import ast
import asyncio
import hashlib
import os
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.evaluation_checkpoint import (
    AdvanceOutcome, CheckpointKey, EvaluationCheckpointStore,
    StaleGenerationError, stage_result_rows)
from capitalguard.application.services.event_log_shadow import (
    EventLogShadowWriter)
from capitalguard.application.services.progress_checkpoints import (
    ProgressCheckpointStore, ProgressPoint)
from capitalguard.application.services.progress_resumer import (
    BootProgressResumer, EvaluationOutcome)
from capitalguard.application.services.selective_recovery_service import (
    MarketGapRepository, SelectiveRecoveryService)
from capitalguard.application.services.worker_lease import (
    LeaseHeldError, LeaseRenewalFailed, StaleLeaseError,
    WorkerLeaseStore)
from capitalguard.domain.market_event import event_from_payload
from capitalguard.domain.selective_recovery import (
    AggPrint, Candle, GapCause, GapState, Influencer,
    InfluencerKind as IK, MarketGap, PathKind,
    RecommendationSnapshot, RecoveryError)
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint, EvaluationIntervalDeposit, EvaluationResult)
from capitalguard.infrastructure.db.models.event_log import (
    MarketEventBatchHead, MarketEventLog, MarketEventLogAnchor)
from capitalguard.infrastructure.db.models.market_gap import (
    MarketGapEvidenceRow, MarketGapRow)
from capitalguard.infrastructure.db.models.path_lease import (
    PathLease, ShardAssignment)
from capitalguard.infrastructure.db.models.progress_checkpoint import (
    EvidenceManifest, MarketEventReceipt, PathProgressCheckpoint)
from capitalguard.infrastructure.sched.path_partitions import (
    PathPartitionSupervisor)

BTC = CheckpointKey("binance", "Futures", "BTCUSDT")
ETH = CheckpointKey("binance", "Futures", "ETHUSDT")
TABLES = [EvaluationCheckpoint.__table__,
          EvaluationIntervalDeposit.__table__,
          EvaluationResult.__table__, MarketEventLog.__table__,
          MarketEventBatchHead.__table__,
          MarketEventLogAnchor.__table__,
          PathProgressCheckpoint.__table__,
          MarketEventReceipt.__table__, EvidenceManifest.__table__,
          PathLease.__table__, ShardAssignment.__table__,
          MarketGapRow.__table__, MarketGapEvidenceRow.__table__]
SRC = Path(__file__).resolve().parents[1] / "src"


# =====================================================================
# Wiring gates: static reachability from production entry points
# =====================================================================

def _module_name(path: Path) -> str:
    rel = path.relative_to(SRC).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


class _Graph:
    """Reference graph over ``src``: functions/methods as nodes,
    an edge wherever a body references another definition through a
    name, a typed receiver (construction / annotation / explicitly
    named attribute), a module attribute, or a callback reference.
    Importing a module also visits its module-level code."""

    # Method names distinctive enough to resolve on an untyped
    # receiver; generic verbs (acquire/plan/verify/...) require a
    # typed or explicitly named receiver, so an unrelated
    # ``store.acquire`` can never satisfy the lease gate.
    _DISTINCTIVE = {
        "resume_all": "BootProgressResumer",
        "resume_scope": "BootProgressResumer",
        "verify_fencing": "WorkerLeaseStore",
    }
    _NAMED_RECEIVERS = (
        ("lease", "WorkerLeaseStore",
         {"acquire", "renew", "verify_fencing",
          "begin_evacuation", "complete_evacuation"}),
        ("resumer", "BootProgressResumer",
         {"resume_all", "resume_scope"}),
        ("selective", "SelectiveRecoveryService",
         {"plan", "capture", "verify", "evaluate"}),
        ("recovery_service", "SelectiveRecoveryService",
         {"plan", "capture", "verify", "evaluate"}),
    )

    def __init__(self):
        self.defs = {}          # (module, qualname) -> node
        self.classes = set()    # (module, qualname)
        self.bases = {}         # (module, qualname) -> [class keys]
        self.module_imports = {}  # module -> {alias: (module, name|None)}
        self.trees = {}
        self._self_attr_cache = {}
        self._edge_cache = {}
        for path in sorted(SRC.rglob("*.py")):
            module = _module_name(path)
            tree = ast.parse(path.read_text(encoding="utf-8"))
            self.trees[module] = tree
            self.module_imports[module] = self._imports(module, tree)
            self._collect(module, tree, "")
        self._class_by_name = {}
        for module, qual in self.classes:
            self._class_by_name.setdefault(qual.rsplit(".", 1)[-1],
                                           []).append((module, qual))
        for (module, qual), node in list(self.defs.items()):
            if (module, qual) in self.classes:
                resolved = []
                for base in node.bases:
                    key = self._resolve_class(module, base, {})
                    if key:
                        resolved.append(key)
                self.bases[(module, qual)] = resolved

    # -- collection -------------------------------------------------
    def _collect(self, module, node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                qual = f"{prefix}{child.name}"
                self.defs[(module, qual)] = child
                self.classes.add((module, qual))
                self._collect(module, child, qual + ".")
            elif isinstance(child, (ast.FunctionDef,
                                    ast.AsyncFunctionDef)):
                qual = f"{prefix}{child.name}"
                self.defs[(module, qual)] = child
                self._collect(module, child, qual + ".")

    @staticmethod
    def _walk_pruned(root):
        """Nodes under root without descending into nested
        function/class bodies (those are separate graph nodes;
        attributing their references to the parent would invent
        wiring that never runs)."""
        stack = [root]
        while stack:
            node = stack.pop()
            yield node
            for child in ast.iter_child_nodes(node):
                if node is not root and isinstance(
                        child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                ast.ClassDef)):
                    continue
                stack.append(child)

    def _import_map(self, module, nodes):
        """alias -> (target module, original name or None for module)"""
        out = {}
        package = module.rsplit(".", 1)[0] if "." in module else ""
        for node in nodes:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        out[alias.asname] = (alias.name, None)
                    else:
                        out[alias.name.split(".")[0]] = (
                            alias.name.split(".")[0], None)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    parts = package.split(".") if package else []
                    keep = parts[:len(parts) - (node.level - 1)] \
                        if node.level > 1 else parts
                    base = ".".join(keep + ([base] if base else []))
                for alias in node.names:
                    out[alias.asname or alias.name] = (base, alias.name)
        return out

    def _imports(self, module, tree):
        return self._import_map(module, self._walk_pruned(tree))

    # -- resolution -------------------------------------------------
    def _resolve_class(self, module, expr, local_imports):
        """AST expression naming a class -> (module, qualname)|None"""
        imports = {**self.module_imports.get(module, {}),
                   **local_imports}
        if isinstance(expr, ast.Name):
            if (module, expr.id) in self.classes:
                return (module, expr.id)
            hit = imports.get(expr.id)
            if hit and hit[1] and (hit[0], hit[1]) in self.classes:
                return (hit[0], hit[1])
            if hit and hit[1]:
                # from pkg import submodule.Class style re-export:
                # resolve by unique class name as a last resort.
                cands = self._class_by_name.get(hit[1], [])
                if len(cands) == 1:
                    return cands[0]
            return None
        if isinstance(expr, ast.Attribute):
            # module.Class or pkg.module.Class
            chain = []
            cur = expr
            while isinstance(cur, ast.Attribute):
                chain.append(cur.attr)
                cur = cur.value
            if isinstance(cur, ast.Name):
                chain.reverse()
                hit = imports.get(cur.id)
                if hit:
                    mod = hit[0] if hit[1] is None else \
                        f"{hit[0]}.{hit[1]}"
                    for i in range(len(chain)):
                        cand_mod = ".".join([mod] + chain[:i])
                        cand_qual = ".".join(chain[i:])
                        if (cand_mod, cand_qual) in self.classes:
                            return (cand_mod, cand_qual)
            return None
        if isinstance(expr, ast.Subscript):  # Optional[Class] etc.
            return self._resolve_class(module, expr.value,
                                       local_imports) or \
                self._resolve_class(module, expr.slice, local_imports)
        if isinstance(expr, ast.BinOp):  # Class | None
            return self._resolve_class(module, expr.left,
                                       local_imports) or \
                self._resolve_class(module, expr.right, local_imports)
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            try:
                parsed = ast.parse(expr.value, mode="eval").body
            except SyntaxError:
                return None
            return self._resolve_class(module, parsed, local_imports)
        return None

    def _method(self, class_key, name, seen=None):
        seen = seen or set()
        if class_key in seen:
            return None
        seen.add(class_key)
        module, qual = class_key
        if (module, f"{qual}.{name}") in self.defs:
            return (module, f"{qual}.{name}")
        for base in self.bases.get(class_key, []):
            hit = self._method(base, name, seen)
            if hit:
                return hit
        return None

    def _named_receiver_class(self, receiver_name, method):
        lowered = receiver_name.lower()
        for marker, class_name, methods in self._NAMED_RECEIVERS:
            if marker in lowered and method in methods:
                cands = self._class_by_name.get(class_name, [])
                if len(cands) == 1:
                    return cands[0]
        return None

    # -- edges --------------------------------------------------------
    def _self_attr_types(self, module, class_key):
        if class_key in self._self_attr_cache:
            return self._self_attr_cache[class_key]
        types = {}
        cls_node = self.defs[class_key]
        for item in cls_node.body:
            if not isinstance(item, (ast.FunctionDef,
                                     ast.AsyncFunctionDef)):
                continue
            nodes = list(self._walk_pruned(item))
            local = self._import_map(module, nodes)
            for sub in nodes:
                if isinstance(sub, ast.Assign) and len(sub.targets) == 1:
                    target = sub.targets[0]
                    if isinstance(target, ast.Attribute) and isinstance(
                            target.value, ast.Name) \
                            and target.value.id == "self":
                        key = self._constructed(module, sub.value, local)
                        if key:
                            types[target.attr] = key
        self._self_attr_cache[class_key] = types
        return types

    def _edges(self, module, qual):
        if (module, qual) in self._edge_cache:
            return self._edge_cache[(module, qual)]
        node = self.defs[(module, qual)]
        nodes = list(self._walk_pruned(node))
        local_imports = self._import_map(module, nodes)
        imports = {**self.module_imports.get(module, {}),
                   **local_imports}
        enclosing_class = None
        parts = qual.split(".")
        for i in range(len(parts) - 1, 0, -1):
            cand = ".".join(parts[:i])
            if (module, cand) in self.classes:
                enclosing_class = (module, cand)
                break

        # Receiver typing: locals, params, self.<attr>.
        var_types = {}
        args = node.args if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)) else None
        if args is not None:
            for arg in (list(args.posonlyargs) + list(args.args)
                        + list(args.kwonlyargs)):
                if arg.annotation is not None:
                    key = self._resolve_class(module, arg.annotation,
                                              local_imports)
                    if key:
                        var_types[arg.arg] = key
        self_attr_types = self._self_attr_types(module, enclosing_class) \
            if enclosing_class is not None else {}
        for sub in nodes:
            if isinstance(sub, ast.Assign) and len(sub.targets) == 1 \
                    and isinstance(sub.targets[0], ast.Name):
                key = self._constructed(module, sub.value,
                                        local_imports)
                if key:
                    var_types[sub.targets[0].id] = key
                elif isinstance(sub.value, ast.Name) \
                        and sub.value.id in var_types:
                    var_types[sub.targets[0].id] = \
                        var_types[sub.value.id]
            elif isinstance(sub, ast.AnnAssign) and isinstance(
                    sub.target, ast.Name) and sub.annotation is not None:
                key = self._resolve_class(module, sub.annotation,
                                          local_imports)
                if key:
                    var_types[sub.target.id] = key

        edges = set()
        for sub in nodes:
            if isinstance(sub, ast.Name):
                hit = imports.get(sub.id)
                if hit and hit[1]:
                    if (hit[0], hit[1]) in self.defs:
                        edges.add((hit[0], hit[1]))
                        init = self._method((hit[0], hit[1]), "__init__") \
                            if (hit[0], hit[1]) in self.classes else None
                        if init:
                            edges.add(init)
                    edges.add((hit[0], "<module>"))
                elif (module, sub.id) in self.defs:
                    edges.add((module, sub.id))
                else:
                    nested = f"{qual}.{sub.id}"
                    if (module, nested) in self.defs:
                        edges.add((module, nested))
            elif isinstance(sub, ast.Attribute):
                target = self._attribute_target(
                    module, sub, local_imports, imports, var_types,
                    self_attr_types, enclosing_class)
                if target:
                    edges.add(target)
        edges = {e for e in edges
                 if e in self.defs or e[1] == "<module>"}
        self._edge_cache[(module, qual)] = edges
        return edges

    def _constructed(self, module, expr, local_imports):
        if isinstance(expr, ast.Call):
            return self._resolve_class(module, expr.func, local_imports)
        return None

    def _attribute_target(self, module, node, local_imports, imports,
                          var_types, self_attr_types, enclosing_class):
        method = node.attr
        receiver = node.value
        # ClassName.method / module.ClassName.method
        key = self._resolve_class(module, receiver, local_imports)
        if key:
            return self._method(key, method)
        # ClassName(...).method
        key = self._constructed(module, receiver, local_imports)
        if key:
            return self._method(key, method)
        # super().method
        if isinstance(receiver, ast.Call) and isinstance(
                receiver.func, ast.Name) and receiver.func.id == "super" \
                and enclosing_class is not None:
            for base in self.bases.get(enclosing_class, []):
                hit = self._method(base, method)
                if hit:
                    return hit
            return None
        # self.method / self.attr.method
        if isinstance(receiver, ast.Name) and receiver.id == "self" \
                and enclosing_class is not None:
            return self._method(enclosing_class, method)
        if isinstance(receiver, ast.Attribute) and isinstance(
                receiver.value, ast.Name) and receiver.value.id == "self":
            key = self_attr_types.get(receiver.attr) or \
                self._named_receiver_class(receiver.attr, method)
            if key:
                return self._method(key, method)
        # var.method
        if isinstance(receiver, ast.Name):
            key = var_types.get(receiver.id) or \
                self._named_receiver_class(receiver.id, method)
            if key:
                return self._method(key, method)
        # distinctive method on any receiver
        class_name = self._DISTINCTIVE.get(method)
        if class_name:
            cands = self._class_by_name.get(class_name, [])
            if len(cands) == 1:
                return self._method(cands[0], method)
        return None

    def reachable(self, roots):
        seen = set()
        stack = list(roots)
        while stack:
            item = stack.pop()
            if item in seen:
                continue
            seen.add(item)
            if item[1] == "<module>":
                # Module-level references of an imported module.
                tree = self.trees.get(item[0])
                if tree is None:
                    continue
                holder = ast.FunctionDef(
                    name="<module>", args=ast.arguments(
                        posonlyargs=[], args=[], kwonlyargs=[],
                        kw_defaults=[], defaults=[]),
                    body=[n for n in tree.body
                          if not isinstance(n, (ast.ClassDef,
                                                ast.FunctionDef,
                                                ast.AsyncFunctionDef))],
                    decorator_list=[])
                self.defs[item] = holder
                stack.extend(self._edges(item[0], "<module>"))
                continue
            if item in self.defs and item not in self.classes:
                stack.extend(self._edges(*item))
        return seen


ROOTS = [
    ("capitalguard.interfaces.api.main", "on_startup"),
    ("capitalguard.interfaces.api.main", "_start_market_observers"),
    ("capitalguard.boot", "build_services"),
    ("capitalguard.application.services.alert_service",
     "AlertService.start"),
    ("capitalguard.infrastructure.sched.price_streamer",
     "PriceStreamer.start"),
    ("capitalguard.infrastructure.sched.price_streamer",
     "PriceStreamer._handle_price"),
]


@pytest.fixture(scope="module")
def reachable():
    graph = _Graph()
    for root in ROOTS:
        assert root in graph.defs, f"entry point vanished: {root}"
    return graph.reachable(ROOTS)


def _assert_wired(reachable, module, qualnames, owner):
    missing = [q for q in qualnames if (module, q) not in reachable]
    assert not missing, (
        f"{owner} is not wired into the live path: "
        f"{', '.join(missing)} unreachable from production entry "
        f"points (startup/build_services/AlertService.start/"
        f"PriceStreamer). Library-only code is not live wiring.")


def test_wiring_gate_boot_resumer_reachable_at_startup(reachable):
    _assert_wired(
        reachable,
        "capitalguard.application.services.progress_resumer",
        ["BootProgressResumer.resume_all",
         "BootProgressResumer.resume_scope"],
        "startup resumer")


def test_wiring_gate_worker_lease_reachable_in_live_path(reachable):
    _assert_wired(
        reachable,
        "capitalguard.application.services.worker_lease",
        ["WorkerLeaseStore.acquire", "WorkerLeaseStore.renew",
         "WorkerLeaseStore.verify_fencing"],
        "worker lease/fencing")


def test_wiring_gate_selective_recovery_reachable_in_live_path(
        reachable):
    _assert_wired(
        reachable,
        "capitalguard.application.services.selective_recovery_service",
        ["SelectiveRecoveryService.plan",
         "SelectiveRecoveryService.capture",
         "SelectiveRecoveryService.verify",
         "SelectiveRecoveryService.evaluate"],
        "selective recovery")


# =====================================================================
# Database harness (SQLite file always; PostgreSQL when configured)
# =====================================================================

def _pg_url_or_skip():
    url = os.environ.get("CG_TEST_PG_URL", "")
    require = os.environ.get("CG_LIVE_ACCEPTANCE_REQUIRE_PG") == "1"
    if not url:
        if require:
            pytest.fail("CG_LIVE_ACCEPTANCE_REQUIRE_PG=1 but "
                        "CG_TEST_PG_URL is unset: PostgreSQL "
                        "acceptance must not silently skip")
        pytest.skip("no PostgreSQL: set CG_TEST_PG_URL "
                    "(+CG_TEST_PG_CLUSTER_ID) for the PG parameter")
    parsed = make_url(url)
    loopback = {"127.0.0.1", "::1", "localhost", "", None}
    if parsed.host not in loopback \
            or not (parsed.database or "").startswith("cg_test"):
        pytest.fail("CG_TEST_PG_URL must be loopback/socket with a "
                    "cg_test* database (this file truncates tables)")
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            cluster = str(conn.execute(text(
                "SELECT system_identifier FROM pg_control_system()"
            )).scalar())
    finally:
        engine.dispose()
    if cluster != os.environ.get("CG_TEST_PG_CLUSTER_ID", ""):
        pytest.fail("CG_TEST_PG_CLUSTER_ID does not match the "
                    "disposable cluster; refusing to truncate")
    return url


class Db:
    """One database; ``reopen`` = process death + restart on the
    same durable state (every engine/session disposed)."""

    def __init__(self, url):
        self.url = url
        self._open()

    def _open(self):
        kwargs = {"connect_args": {"timeout": 30}} \
            if self.url.startswith("sqlite") else {}
        self.engine = create_engine(self.url, **kwargs)
        self.factory = sessionmaker(bind=self.engine,
                                    expire_on_commit=False)

    def reopen(self):
        self.engine.dispose()
        self._open()

    def close(self):
        self.engine.dispose()


@pytest.fixture(params=["sqlite", "postgresql"])
def db(request, tmp_path):
    if request.param == "sqlite":
        handle = Db(f"sqlite:///{tmp_path / 'acceptance.db'}")
    else:
        handle = Db(_pg_url_or_skip())
    Base.metadata.create_all(handle.engine, tables=TABLES)
    if request.param == "postgresql":
        names = ", ".join(t.name for t in TABLES)
        with handle.engine.begin() as conn:
            conn.execute(text(f"TRUNCATE {names} CASCADE"))
    yield handle
    handle.close()


def expire_lease(db, key):
    """Expiry by the database clock, as a crashed owner's lease
    would lapse; no worker-side time is an input anywhere."""
    session = db.factory()
    try:
        if session.bind.dialect.name == "postgresql":
            session.execute(text(
                "UPDATE path_leases SET expires_at = "
                "now() - interval '1 second' WHERE venue=:v "
                "AND market=:m AND symbol=:s"),
                {"v": key.venue, "m": key.market, "s": key.symbol})
        else:
            session.execute(text(
                "UPDATE path_leases SET expires_at = "
                "datetime('now', '-1 second') WHERE venue=:v "
                "AND market=:m AND symbol=:s"),
                {"v": key.venue, "m": key.market, "s": key.symbol})
        session.commit()
    finally:
        session.close()


def tick(symbol, agg_id, price):
    return event_from_payload(
        {"symbol": symbol, "market": "Futures", "price": price,
         "venue_ts": 1798670000000 + agg_id * 1000, "agg_id": agg_id},
        market="Futures", receive_time_ms=1798670000000 + agg_id * 1000)


def head_seq(session, key, id_min):
    return session.query(MarketEventBatchHead).filter_by(
        venue=key.venue, market=key.market, symbol=key.symbol,
        id_min=id_min).one().batch_seq


class EngineHarness:
    """Stands where the existing engine stands in the wiring: reads
    the interval's persisted log rows in agg order and stages the
    transition the fixture levels dictate (LONG stop 95, target
    110).  Records every call so repeats are visible."""

    def __init__(self, stop="95", target="110"):
        self.calls = []
        self.stop = Decimal(stop)
        self.target = Decimal(target)

    def __call__(self, session, key, interval):
        self.calls.append((key.symbol, interval.start_agg_id,
                           interval.end_agg_id))
        rows = session.query(MarketEventLog).filter_by(
            venue=key.venue, market=key.market, symbol=key.symbol,
        ).filter(MarketEventLog.agg_id >= interval.start_agg_id,
                 MarketEventLog.agg_id <= interval.end_agg_id,
                 ).order_by(MarketEventLog.agg_id).all()
        assert [r.agg_id for r in rows] == list(range(
            interval.start_agg_id, interval.end_agg_id + 1)), \
            "evaluator must receive the whole verified interval"
        transition = None
        for row in rows:  # true agg order decides the first touch
            price = Decimal(row.price)
            if price <= self.stop:
                transition = ("stop_hit", row.agg_id)
                break
            if price >= self.target:
                transition = ("target_hit", row.agg_id)
                break
        start, end = interval.start_agg_id, interval.end_agg_id

        def result_writer(sess):
            marker = sess.query(EvaluationCheckpoint).filter_by(
                venue=key.venue, market=key.market,
                symbol=key.symbol).one()
            if transition:
                action, at = transition
                rows_out = stage_result_rows(
                    sess, key, agg_start=start, agg_end=end,
                    transitions=[{
                        "transition_key":
                            f"recommendation_event:{action}:{at}",
                        "subject_type": "recommendation",
                        "subject_id": 7, "event_id": at,
                        "action": action, "result_status": "closed"}],
                    generation=marker.generation)
            else:
                rows_out = stage_result_rows(
                    sess, key, agg_start=start, agg_end=end,
                    transitions=[{
                        "transition_key": f"evaluated:{start}-{end}",
                        "subject_type": "interval",
                        "action": "evaluated"}],
                    generation=marker.generation)
            for row in rows_out:
                row.checkpoint_batch_seq = interval.batch_seq
            sess.flush()
            fingerprint = hashlib.sha256(
                ",".join(r.fingerprint for r in rows_out)
                .encode()).hexdigest()
            return len(rows_out), fingerprint

        if transition:
            return EvaluationOutcome(
                result_writer=result_writer,
                outbox_intent_keys=(
                    f"notice:{transition[0]}:{transition[1]}",))
        return EvaluationOutcome(result_writer=result_writer,
                                 no_transition=True)


def snapshot(db, key):
    session = db.factory()
    try:
        return ProgressCheckpointStore().snapshot(session, key)
    finally:
        session.close()


def result_actions(db, key):
    session = db.factory()
    try:
        return [r.action for r in session.query(EvaluationResult)
                .filter_by(venue=key.venue, market=key.market,
                           symbol=key.symbol)
                .order_by(EvaluationResult.id).all()]
    finally:
        session.close()


# =====================================================================
# Behavioural chain
# =====================================================================

def test_chain_event_log_partition_evaluate_checkpoint_restart(db):
    # -- partition: BTC saturates, ETH is untouched ----------------
    async def partition_step():
        sink = asyncio.Queue(maxsize=1)
        sink.put_nowait({"symbol": "SOLUSDT", "market": "Futures",
                         "agg_id": 0})
        resyncs = []
        sup = PathPartitionSupervisor(
            sink, max_queue_per_path=2,
            resync_requester=lambda k, a: resyncs.append(
                (str(k), a)) or True)
        payload = lambda s, i: {"symbol": s, "market": "Futures",
                                "price": 100.0, "agg_id": i}
        assert sup.offer(payload("BTCUSDT", 1)) == "queued"
        assert sup.offer(payload("BTCUSDT", 2)) == "queued"
        assert sup.offer(payload("BTCUSDT", 3)) == \
            "dropped_saturation"
        assert sup.offer(payload("ETHUSDT", 1)) == "queued"
        assert sup.offer(payload("ETHUSDT", 2)) == "queued"
        report = sup.report()
        assert report["degraded_paths"] == ["binance:Futures:BTCUSDT"]
        assert resyncs == [("binance:Futures:BTCUSDT", 3)]
        got = []
        for _ in range(5):
            item = await asyncio.wait_for(sink.get(), 2)
            sink.task_done()
            got.append(item)
        assert [p["agg_id"] for p in got
                if p["symbol"] == "BTCUSDT"] == [1, 2]
        assert [p["agg_id"] for p in got
                if p["symbol"] == "ETHUSDT"] == [1, 2]
        sup.stop()

    asyncio.run(partition_step())

    # -- ownership + durable log ------------------------------------
    leases = WorkerLeaseStore()
    session = db.factory()
    grant_a = leases.acquire(session, BTC, "worker-a",
                             assignment_epoch=1)
    grant_eth = leases.acquire(session, ETH, "worker-a",
                               assignment_epoch=1)
    session.commit()
    session.close()

    writer = EventLogShadowWriter(db.factory, enabled=True)
    btc_first = [tick("BTCUSDT", i, 100 - i / 10) for i in range(1, 11)]
    btc_second_prices = [99, 98, 97, 96, 94.9, 94, 93.5, 93, 92.5, 92]
    btc_second = [tick("BTCUSDT", 11 + i, p)
                  for i, p in enumerate(btc_second_prices)]
    eth_events = [tick("ETHUSDT", i, 50 + i / 10) for i in range(1, 6)]
    assert writer.write_events(btc_first) == 10
    assert writer.write_events(btc_second) == 10
    assert writer.write_events(eth_events) == 5

    snap = snapshot(db, BTC)
    assert snap.bound(ProgressPoint.RECEIVED) == 20
    assert snap.bound(ProgressPoint.PERSISTED) == 20
    assert snap.bound(ProgressPoint.EVALUATED) is None
    assert snap.violations == ()

    # -- evaluate first interval, financial result committed --------
    store = EvaluationCheckpointStore()
    session = db.factory()
    batch = head_seq(session, BTC, 1)
    fingerprint = store.verified_interval_fingerprint(
        session, BTC, start=1, end=10, batch_seq=batch)
    assert fingerprint
    harness = EngineHarness()
    from types import SimpleNamespace
    outcome = harness(session, BTC, SimpleNamespace(
        start_agg_id=1, end_agg_id=10, batch_seq=batch))
    result = store.advance_with_deposit(
        session, BTC, result_writer=outcome.result_writer,
        financially_committed=True, no_transition=True,
        interval_start_agg_id=1, interval_end_agg_id=10,
        batch_seq=batch, interval_fingerprint=fingerprint,
        generation=grant_a.generation)
    assert result.outcome is AdvanceOutcome.ADVANCED
    session.commit()
    session.close()
    assert harness.calls == [("BTCUSDT", 1, 10)]
    assert result_actions(db, BTC) == ["evaluated"]
    snap = snapshot(db, BTC)
    assert snap.bound(ProgressPoint.EVALUATED) == 10
    assert snap.bound(ProgressPoint.FINANCIALLY_COMMITTED) == 10

    # -- kill, restart, ownership transfer --------------------------
    db.reopen()
    expire_lease(db, BTC)
    session = db.factory()
    grant_b = leases.acquire(session, BTC, "worker-b",
                             assignment_epoch=2)
    session.commit()
    assert grant_b.generation == grant_a.generation + 1
    leases.renew(session, BTC, "worker-b", grant_b.generation)
    session.commit()
    assert leases.verify_fencing(
        session, BTC, "worker-b", grant_b.generation) == \
        grant_b.generation
    session.rollback()
    # The paused old owner can neither renew nor write: rejected
    # whole, no result row staged.
    with pytest.raises(LeaseRenewalFailed):
        leases.renew(session, BTC, "worker-a", grant_a.generation)
    session.rollback()
    with pytest.raises(StaleLeaseError):
        leases.verify_fencing(session, BTC, "worker-a",
                              grant_a.generation)
    session.rollback()
    with pytest.raises(StaleGenerationError):
        stage_result_rows(
            session, BTC, agg_start=11, agg_end=20,
            transitions=[{"transition_key": "stale:stop_hit",
                          "subject_type": "recommendation",
                          "subject_id": 7, "event_id": 15,
                          "action": "stop_hit"}],
            generation=grant_a.generation)
    session.rollback()
    session.close()
    assert result_actions(db, BTC) == ["evaluated"]

    # -- boot resume: pending interval once, committed never again --
    harness2 = EngineHarness()
    report = BootProgressResumer(db.factory, harness2).resume_scope(
        BTC, generation=grant_b.generation)
    assert harness2.calls == [("BTCUSDT", 11, 20)]
    assert report.evaluated_intervals == ((11, 20),)
    assert not [b for b in report.blockers
                if b.startswith(("gap:", "not_verified_ready",
                                 "verified_ready_not_persisted",
                                 "resume_failed"))]
    assert result_actions(db, BTC) == ["evaluated", "stop_hit"]

    harness3 = EngineHarness()
    report2 = BootProgressResumer(db.factory, harness3).resume_scope(
        BTC, generation=grant_b.generation)
    assert harness3.calls == []
    assert report2.evaluated_intervals == ()
    assert result_actions(db, BTC) == ["evaluated", "stop_hit"], \
        "second boot must not duplicate the financial result"

    session = db.factory()
    marker = store.get(session, BTC)
    assert marker.last_evaluated_agg_id == 20
    deposits = session.query(EvaluationIntervalDeposit).filter_by(
        venue=BTC.venue, market=BTC.market, symbol=BTC.symbol).count()
    assert deposits == 2
    session.close()
    snap = snapshot(db, BTC)
    for point in (ProgressPoint.RECEIVED, ProgressPoint.PERSISTED,
                  ProgressPoint.EVALUATED,
                  ProgressPoint.FINANCIALLY_COMMITTED):
        assert snap.bound(point) == 20, point
    assert snap.violations == ()

    # -- healthy symbol resumes independently -----------------------
    harness_eth = EngineHarness(stop="40", target="60")
    report_eth = BootProgressResumer(
        db.factory, harness_eth).resume_scope(
            ETH, generation=grant_eth.generation)
    assert harness_eth.calls == [("ETHUSDT", 1, 5)]
    assert report_eth.evaluated_intervals == ((1, 5),)
    assert result_actions(db, ETH) == ["evaluated"]
    assert result_actions(db, BTC) == ["evaluated", "stop_hit"]


def test_ownership_transfer_evacuation_and_stale_write(db):
    leases = WorkerLeaseStore()
    store = EvaluationCheckpointStore()
    session = db.factory()
    grant_a = leases.acquire(session, BTC, "worker-a",
                             assignment_epoch=1)
    session.commit()
    # A live owner cannot be stolen from; the loser bumps nothing.
    with pytest.raises(LeaseHeldError):
        leases.acquire(session, BTC, "worker-b", assignment_epoch=1)
    session.rollback()
    assert store.get(session, BTC).generation == grant_a.generation
    # Orderly transfer: evacuate at the committed marker, then the
    # next owner acquires with a strictly higher generation.
    leases.begin_evacuation(session, BTC, "worker-a",
                            grant_a.generation, drain_until_agg_id=None)
    leases.complete_evacuation(session, BTC, "worker-a",
                               grant_a.generation)
    session.commit()
    grant_b = leases.acquire(session, BTC, "worker-b",
                             assignment_epoch=2)
    session.commit()
    assert grant_b.generation > grant_a.generation
    with pytest.raises(StaleLeaseError):
        leases.verify_fencing(session, BTC, "worker-a",
                              grant_a.generation)
    session.rollback()
    with pytest.raises(StaleGenerationError):
        stage_result_rows(
            session, BTC, agg_start=1, agg_end=1,
            transitions=[{"transition_key": "stale:target_hit",
                          "subject_type": "recommendation",
                          "subject_id": 7, "event_id": 1,
                          "action": "target_hit"}],
            generation=grant_a.generation)
    session.rollback()
    assert result_actions(db, BTC) == []
    session.close()


def test_partition_crash_isolates_failing_symbol():
    class FlakySink(asyncio.Queue):
        def __init__(self):
            super().__init__()
            self.fail_symbols = set()

        async def put(self, item):
            if isinstance(item, dict) \
                    and item.get("symbol") in self.fail_symbols:
                raise RuntimeError("sink boom")
            await super().put(item)

    async def scenario():
        sink = FlakySink()
        resyncs = []
        sup = PathPartitionSupervisor(
            sink, restart_backoff_seconds=0.01,
            resync_requester=lambda k, a: resyncs.append(
                (str(k), a)) or True)
        payload = lambda s, i: {"symbol": s, "market": "Futures",
                                "price": 100.0, "agg_id": i}
        sink.put_nowait(payload("SOLUSDT", 0))
        sink._maxsize = 1  # congest: payloads queue per partition
        assert sup.offer(payload("BTCUSDT", 1)) == "queued"
        assert sup.offer(payload("BTCUSDT", 2)) == "queued"
        assert sup.offer(payload("ETHUSDT", 1)) == "queued"
        sink.fail_symbols.add("BTCUSDT")
        sink._maxsize = 0  # router drains; BTC forwarder crashes
        first = await asyncio.wait_for(sink.get(), 2)
        sink.task_done()
        second = await asyncio.wait_for(sink.get(), 2)
        sink.task_done()
        assert {first["symbol"], second["symbol"]} == \
            {"SOLUSDT", "ETHUSDT"}, \
            "healthy symbol must deliver while BTC crashes"
        report = sup.report()["paths"]["binance:Futures:BTCUSDT"]
        assert report["crashes"] >= 1 and report["degraded"] is True
        assert resyncs and resyncs[0][1] == 1
        sink.fail_symbols.clear()
        healed = await asyncio.wait_for(sink.get(), 2)
        sink.task_done()
        assert (healed["symbol"], healed["agg_id"]) == ("BTCUSDT", 2)
        sup.stop()

    asyncio.run(scenario())


# =====================================================================
# Gap + selective recovery in true order
# =====================================================================

T0 = 1_700_000_000_000
MIN = 60_000


def _candle(symbol, start, o, h, l, c):
    return Candle("binance", "futures", symbol, start, start + MIN,
                  Decimal(o), Decimal(h), Decimal(l), Decimal(c),
                  Decimal("10"), True, "TRADE")


def _snapshot(stop="90", target="110"):
    return RecommendationSnapshot(
        "r1", PathKind.SCALAR,
        (Influencer(IK.TARGET, "r1", Decimal(target)),
         Influencer(IK.STOP, "r1", Decimal(stop))),
        start_state_proven=True,
        conditions_versioned_throughout=True,
        external_events_resolved=True)


def test_gap_selective_recovery_true_order_and_isolation(db):
    session = db.factory()
    repo = MarketGapRepository(session)
    service = SelectiveRecoveryService(repo)

    # BTC gap: the candle touched BOTH target and stop, so candle
    # proof cannot order them; agg evidence is required.  In true
    # agg order the stop (90) is crossed at agg 108, before the
    # target print at agg 109 -- the written stop governs.
    gap = MarketGap("binance", "futures", "BTCUSDT", GapCause.ID_JUMP,
                    start_agg_id=100, end_agg_id_exclusive=110,
                    start_time_ms=T0, end_time_ms_exclusive=T0 + MIN,
                    state=GapState.OPEN)
    plan = service.plan(
        gap, [_candle("BTCUSDT", T0, "100", "111", "89", "100")],
        [_snapshot()])
    assert plan.needs_agg
    repo.save(gap, plan)
    session.commit()
    assert gap.gap_id is not None

    prices = [100, 102, 105, 108, 104, 99, 95, 92, "89.5", 111]
    prints = [AggPrint(100 + i, Decimal(str(p)), T0 + i * 1000)
              for i, p in enumerate(prices)]
    # Transport delivers scrambled; capture is not evaluation.
    captured = service.capture(
        [(gap, plan)], lambda task, g: list(reversed(prints)),
        now_ms=T0)
    assert gap.state is GapState.CAPTURED_UNVERIFIED
    with pytest.raises(RecoveryError):
        service.evaluate(gap, plan, captured[id(gap)],
                         lambda *a: "invented")
    # Unproven id range: verification refuses, nothing evaluates.
    assert not service.verify(gap, plan, captured[id(gap)], now_ms=T0)
    assert gap.state is GapState.CAPTURING
    gap.transition(GapState.CAPTURED_UNVERIFIED)
    ranges = {(T0, T0 + MIN): (100, 110, 99, 110)}
    # Scrambled transport order is refused by name, never sorted
    # into a proof silently: re-capture in true agg order.
    assert not service.verify(gap, plan, captured[id(gap)],
                              expected_agg_ranges=ranges, now_ms=T0)
    assert "ids_out_of_order" in (gap.held_reason or "")
    assert gap.state is GapState.CAPTURING
    captured = service.capture([(gap, plan)],
                               lambda task, g: list(prints), now_ms=T0)
    assert gap.state is GapState.CAPTURED_UNVERIFIED
    assert service.verify(gap, plan, captured[id(gap)],
                          expected_agg_ranges=ranges, now_ms=T0)
    assert gap.state is GapState.VERIFIED_READY
    session.commit()
    evidence_kinds = {(r.kind, r.verified) for r in
                      session.query(MarketGapEvidenceRow).all()}
    assert ("proof_plan", True) in evidence_kinds
    assert ("agg", True) in evidence_kinds

    # Held disposition: named, still VERIFIED_READY, nothing invented.
    assert service.evaluate(gap, plan, captured[id(gap)],
                            lambda *a: None, now_ms=T0) is None
    assert gap.state is GapState.VERIFIED_READY
    assert gap.held_reason == "evaluation_held_no_disposition"

    # Healthy symbol closes no-effect while BTC is held: isolation.
    eth_gap = MarketGap("binance", "futures", "ETHUSDT",
                        GapCause.ID_JUMP, start_agg_id=200,
                        end_agg_id_exclusive=210, start_time_ms=T0,
                        end_time_ms_exclusive=T0 + MIN,
                        state=GapState.OPEN)
    eth_plan = service.plan(
        eth_gap, [_candle("ETHUSDT", T0, "50", "51", "49", "50.5")],
        [_snapshot(stop="40", target="60")])
    repo.save(eth_gap, eth_plan)
    session.commit()
    eth_captured = service.capture(
        [(eth_gap, eth_plan)], lambda task, g: [], now_ms=T0)
    assert service.verify(eth_gap, eth_plan, eth_captured[id(eth_gap)],
                          now_ms=T0)
    engine_calls = []
    out = service.evaluate(
        eth_gap, eth_plan, eth_captured[id(eth_gap)],
        lambda *a: engine_calls.append(1), now_ms=T0)
    assert out == "no_effect_proven" and not engine_calls
    assert eth_gap.state is GapState.CLOSED_NO_EFFECT
    assert gap.state is GapState.VERIFIED_READY
    session.commit()

    # True-order evaluation: first crossing in agg order is the stop.
    seen = []

    def engine(g, p, evidence):
        ordered = sorted(
            (pr for item in evidence for pr in item.prints),
            key=lambda pr: pr.agg_id)
        seen.extend(pr.agg_id for pr in ordered)
        for pr in ordered:
            if pr.price <= Decimal("90"):
                return "stop_close_proven"
            if pr.price >= Decimal("110"):
                return "target_close_proven"
        return None

    out = service.evaluate(gap, plan, captured[id(gap)], engine,
                           now_ms=T0)
    assert seen == list(range(100, 110))
    assert out == "stop_close_proven"
    assert gap.state is GapState.CLOSED_PROVEN
    session.commit()
    session.close()

    # Persisted truth survives a restart; closed gaps do not reopen.
    db.reopen()
    session = db.factory()
    repo2 = MarketGapRepository(session)
    loaded = repo2.get(gap.gap_id)
    assert loaded.state is GapState.CLOSED_PROVEN
    assert loaded.disposition == "stop_close_proven"
    assert repo2.open_gaps(T0) == []
    session.close()
