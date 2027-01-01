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
  stays auditable.  Reachability alone is NOT enough for the
  resumer (reviewer blocker 20241): ``resume_scope`` defaults
  ``generation=None`` and then acquires the checkpoint generation
  directly, bypassing lease ownership, and ``resume_all`` as
  merged forwards no generation at all.  The resumer gate
  therefore also proves, by flow-sensitive dataflow over every
  reachable production call site, that the caller passes
  ``generation=`` derived from the ``LeaseGrant`` returned by
  ``WorkerLeaseStore.acquire`` for the same scope key -- omitted,
  ``None``, constant, checkpoint-acquired, decoy-acquire and
  wrong-scope generations all fail, as does any reachable
  ``resume_all`` call whose definition does not forward an
  acquired generation.  ``resume_all`` reachability is no longer
  required: requiring it would force the unsafe convenience loop;
  a per-scope ``resume_scope`` loop carrying the acquired
  generation is the stronger wiring, and a forwarding
  ``resume_all`` is accepted only with the same proof.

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

def _module_name(path: Path, src: Path = SRC) -> str:
    rel = path.relative_to(src).with_suffix("")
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

    def __init__(self, src: Path = SRC):
        self.src = src
        self.defs = {}          # (module, qualname) -> node
        self.classes = set()    # (module, qualname)
        self.bases = {}         # (module, qualname) -> [class keys]
        self.module_imports = {}  # module -> {alias: (module, name|None)}
        self.trees = {}
        self.paths = {}         # module -> source path
        self._self_attr_cache = {}
        self._edge_cache = {}
        self._context_cache = {}
        for path in sorted(src.rglob("*.py")):
            module = _module_name(path, src)
            tree = ast.parse(path.read_text(encoding="utf-8"))
            self.trees[module] = tree
            self.paths[module] = path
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
            # Class-level annotation: ``_resumer: BootProgressResumer``
            if isinstance(item, ast.AnnAssign) and isinstance(
                    item.target, ast.Name):
                key = self._resolve_class(module, item.annotation, {})
                if key:
                    types[item.target.id] = key
                continue
            if not isinstance(item, (ast.FunctionDef,
                                     ast.AsyncFunctionDef)):
                continue
            nodes = list(self._walk_pruned(item))
            local = self._import_map(module, nodes)
            param_types = {}
            for arg in (list(item.args.posonlyargs)
                        + list(item.args.args)
                        + list(item.args.kwonlyargs)):
                if arg.annotation is not None:
                    key = self._resolve_class(module, arg.annotation,
                                              local)
                    if key:
                        param_types[arg.arg] = key
            for sub in nodes:
                target = None
                value = None
                annotation = None
                if isinstance(sub, ast.Assign) \
                        and len(sub.targets) == 1:
                    target, value = sub.targets[0], sub.value
                elif isinstance(sub, ast.AnnAssign):
                    target, value = sub.target, sub.value
                    annotation = sub.annotation
                if isinstance(target, ast.Attribute) and isinstance(
                        target.value, ast.Name) \
                        and target.value.id == "self":
                    key = None
                    if annotation is not None:
                        key = self._resolve_class(module, annotation,
                                                  local)
                    if key is None and value is not None:
                        key = self._constructed(module, value, local)
                    if key is None and isinstance(value, ast.Name):
                        key = param_types.get(value.id)
                    if key:
                        types[target.attr] = key
        self._self_attr_cache[class_key] = types
        return types

    def _enclosing_class(self, module, qual):
        parts = qual.split(".")
        for i in range(len(parts) - 1, 0, -1):
            cand = ".".join(parts[:i])
            if (module, cand) in self.classes:
                return (module, cand)
        return None

    def _return_class(self, module, expr, local_imports):
        """Call to a src function annotated to return a class."""
        if not isinstance(expr, ast.Call):
            return None
        target = self._call_target(module, "", expr, local_imports,
                                   {}, {}, None)
        if target is None or target not in self.defs:
            return None
        node = self.defs[target]
        returns = getattr(node, "returns", None)
        if returns is None:
            return None
        return self._resolve_class(target[0], returns, {})

    def _context(self, module, qual):
        """Receiver-typing context for one definition: imports,
        local/param variable types, self.<attr> types, enclosing
        class.  Shared by reachability edges and the generation
        dataflow so both resolve receivers identically."""
        if (module, qual) in self._context_cache:
            return self._context_cache[(module, qual)]
        node = self.defs[(module, qual)]
        nodes = list(self._walk_pruned(node))
        local_imports = self._import_map(module, nodes)
        imports = {**self.module_imports.get(module, {}),
                   **local_imports}
        enclosing_class = self._enclosing_class(module, qual)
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
                                        local_imports) \
                    or self._return_class(module, sub.value,
                                          local_imports)
                if key:
                    var_types[sub.targets[0].id] = key
                elif isinstance(sub.value, ast.Name) \
                        and sub.value.id in var_types:
                    var_types[sub.targets[0].id] = \
                        var_types[sub.value.id]
                elif isinstance(sub.value, ast.Attribute) \
                        and isinstance(sub.value.value, ast.Name) \
                        and sub.value.value.id == "self" \
                        and sub.value.attr in self_attr_types:
                    var_types[sub.targets[0].id] = \
                        self_attr_types[sub.value.attr]
            elif isinstance(sub, ast.AnnAssign) and isinstance(
                    sub.target, ast.Name) and sub.annotation is not None:
                key = self._resolve_class(module, sub.annotation,
                                          local_imports)
                if key:
                    var_types[sub.target.id] = key
        ctx = {
            "node": node, "nodes": nodes,
            "local_imports": local_imports, "imports": imports,
            "var_types": var_types,
            "self_attr_types": self_attr_types,
            "enclosing_class": enclosing_class,
        }
        self._context_cache[(module, qual)] = ctx
        return ctx

    def _edges(self, module, qual):
        if (module, qual) in self._edge_cache:
            return self._edge_cache[(module, qual)]
        ctx = self._context(module, qual)
        nodes = ctx["nodes"]
        local_imports = ctx["local_imports"]
        imports = ctx["imports"]
        var_types = ctx["var_types"]
        self_attr_types = ctx["self_attr_types"]
        enclosing_class = ctx["enclosing_class"]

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

    @staticmethod
    def _receiver_name(receiver):
        """Explicit name a receiver carries, if any: variable,
        attribute chain tail, ``services["lease_store"]`` key, or
        factory call name ``get_lease_store()``."""
        if isinstance(receiver, ast.Name):
            return receiver.id
        if isinstance(receiver, ast.Attribute):
            return receiver.attr
        if isinstance(receiver, ast.Subscript) and isinstance(
                receiver.slice, ast.Constant) \
                and isinstance(receiver.slice.value, str):
            return receiver.slice.value
        if isinstance(receiver, ast.Call):
            if isinstance(receiver.func, ast.Name):
                return receiver.func.id
            if isinstance(receiver.func, ast.Attribute):
                return receiver.func.attr
        return None

    def _attribute_target_strength(
            self, module, node, local_imports, imports, var_types,
            self_attr_types, enclosing_class):
        """(target, strength): strength is ``class`` (unbound),
        ``typed`` (construction/annotation/self), ``named``
        (explicitly named receiver) or ``distinctive`` (method
        name alone on an untyped receiver).  The generation gate
        accepts a positive proof only from class/typed/named;
        distinctive resolution exists so an unproven resume call
        on any receiver is still caught as a violation."""
        method = node.attr
        receiver = node.value
        # ClassName.method / module.ClassName.method
        key = self._resolve_class(module, receiver, local_imports)
        if key:
            hit = self._method(key, method)
            return (hit, "class") if hit else (None, None)
        # ClassName(...).method
        key = self._constructed(module, receiver, local_imports)
        if key:
            hit = self._method(key, method)
            return (hit, "typed") if hit else (None, None)
        # super().method
        if isinstance(receiver, ast.Call) and isinstance(
                receiver.func, ast.Name) and receiver.func.id == "super" \
                and enclosing_class is not None:
            for base in self.bases.get(enclosing_class, []):
                hit = self._method(base, method)
                if hit:
                    return hit, "typed"
            return None, None
        # self.method
        if isinstance(receiver, ast.Name) and receiver.id == "self" \
                and enclosing_class is not None:
            hit = self._method(enclosing_class, method)
            return (hit, "typed") if hit else (None, None)
        # self.attr.method with a typed attribute
        if isinstance(receiver, ast.Attribute) and isinstance(
                receiver.value, ast.Name) \
                and receiver.value.id == "self" \
                and receiver.attr in self_attr_types:
            hit = self._method(self_attr_types[receiver.attr], method)
            return (hit, "typed") if hit else (None, None)
        # var.method with a typed variable: a different class's
        # method is that class's, never the distinctive fallback.
        if isinstance(receiver, ast.Name) \
                and receiver.id in var_types:
            hit = self._method(var_types[receiver.id], method)
            return (hit, "typed") if hit else (None, None)
        # Explicitly named receiver, any shape.
        name = self._receiver_name(receiver)
        if name:
            key = self._named_receiver_class(name, method)
            if key:
                hit = self._method(key, method)
                return (hit, "named") if hit else (None, None)
        # distinctive method on any receiver
        class_name = self._DISTINCTIVE.get(method)
        if class_name:
            cands = self._class_by_name.get(class_name, [])
            if len(cands) == 1:
                hit = self._method(cands[0], method)
                return (hit, "distinctive") if hit else (None, None)
        return None, None

    def _attribute_target(self, module, node, local_imports, imports,
                          var_types, self_attr_types, enclosing_class):
        return self._attribute_target_strength(
            module, node, local_imports, imports, var_types,
            self_attr_types, enclosing_class)[0]

    def _call_target(self, module, qual, call, local_imports,
                     var_types, self_attr_types, enclosing_class):
        """Direct call -> definition key it invokes, or None.
        Construction resolves to ``__init__`` when defined."""
        func = call.func
        if isinstance(func, ast.Attribute):
            target, _strength = self._attribute_target_strength(
                module, func, local_imports, {}, var_types,
                self_attr_types, enclosing_class)
            return target
        if isinstance(func, ast.Name):
            imports = {**self.module_imports.get(module, {}),
                       **local_imports}
            hit = imports.get(func.id)
            if hit and hit[1]:
                if (hit[0], hit[1]) in self.classes:
                    return self._method((hit[0], hit[1]), "__init__") \
                        or (hit[0], hit[1])
                if (hit[0], hit[1]) in self.defs:
                    return (hit[0], hit[1])
                return None
            if (module, func.id) in self.classes:
                return self._method((module, func.id), "__init__") \
                    or (module, func.id)
            if (module, func.id) in self.defs:
                return (module, func.id)
            nested = f"{qual}.{func.id}" if qual else func.id
            if (module, nested) in self.defs:
                return (module, nested)
            # Method of the enclosing class called bare is not
            # valid Python; a closure variable is handled by the
            # dataflow alias environment, not here.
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


# =====================================================================
# Resumer generation gate: flow-sensitive dataflow proving the
# production caller passes an acquired lease generation
# =====================================================================
#
# Provenance tuple: (kind, key_sig, origin_sig, requirement)
#   kind: grant | gen | grant_map | gen_map | grant_list |
#         gen_list | empty_map | empty_list | param |
#         param_subscript
#   key_sig: structural signature of the scope key the grant /
#         generation was acquired for (versioned names, so a
#         reassigned key variable never matches its old value)
#   origin_sig: signature of the grant expression a generation
#         was read from, so ``resume_scope(grant.key,
#         generation=grant.generation)`` matches by construction
#   requirement: None, or ("param", func, name, req_kind), or
#         ("call_arg", call_id, name, req_kind, expected_sig), or
#         ("all", (requirement, ...)) -- a caller obligation that
#         must itself be proven at every reachable call site.
# Anything not proven by these rules is unproven: the gate fails
# closed and names the call site, so wiring must keep the
# generation traceable to ``WorkerLeaseStore.acquire``.

_RESUMER_MODULE = "capitalguard.application.services.progress_resumer"
_RESUME_SCOPE = (_RESUMER_MODULE, "BootProgressResumer.resume_scope")
_RESUME_ALL = (_RESUMER_MODULE, "BootProgressResumer.resume_all")
_LEASE_ACQUIRE = (
    "capitalguard.application.services.worker_lease",
    "WorkerLeaseStore.acquire")


def _prov(kind, key_sig=None, origin_sig=None, requirement=None):
    return (kind, key_sig, origin_sig, requirement)


def _new_env():
    return {"prov": {}, "ver": {}, "alias": {}, "self_prov": {},
            "self_ver": {}, "self_alias": {}, "method_alias": {},
            "var_type": {}, "self_type": {}, "committed": {}}


def _copy_env(env):
    return {name: dict(values) for name, values in env.items()}


def _merge_envs(envs):
    """Intersection merge: a provenance survives only if every
    falling-through path agrees on it exactly."""
    if not envs:
        return _new_env()
    merged = _new_env()
    for section in merged:
        keys = set()
        for env in envs:
            keys.update(env[section])
        for key in keys:
            values = [env[section].get(key) for env in envs]
            if section in ("ver", "self_ver"):
                merged[section][key] = max(
                    value or 0 for value in values)
            elif section in ("prov", "self_prov") and all(
                    value is not None for value in values) and all(
                    value[0] == values[0][0]
                    and value[1] == values[0][1]
                    and value[3] == values[0][3]
                    for value in values) and values[0][0] == "grant":
                # Both paths acquired a grant for the same scope
                # (different call sites): keep the proof, drop
                # the call-site origin.
                merged[section][key] = _prov(
                    "grant", values[0][1], None, values[0][3])
            elif section in ("var_type", "self_type") and not all(
                    value == values[0] for value in values):
                if any(value is not None for value in values):
                    # One path may hold a different class: the
                    # explicit name no longer proves the receiver.
                    merged[section][key] = ("unknown",)
            elif all(value == values[0] for value in values) \
                    and values[0] is not None:
                merged[section][key] = values[0]
    return merged


class _GenerationGate:
    def __init__(self, graph, reachable, roots):
        self.graph = graph
        self.reachable = set(reachable)
        self.roots = set(roots)
        self.external = set(roots)   # invoked by framework/unknown
        self.analyzed = set()
        self.analyzing = set()
        self.return_provs = {}
        self.call_records = {}       # id(call node) -> record
        self.records_by_target = {}
        self.verdicts = []           # resume call verdicts
        self.escape_violations = []
        self.unresolved_calls = []
        self._text_cache = {}
        self._self_seed_cache = {}
        self._global_type_cache = {}
        self._self_type_cache = {}
        self._reverse = {}
        for func in self.reachable:
            for target in graph._edge_cache.get(func, ()):
                self._reverse.setdefault(target, set()).add(func)

    # -- discovery --------------------------------------------------
    def _module_text(self, module):
        if module not in self._text_cache:
            path = self.graph.paths.get(module)
            self._text_cache[module] = path.read_text(
                encoding="utf-8") if path else ""
        return self._text_cache[module]

    def _defs_in_module(self, module):
        return [key for key in self.graph.defs if key[0] == module]

    def _contains_resume_ref(self, func):
        node = self.graph.defs[func]
        for sub in self.graph._walk_pruned(node):
            if isinstance(sub, ast.Attribute) and sub.attr in (
                    "resume_scope", "resume_all"):
                return True
            if isinstance(sub, ast.Constant) and sub.value in (
                    "resume_scope", "resume_all"):
                return True
        return False

    def _candidates(self):
        candidates = set()
        for target in (_RESUME_SCOPE, _RESUME_ALL):
            candidates.update(self._reverse.get(target, ()))
        for module in list(self.graph.trees):
            text = self._module_text(module)
            if "resume_scope" not in text \
                    and "resume_all" not in text:
                continue
            for func in self._defs_in_module(module):
                if func in self.reachable \
                        and self._contains_resume_ref(func):
                    candidates.add(func)
        return sorted(
            func for func in candidates
            if func in self.reachable
            and func[0] != _RESUMER_MODULE
            and func in self.graph.defs)

    # -- seeds --------------------------------------------------------
    def _params(self, func):
        node = self.graph.defs[func]
        if not isinstance(node, (ast.FunctionDef,
                                 ast.AsyncFunctionDef)):
            return [], {}
        args = node.args
        ordered = [arg.arg for arg in
                   list(args.posonlyargs) + list(args.args)]
        defaults = {}
        if args.defaults:
            for name, default in zip(
                    ordered[len(ordered) - len(args.defaults):],
                    args.defaults):
                defaults[name] = default
        for arg, default in zip(args.kwonlyargs, args.kw_defaults):
            ordered.append(arg.arg)
            if default is not None:
                defaults[arg.arg] = default
        if args.vararg:
            ordered.append(args.vararg.arg)
        if args.kwarg:
            ordered.append(args.kwarg.arg)
        return ordered, defaults

    def _initial_env(self, func):
        env = _new_env()
        node = self.graph.defs[func]
        ctx = self.graph._context(*func)
        env["var_type"].update(self._global_types(func[0]))
        for name in self._params(func)[0]:
            env["prov"][name] = _prov(
                "param", requirement=("param", func, name, "any"))
            env["ver"][name] = 0
            if name in ctx["var_types"]:
                env["var_type"][name] = ctx["var_types"][name]
            else:
                env["var_type"].pop(name, None)
        enclosing_for_types = ctx["enclosing_class"]
        if enclosing_for_types is not None:
            env["self_type"].update(
                self._self_type_seed(enclosing_for_types))
        enclosing = ctx["enclosing_class"]
        if enclosing is not None and not (
                isinstance(node, (ast.FunctionDef,
                                  ast.AsyncFunctionDef))
                and node.name == "__init__"):
            for attr, prov in self._self_seed(enclosing).items():
                env["self_prov"][attr] = prov
        # Closure seed: a nested function may read a grant /
        # generation bound in its enclosing function before the
        # nested definition, provided no later assignment in the
        # enclosing function binds a different provenance.
        parts = func[1].split(".")
        if len(parts) > 1:
            parent = (func[0], ".".join(parts[:-1]))
            if parent in self.graph.defs and parent not in \
                    self.graph.classes and isinstance(
                        node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for name, prov in self._closure_seed(
                        parent, node.lineno).items():
                    if name not in env["prov"]:
                        env["prov"][name] = prov
                        env["ver"][name] = 0
        return env


    def _value_class(self, value, env, func, ctx):
        """Class key a value provably holds, ("unknown",) when a
        construction proves a different/unknown class, or None
        when the value carries no type proof either way."""
        graph = self.graph
        if value is None:
            return None
        constructed = graph._constructed(func[0], value,
                                         ctx["local_imports"])
        if constructed is not None:
            return constructed
        if isinstance(value, ast.Call):
            returned = graph._return_class(func[0], value,
                                           ctx["local_imports"])
            if returned is not None:
                return returned
            name = graph._receiver_name(value)
            named = self._named_value_class(name)
            return named
        if isinstance(value, ast.Name):
            return env["var_type"].get(value.id)
        if isinstance(value, ast.Attribute) and isinstance(
                value.value, ast.Name) and value.value.id == "self":
            return env["self_type"].get(value.attr)
        name = graph._receiver_name(value)
        return self._named_value_class(name)

    def _named_value_class(self, name):
        if not name:
            return None
        lowered = name.lower()
        for marker, class_name, _methods in \
                self.graph._NAMED_RECEIVERS:
            if marker in lowered:
                cands = self.graph._class_by_name.get(class_name, [])
                if len(cands) == 1:
                    return cands[0]
        return None

    def _global_types(self, module):
        """Module-level variable types in execution order: the
        last direct assignment wins, a conditional assignment
        poisons the name to unknown."""
        if module in self._global_type_cache:
            return self._global_type_cache[module]
        types = {}
        tree = self.graph.trees.get(module)
        ctx = {"local_imports": {}, "var_types": {},
               "self_attr_types": {}}
        env = _new_env()
        if tree is not None:
            for stmt in tree.body:
                targets = []
                value = None
                annotation = None
                if isinstance(stmt, ast.Assign):
                    targets, value = stmt.targets, stmt.value
                elif isinstance(stmt, ast.AnnAssign):
                    targets, value = [stmt.target], stmt.value
                    annotation = stmt.annotation
                elif isinstance(stmt, (ast.If, ast.Try)):
                    for sub in ast.walk(stmt):
                        if isinstance(sub, ast.Assign):
                            for target in sub.targets:
                                if isinstance(target, ast.Name):
                                    types[target.id] = ("unknown",)
                    continue
                for target in targets:
                    if not isinstance(target, ast.Name):
                        continue
                    key = None
                    if annotation is not None:
                        key = self.graph._resolve_class(
                            module, annotation, {})
                    if key is None and value is not None:
                        env["var_type"] = dict(types)
                        key = self._value_class(
                            value, env, (module, "<module>"), ctx)
                    if key is None:
                        types.pop(target.id, None)
                    else:
                        types[target.id] = key
        self._global_type_cache[module] = types
        return types

    def _self_type_seed(self, class_key):
        if class_key in self._self_type_cache:
            return self._self_type_cache[class_key]
        types = {}
        queue = [class_key]
        seen = set()
        while queue:
            current = queue.pop()
            if current in seen:
                continue
            seen.add(current)
            queue.extend(self.graph.bases.get(current, ()))
            init = self.graph._method(current, "__init__")
            if init is None:
                continue
            node = self.graph.defs[init]
            ctx = self.graph._context(*init)
            env = _new_env()
            for name in self._params(init)[0]:
                if name in ctx["var_types"]:
                    env["var_type"][name] = ctx["var_types"][name]
            for stmt in node.body:
                target = None
                value = None
                annotation = None
                if isinstance(stmt, ast.Assign) \
                        and len(stmt.targets) == 1:
                    target, value = stmt.targets[0], stmt.value
                elif isinstance(stmt, ast.AnnAssign):
                    target, value = stmt.target, stmt.value
                    annotation = stmt.annotation
                elif isinstance(stmt, (ast.If, ast.Try)):
                    for sub in ast.walk(stmt):
                        if isinstance(sub, ast.Assign):
                            for sub_target in sub.targets:
                                if isinstance(sub_target,
                                              ast.Attribute) \
                                        and isinstance(
                                            sub_target.value,
                                            ast.Name) \
                                        and sub_target.value.id \
                                        == "self":
                                    types[sub_target.attr] = \
                                        ("unknown",)
                    continue
                if isinstance(target, ast.Attribute) and isinstance(
                        target.value, ast.Name) \
                        and target.value.id == "self":
                    key = None
                    if annotation is not None:
                        key = self.graph._resolve_class(
                            init[0], annotation,
                            ctx["local_imports"])
                    if key is None and value is not None:
                        key = self._value_class(value, env, init, ctx)
                    if key is None:
                        types.pop(target.attr, None)
                    else:
                        types[target.attr] = key
                elif isinstance(target, ast.Name) and value is not None:
                    key = self._value_class(value, env, init, ctx)
                    if key is None:
                        env["var_type"].pop(target.id, None)
                    else:
                        env["var_type"][target.id] = key
        # Class-level annotations fill only unassigned attributes.
        for attr, key in self.graph._self_attr_types(
                class_key[0], class_key).items():
            types.setdefault(attr, key)
        self._self_type_cache[class_key] = types
        return types

    def _closure_seed(self, parent, before_line):
        ctx = self.graph._context(*parent)
        env = _new_env()
        for name in self._params(parent)[0]:
            env["prov"][name] = _prov(
                "param", requirement=("param", parent, name, "any"))
            env["ver"][name] = 0
        early = {}
        poisoned = set()
        node = self.graph.defs[parent]
        for sub in self.graph._walk_pruned(node):
            if isinstance(sub, ast.Assign) and len(sub.targets) == 1 \
                    and isinstance(sub.targets[0], ast.Name):
                name = sub.targets[0].id
                prov = self._prov_of(sub.value, env, parent, ctx)
                if sub.lineno < before_line:
                    if name in early and early[name] != prov:
                        poisoned.add(name)
                    early[name] = prov
                elif early.get(name) != prov:
                    poisoned.add(name)
        return {name: prov for name, prov in early.items()
                if prov is not None and name not in poisoned}

    def _self_seed(self, class_key):
        """self.<attr> provenance from unconditional __init__
        assignments (own and bases), all assignments agreeing.
        A key signature naming an __init__ parameter is rewritten
        to the self attribute that parameter was stored in, or
        dropped to unproven -- a parameter name in another method
        is a different value."""
        if class_key in self._self_seed_cache:
            return self._self_seed_cache[class_key]
        seed = {}
        poisoned = set()
        queue = [class_key]
        seen = set()
        while queue:
            current = queue.pop()
            if current in seen:
                continue
            seen.add(current)
            queue.extend(self.graph.bases.get(current, ()))
            init = self.graph._method(current, "__init__")
            if init is None or init[0] != current[0]:
                continue
            node = self.graph.defs[init]
            ctx = self.graph._context(*init)
            env = _new_env()
            for name in self._params(init)[0]:
                env["prov"][name] = _prov(
                    "param",
                    requirement=("param", init, name, "any"))
                env["ver"][name] = 0
            stored_param = {}
            for stmt in node.body:
                if isinstance(stmt, ast.Assign) \
                        and len(stmt.targets) == 1 \
                        and isinstance(stmt.targets[0], ast.Attribute) \
                        and isinstance(stmt.targets[0].value, ast.Name) \
                        and stmt.targets[0].value.id == "self" \
                        and isinstance(stmt.value, ast.Name):
                    stored_param[stmt.value.id] = stmt.targets[0].attr
            for stmt in node.body:
                target = None
                value = None
                if isinstance(stmt, ast.Assign) \
                        and len(stmt.targets) == 1:
                    target, value = stmt.targets[0], stmt.value
                elif isinstance(stmt, ast.AnnAssign) \
                        and stmt.value is not None:
                    target, value = stmt.target, stmt.value
                if not (isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id == "self"):
                    # Sequential unconditional assignments to locals
                    # still feed later self assignments.
                    if isinstance(stmt, ast.Assign) \
                            and len(stmt.targets) == 1 \
                            and isinstance(stmt.targets[0], ast.Name):
                        self._bind(stmt.targets[0], stmt.value,
                                   self._prov_of(stmt.value, env,
                                                 init, ctx),
                                   env, init, ctx)
                    continue
                prov = self._prov_of(value, env, init, ctx)
                prov = self._rewrite_param_sig(prov, stored_param)
                if prov is None:
                    poisoned.add(target.attr)
                    seed.pop(target.attr, None)
                elif target.attr in seed and seed[target.attr] != prov:
                    poisoned.add(target.attr)
                    seed.pop(target.attr, None)
                elif target.attr not in poisoned:
                    seed[target.attr] = prov
                env["self_prov"][target.attr] = prov
        self._self_seed_cache[class_key] = seed
        return seed

    @staticmethod
    def _rewrite_param_sig(prov, stored_param):
        if prov is None:
            return None
        kind, key_sig, origin_sig, requirement = prov
        if requirement is not None:
            return None

        def rewrite(sig):
            if sig is None:
                return None
            for param, attr in stored_param.items():
                sig = sig.replace(f"name:{param}@0",
                                  f"self@0.{attr}@0")
            if "name:" in sig and "@0" in sig:
                # A bare parameter name survives only as a stored
                # self attribute, rewritten above; anything else
                # names a value from the __init__ frame.
                for token in sig.replace("(", " ").replace(
                        ")", " ").replace("[", " ").replace(
                        "]", " ").replace(",", " ").split():
                    if token.startswith("name:"):
                        return None
            return sig

        key_sig = rewrite(key_sig)
        origin_sig = rewrite(origin_sig)
        if kind in ("grant", "gen") and key_sig is None \
                and not (origin_sig and origin_sig.startswith("self@")):
            return _prov(kind, None, origin_sig)
        return _prov(kind, key_sig, origin_sig)

    # -- analysis entry ----------------------------------------------
    def analyze(self, func):
        if func in self.analyzed or func in self.analyzing:
            return
        if func not in self.graph.defs:
            return
        self.analyzing.add(func)
        node = self.graph.defs[func]
        ctx = self.graph._context(*func)
        env = self._initial_env(func)
        returns = []
        body = node.body if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef,
                   ast.ClassDef)) else []
        self._walk_stmts(body, env, func, ctx, returns)
        if not self._definitely_returns(body):
            returns.append(None)
        self.return_provs[func] = returns
        self.analyzing.discard(func)
        self.analyzed.add(func)

    @staticmethod
    def _definitely_returns(stmts):
        if not stmts:
            return False
        last = stmts[-1]
        if isinstance(last, (ast.Return, ast.Raise)):
            return True
        if isinstance(last, ast.If):
            return bool(last.orelse) \
                and _GenerationGate._definitely_returns(last.body) \
                and _GenerationGate._definitely_returns(last.orelse)
        return False

    def _return_prov(self, func):
        if func in self.analyzing:
            return None
        self.analyze(func)
        returns = self.return_provs.get(func) or [None]
        first = returns[0]
        if first is None or any(prov != first for prov in returns):
            return None
        return first

    # -- statement flow ------------------------------------------------
    def _walk_stmts(self, stmts, env, func, ctx, returns):
        falls = True
        for stmt in stmts:
            if not falls:
                break
            falls = self._walk_stmt(stmt, env, func, ctx, returns)
        return falls

    def _walk_stmt(self, stmt, env, func, ctx, returns):
        if isinstance(stmt, ast.Expr):
            self._scan_expr(stmt.value, env, func, ctx)
        elif isinstance(stmt, ast.Assign):
            self._scan_expr(stmt.value, env, func, ctx,
                            role="alias_rhs"
                            if len(stmt.targets) == 1 and isinstance(
                                stmt.targets[0], ast.Name) else "value")
            prov = self._prov_of(stmt.value, env, func, ctx)
            for target in stmt.targets:
                self._scan_target(target, env, func, ctx)
                self._bind(target, stmt.value, prov, env, func, ctx)
        elif isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                self._scan_expr(
                    stmt.value, env, func, ctx,
                    role="alias_rhs" if isinstance(
                        stmt.target, ast.Name) else "value")
                prov = self._prov_of(stmt.value, env, func, ctx)
                self._scan_target(stmt.target, env, func, ctx)
                self._bind(stmt.target, stmt.value, prov, env,
                           func, ctx, annotation=stmt.annotation)
        elif isinstance(stmt, ast.AugAssign):
            self._scan_expr(stmt.value, env, func, ctx)
            self._scan_target(stmt.target, env, func, ctx)
            self._bind(stmt.target, stmt.value, None, env, func, ctx)
        elif isinstance(stmt, ast.Delete):
            for target in stmt.targets:
                self._scan_target(target, env, func, ctx)
                self._bind(target, None, None, env, func, ctx)
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for alias in stmt.names:
                name = alias.asname or alias.name.split(".")[0]
                env["prov"][name] = None
                env["ver"][name] = env["ver"].get(name, 0) + 1
                env["alias"].pop(name, None)
                env["method_alias"].pop(name, None)
        elif isinstance(stmt, (ast.FunctionDef,
                               ast.AsyncFunctionDef)):
            for decorator in stmt.decorator_list:
                self._scan_expr(decorator, env, func, ctx)
            for default in list(stmt.args.defaults) + [
                    d for d in stmt.args.kw_defaults if d is not None]:
                self._scan_expr(default, env, func, ctx)
            nested = (func[0], f"{func[1]}.{stmt.name}")
            env["prov"][stmt.name] = None
            env["ver"][stmt.name] = env["ver"].get(stmt.name, 0) + 1
            env["alias"].pop(stmt.name, None)
            if nested in self.graph.defs:
                env["method_alias"][stmt.name] = (nested, "typed", 0)
            else:
                env["method_alias"].pop(stmt.name, None)
        elif isinstance(stmt, ast.ClassDef):
            for decorator in stmt.decorator_list:
                self._scan_expr(decorator, env, func, ctx)
            for base in stmt.bases:
                self._scan_expr(base, env, func, ctx)
            for keyword in stmt.keywords:
                self._scan_expr(keyword.value, env, func, ctx)
            env["prov"][stmt.name] = None
            env["ver"][stmt.name] = env["ver"].get(stmt.name, 0) + 1
            env["method_alias"].pop(stmt.name, None)
        elif isinstance(stmt, ast.Return):
            if stmt.value is not None:
                self._scan_expr(stmt.value, env, func, ctx)
                returns.append(
                    self._prov_of(stmt.value, env, func, ctx))
            else:
                returns.append(None)
            return False
        elif isinstance(stmt, ast.Raise):
            if stmt.exc is not None:
                self._scan_expr(stmt.exc, env, func, ctx)
            if stmt.cause is not None:
                self._scan_expr(stmt.cause, env, func, ctx)
            return False
        elif isinstance(stmt, (ast.Break, ast.Continue)):
            return False
        elif isinstance(stmt, ast.If):
            self._scan_expr(stmt.test, env, func, ctx)
            constant = None
            if isinstance(stmt.test, ast.Constant):
                constant = bool(stmt.test.value)
            elif isinstance(stmt.test, ast.Name) \
                    and stmt.test.id == "TYPE_CHECKING":
                constant = False
            if constant is not None:
                return self._walk_stmts(
                    stmt.body if constant else stmt.orelse,
                    env, func, ctx, returns)
            body_env = _copy_env(env)
            body_falls = self._walk_stmts(
                stmt.body, body_env, func, ctx, returns)
            else_env = _copy_env(env)
            else_falls = self._walk_stmts(
                stmt.orelse, else_env, func, ctx, returns)
            falling = [branch for branch, falls in
                       ((body_env, body_falls),
                        (else_env, else_falls)) if falls]
            if not falling:
                return False
            env.clear()
            env.update(_merge_envs(falling))
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            self._scan_expr(stmt.iter, env, func, ctx)
            pre = _copy_env(env)
            body_end = None
            for _pass in range(2):
                body_env = _copy_env(
                    pre if _pass == 0 else _merge_envs(
                        [pre, body_end]))
                self._bind_iter(stmt.target, stmt.iter, body_env,
                                func, ctx)
                self._walk_stmts(stmt.body, body_env, func, ctx,
                                 returns)
                body_end = body_env
            env.clear()
            env.update(_merge_envs([pre, body_end]))
            return self._walk_stmts(stmt.orelse, env, func, ctx,
                                    returns)
        elif isinstance(stmt, ast.While):
            if isinstance(stmt.test, ast.Constant) \
                    and not stmt.test.value:
                return self._walk_stmts(stmt.orelse, env, func, ctx,
                                        returns)
            pre = _copy_env(env)
            body_end = None
            for _pass in range(2):
                body_env = _copy_env(
                    pre if _pass == 0 else _merge_envs(
                        [pre, body_end]))
                self._scan_expr(stmt.test, body_env, func, ctx)
                self._walk_stmts(stmt.body, body_env, func, ctx,
                                 returns)
                body_end = body_env
            env.clear()
            env.update(_merge_envs([pre, body_end]))
            return self._walk_stmts(stmt.orelse, env, func, ctx,
                                    returns)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                self._scan_expr(item.context_expr, env, func, ctx)
                if item.optional_vars is not None:
                    self._bind(
                        item.optional_vars, item.context_expr,
                        self._prov_of(item.context_expr, env, func,
                                      ctx),
                        env, func, ctx)
            falls = self._walk_stmts(stmt.body, env, func, ctx,
                                     returns)
            for item in stmt.items:
                context = item.context_expr
                if isinstance(context, ast.Call) and isinstance(
                        context.func, ast.Attribute) \
                        and context.func.attr == "begin":
                    # session_factory.begin() / session.begin()
                    # commits on clean exit.
                    if isinstance(item.optional_vars, ast.Name):
                        session_sig = self._sig(
                            item.optional_vars, env, func, ctx)
                        env["committed"][session_sig] = True
                    continue
                if isinstance(item.optional_vars, ast.Name):
                    session_sig = self._sig(
                        item.optional_vars, env, func, ctx)
                    self._clear_session_provs(env, session_sig,
                                              committed_ok=True)
            return falls
        elif isinstance(stmt, ast.Try) or (
                hasattr(ast, "TryStar")
                and isinstance(stmt, ast.TryStar)):
            pre = _copy_env(env)
            body_env = _copy_env(env)
            body_falls = self._walk_stmts(
                stmt.body, body_env, func, ctx, returns)
            outcomes = []
            if body_falls:
                if stmt.orelse:
                    else_env = _copy_env(body_env)
                    if self._walk_stmts(stmt.orelse, else_env, func,
                                        ctx, returns):
                        outcomes.append(else_env)
                else:
                    outcomes.append(body_env)
            assigned_names = set()
            assigned_self = set()
            for sub in self.graph._walk_pruned(
                    ast.Module(body=stmt.body, type_ignores=[])):
                if isinstance(sub, ast.Assign):
                    for target in sub.targets:
                        if isinstance(target, ast.Name):
                            assigned_names.add(target.id)
                        elif isinstance(target, ast.Attribute) \
                                and isinstance(target.value, ast.Name) \
                                and target.value.id == "self":
                            assigned_self.add(target.attr)
            for handler in stmt.handlers:
                handler_env = _copy_env(pre)
                if handler.type is not None:
                    self._scan_expr(handler.type, handler_env, func,
                                    ctx)
                if handler.name:
                    handler_env["prov"][handler.name] = None
                    handler_env["ver"][handler.name] = \
                        handler_env["ver"].get(handler.name, 0) + 1
                if self._walk_stmts(handler.body, handler_env, func,
                                    ctx, returns):
                    # A swallowed failure must not resurrect the
                    # pre-try grant/generation for a name the try
                    # body was re-acquiring: the handler path
                    # keeps it only if the handler itself bound a
                    # proven value.
                    for name in assigned_names:
                        if handler_env["prov"].get(name) == \
                                pre["prov"].get(name):
                            handler_env["prov"][name] = None
                    for attr in assigned_self:
                        if handler_env["self_prov"].get(attr) == \
                                pre["self_prov"].get(attr):
                            handler_env["self_prov"][attr] = None
                    outcomes.append(handler_env)
            if stmt.finalbody:
                finally_env = _merge_envs([pre] + outcomes) \
                    if outcomes else _copy_env(pre)
                finally_falls = self._walk_stmts(
                    stmt.finalbody, finally_env, func, ctx, returns)
                if not finally_falls:
                    return False
                if outcomes:
                    # finally ran on every falling path; its
                    # mutations are the post-try state, but only
                    # provenances valid on all paths survive.
                    env.clear()
                    env.update(_merge_envs(
                        [finally_env] + outcomes))
                    return True
                env.clear()
                env.update(finally_env)
                return False
            if not outcomes:
                return False
            env.clear()
            env.update(_merge_envs(outcomes))
        elif isinstance(stmt, ast.Match):
            self._scan_expr(stmt.subject, env, func, ctx)
            pre = _copy_env(env)
            outcomes = []
            has_wildcard = False
            for case in stmt.cases:
                case_env = _copy_env(pre)
                for pattern_node in ast.walk(case.pattern):
                    if isinstance(pattern_node, ast.MatchValue):
                        self._scan_expr(pattern_node.value, case_env,
                                        func, ctx)
                    elif isinstance(pattern_node, ast.MatchClass):
                        self._scan_expr(pattern_node.cls, case_env,
                                        func, ctx)
                for name in self._pattern_names(case.pattern):
                    case_env["prov"][name] = None
                    case_env["ver"][name] = \
                        case_env["ver"].get(name, 0) + 1
                    case_env["method_alias"].pop(name, None)
                if isinstance(case.pattern, ast.MatchAs) \
                        and case.pattern.pattern is None:
                    has_wildcard = True
                if case.guard is not None:
                    self._scan_expr(case.guard, case_env, func, ctx)
                if self._walk_stmts(case.body, case_env, func, ctx,
                                    returns):
                    outcomes.append(case_env)
            if not has_wildcard:
                outcomes.append(pre)
            if not outcomes:
                return False
            env.clear()
            env.update(_merge_envs(outcomes))
        elif isinstance(stmt, ast.Assert):
            self._scan_expr(stmt.test, env, func, ctx)
            if stmt.msg is not None:
                self._scan_expr(stmt.msg, env, func, ctx)
        elif isinstance(stmt, (ast.Global, ast.Nonlocal)):
            for name in stmt.names:
                if isinstance(stmt, ast.Global):
                    env["prov"][name] = None
                    env["method_alias"].pop(name, None)
        elif isinstance(stmt, ast.Pass):
            pass
        else:
            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, ast.expr):
                    self._scan_expr(child, env, func, ctx)
                elif isinstance(child, ast.stmt):
                    if not self._walk_stmt(child, env, func, ctx,
                                           returns):
                        return False
        return True

    @staticmethod
    def _pattern_names(pattern):
        names = []
        for node in ast.walk(pattern):
            if isinstance(node, ast.MatchAs) and node.name:
                names.append(node.name)
            elif isinstance(node, ast.MatchStar) and node.name:
                names.append(node.name)
            elif isinstance(node, ast.MatchMapping) and node.rest:
                names.append(node.rest)
        return names

    # -- expression scan ----------------------------------------------

    def _effective_types(self, env, ctx):
        var_types = dict(ctx["var_types"])
        for name, key in env["var_type"].items():
            if key == ("unknown",):
                var_types.pop(name, None)
            else:
                var_types[name] = key
        self_attr_types = dict(ctx["self_attr_types"])
        for attr, key in env["self_type"].items():
            if key == ("unknown",):
                self_attr_types.pop(attr, None)
            else:
                self_attr_types[attr] = key
        return var_types, self_attr_types

    def _receiver_poisoned(self, receiver, env):
        if isinstance(receiver, ast.Name):
            return env["var_type"].get(receiver.id) == ("unknown",)
        if isinstance(receiver, ast.Attribute) and isinstance(
                receiver.value, ast.Name) \
                and receiver.value.id == "self":
            return env["self_type"].get(receiver.attr) == \
                ("unknown",)
        return False

    def _reference_target(self, expr, env, func, ctx):
        """Definition a Name/Attribute reference denotes, with
        receiver strength and call param offset, or None."""
        graph = self.graph
        if isinstance(expr, ast.Name):
            if expr.id in env["method_alias"]:
                return env["method_alias"][expr.id]
            if expr.id in env["prov"]:
                return None
            hit = ctx["imports"].get(expr.id)
            if hit and hit[1] and (hit[0], hit[1]) in graph.defs:
                target = (hit[0], hit[1])
                offset = 1 if target in graph.classes and \
                    graph._method(target, "__init__") else 0
                return target, "typed", offset
            if (func[0], expr.id) in graph.defs:
                target = (func[0], expr.id)
                offset = 1 if target in graph.classes and \
                    graph._method(target, "__init__") else 0
                return target, "typed", offset
            nested = (func[0], f"{func[1]}.{expr.id}")
            if nested in graph.defs:
                return nested, "typed", 0
            return None
        if isinstance(expr, ast.Attribute):
            if self._receiver_poisoned(expr.value, env):
                return None
            var_types, self_attr_types = self._effective_types(
                env, ctx)
            target, strength = graph._attribute_target_strength(
                func[0], expr, ctx["local_imports"], ctx["imports"],
                var_types, self_attr_types,
                ctx["enclosing_class"])
            if target is not None:
                offset = 0 if strength == "class" else 1
                return target, strength, offset
            # module.Class / module.function reference
            chain = []
            cur = expr
            while isinstance(cur, ast.Attribute):
                chain.append(cur.attr)
                cur = cur.value
            if isinstance(cur, ast.Name):
                chain.reverse()
                hit = ctx["imports"].get(cur.id)
                if hit:
                    mod = hit[0] if hit[1] is None else \
                        f"{hit[0]}.{hit[1]}"
                    for i in range(len(chain)):
                        cand = (".".join([mod] + chain[:i]),
                                ".".join(chain[i:]))
                        if cand in graph.defs:
                            offset = 1 if cand in graph.classes \
                                and graph._method(cand, "__init__") \
                                else 0
                            return cand, "typed", offset
            return None
        return None

    def _check_reference(self, expr, env, func, ctx):
        ref = self._reference_target(expr, env, func, ctx)
        if ref is None:
            return
        target = ref[0]
        if target in (_RESUME_SCOPE, _RESUME_ALL):
            self.escape_violations.append(
                f"{func[0]}:{expr.lineno}: "
                f"{target[1]} reference escapes a proven call "
                f"(stored/passed/returned callable can be invoked "
                f"without an acquired generation)")
        elif target in self.graph.defs:
            self.external.add(target)

    def _scan_target(self, target, env, func, ctx):
        if isinstance(target, ast.Subscript):
            self._scan_expr(target.value, env, func, ctx)
            self._scan_expr(target.slice, env, func, ctx)
        elif isinstance(target, ast.Attribute):
            if not (isinstance(target.value, ast.Name)
                    and target.value.id == "self"):
                self._scan_expr(target.value, env, func, ctx)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._scan_target(element, env, func, ctx)
        elif isinstance(target, ast.Starred):
            self._scan_target(target.value, env, func, ctx)

    def _scan_expr(self, expr, env, func, ctx, role="value"):
        if expr is None:
            return
        if isinstance(expr, ast.Call):
            self._scan_expr(expr.func, env, func, ctx,
                            role="call_func")
            for arg in expr.args:
                self._scan_expr(arg, env, func, ctx)
            for keyword in expr.keywords:
                self._scan_expr(keyword.value, env, func, ctx)
            self._record_call(expr, env, func, ctx)
            return
        if isinstance(expr, ast.Name):
            if role == "value":
                self._check_reference(expr, env, func, ctx)
            return
        if isinstance(expr, ast.Attribute):
            if role == "value":
                self._check_reference(expr, env, func, ctx)
            self._scan_expr(expr.value, env, func, ctx)
            return
        if isinstance(expr, ast.Lambda):
            for default in list(expr.args.defaults) + [
                    d for d in expr.args.kw_defaults if d is not None]:
                self._scan_expr(default, env, func, ctx)
            lambda_env = _copy_env(env)
            for arg in (list(expr.args.posonlyargs)
                        + list(expr.args.args)
                        + list(expr.args.kwonlyargs)):
                name = f"lambda:{arg.arg}"
                lambda_env["prov"][arg.arg] = _prov(
                    "param",
                    requirement=("param", func, name, "any"))
                lambda_env["ver"][arg.arg] = 0
                lambda_env["alias"].pop(arg.arg, None)
                lambda_env["method_alias"].pop(arg.arg, None)
            self._scan_expr(expr.body, lambda_env, func, ctx)
            return
        if isinstance(expr, ast.NamedExpr):
            self._scan_expr(expr.value, env, func, ctx,
                            role="alias_rhs" if isinstance(
                                expr.target, ast.Name) else "value")
            self._bind(expr.target, expr.value,
                       self._prov_of(expr.value, env, func, ctx),
                       env, func, ctx)
            return
        if isinstance(expr, (ast.ListComp, ast.SetComp,
                             ast.GeneratorExp, ast.DictComp)):
            comp_env = _copy_env(env)
            for generator in expr.generators:
                self._scan_expr(generator.iter, comp_env, func, ctx)
                self._bind_iter(generator.target, generator.iter,
                                comp_env, func, ctx)
                for condition in generator.ifs:
                    self._scan_expr(condition, comp_env, func, ctx)
            if isinstance(expr, ast.DictComp):
                self._scan_expr(expr.key, comp_env, func, ctx)
                self._scan_expr(expr.value, comp_env, func, ctx)
            else:
                self._scan_expr(expr.elt, comp_env, func, ctx)
            return
        if isinstance(expr, ast.Subscript) and isinstance(
                expr.slice, ast.Constant) and expr.slice.value in (
                "resume_scope", "resume_all"):
            self.escape_violations.append(
                f"{func[0]}:{expr.lineno}: dynamic "
                f"{expr.slice.value} subscript dispatch is not "
                f"auditable live wiring")
        for child in ast.iter_child_nodes(expr):
            if isinstance(child, ast.expr):
                self._scan_expr(child, env, func, ctx)
            elif isinstance(child, ast.keyword):
                self._scan_expr(child.value, env, func, ctx)

    def _call_target_of(self, node, env, func, ctx):
        graph = self.graph
        call_func = node.func
        if isinstance(call_func, ast.Attribute):
            if self._receiver_poisoned(call_func.value, env):
                return None, None, 1
            var_types, self_attr_types = self._effective_types(
                env, ctx)
            target, strength = graph._attribute_target_strength(
                func[0], call_func, ctx["local_imports"],
                ctx["imports"], var_types, self_attr_types,
                ctx["enclosing_class"])
            if target is None:
                return None, None, 1
            return target, strength, 0 if strength == "class" else 1
        if isinstance(call_func, ast.Name):
            if call_func.id in env["method_alias"]:
                return env["method_alias"][call_func.id]
            var_types, self_attr_types = self._effective_types(
                env, ctx)
            target = graph._call_target(
                func[0], func[1], node, ctx["local_imports"],
                var_types, self_attr_types,
                ctx["enclosing_class"])
            if target is None:
                return None, None, 0
            offset = 1 if target[1].endswith(".__init__") else 0
            return target, "typed", offset
        return None, None, 0

    def _arg_by_param(self, node, target, offset):
        params, _defaults = self._params(target)
        by_param = {}
        kwargs_unproven = False
        for index, arg in enumerate(node.args):
            position = offset + index
            if position < len(params):
                by_param[params[position]] = arg
        for keyword in node.keywords:
            if keyword.arg is not None:
                by_param[keyword.arg] = keyword.value
            elif isinstance(keyword.value, ast.Dict):
                for key_node, value_node in zip(
                        keyword.value.keys, keyword.value.values):
                    if isinstance(key_node, ast.Constant) \
                            and isinstance(key_node.value, str):
                        by_param[key_node.value] = value_node
                    else:
                        kwargs_unproven = True
            else:
                kwargs_unproven = True
        return by_param, kwargs_unproven


    @staticmethod
    def _clear_session_provs(env, session_sig, committed_ok=False):
        if committed_ok and env["committed"].get(session_sig):
            return
        token = f"session={session_sig};"
        for section in ("prov", "self_prov"):
            for name, prov in list(env[section].items()):
                if prov is not None and prov[2] \
                        and token in prov[2]:
                    env[section][name] = None
        env["committed"].pop(session_sig, None)

    def _record_call(self, node, env, func, ctx):
        call_func = node.func
        # Dynamic dispatch by name is never auditable wiring.
        dynamic_name = None
        if isinstance(call_func, ast.Name) and call_func.id in (
                "getattr", "hasattr", "setattr", "delattr"):
            dynamic_name = call_func.id
        elif isinstance(call_func, ast.Attribute) \
                and call_func.attr in (
                    "getattr", "hasattr", "setattr", "delattr",
                    "__getattribute__"):
            dynamic_name = call_func.attr
        if dynamic_name and len(node.args) >= 2 and isinstance(
                node.args[1], ast.Constant) and node.args[1].value \
                in ("resume_scope", "resume_all"):
            self.escape_violations.append(
                f"{func[0]}:{node.lineno}: dynamic "
                f"{dynamic_name}(..., {node.args[1].value!r}) "
                f"dispatch is not auditable live wiring")
        if isinstance(call_func, ast.Subscript) and isinstance(
                call_func.slice, ast.Constant) and \
                call_func.slice.value in ("resume_scope",
                                          "resume_all"):
            self.escape_violations.append(
                f"{func[0]}:{node.lineno}: dynamic "
                f"{call_func.slice.value} subscript call is not "
                f"auditable live wiring")

        target, strength, offset = self._call_target_of(
            node, env, func, ctx)
        record = {
            "node": node, "func": func, "target": target,
            "strength": strength, "offset": offset,
            "env": _copy_env(env), "ctx": ctx, "potential": False,
        }
        self.call_records[id(node)] = record
        if target is not None and target in self.graph.defs:
            self.records_by_target.setdefault(target, []).append(
                record)
        elif target is None:
            name = None
            if isinstance(call_func, ast.Attribute):
                name = call_func.attr
            elif isinstance(call_func, ast.Name):
                name = call_func.id
            if name:
                record["unresolved_name"] = name
                self.unresolved_calls.append(record)

        # Transaction state: an explicit rollback, or closing
        # the session before any commit, voids grants acquired
        # on that session; commit preserves them.
        if isinstance(call_func, ast.Attribute) and call_func.attr \
                in ("commit", "rollback", "close"):
            session_sig = self._sig(call_func.value, env, func, ctx)
            if call_func.attr == "commit":
                env["committed"][session_sig] = True
            elif call_func.attr == "rollback":
                self._clear_session_provs(env, session_sig)
            else:
                self._clear_session_provs(env, session_sig,
                                          committed_ok=True)

        if target is not None and target in self.graph.defs \
                and target not in self.graph.classes:
            by_param, _kwargs = self._arg_by_param(
                node, target, offset)
            target_node = self.graph.defs[target]
            for sub in self.graph._walk_pruned(target_node):
                if isinstance(sub, ast.Call) and isinstance(
                        sub.func, ast.Attribute) and sub.func.attr \
                        in ("commit", "rollback", "close") \
                        and isinstance(sub.func.value, ast.Name) \
                        and sub.func.value.id in by_param:
                    session_sig = self._sig(
                        by_param[sub.func.value.id], env, func, ctx)
                    if sub.func.attr == "commit":
                        env["committed"][session_sig] = True
                    elif sub.func.attr == "rollback":
                        self._clear_session_provs(env, session_sig)
                    else:
                        self._clear_session_provs(
                            env, session_sig, committed_ok=True)

        is_resume = target in (_RESUME_SCOPE, _RESUME_ALL) or (
            target is None and isinstance(call_func, ast.Attribute)
            and call_func.attr in ("resume_scope", "resume_all"))
        if not is_resume:
            return
        verdict = {
            "func": func, "node": node, "target": target,
            "strength": strength, "offset": offset,
            "env": _copy_env(env), "ctx": ctx,
            "location": f"{func[0]}:{node.lineno}",
            "attr": call_func.attr if isinstance(
                call_func, ast.Attribute) else
                target[1].rsplit(".", 1)[-1],
        }
        if target == _RESUME_ALL or (
                target is None and verdict["attr"] == "resume_all"):
            by_param, kwargs_unproven = self._arg_by_param(
                node, _RESUME_ALL, offset)
            verdict["kind"] = "resume_all"
            verdict["by_param"] = by_param
            verdict["kwargs_unproven"] = kwargs_unproven
        else:
            by_param, kwargs_unproven = self._arg_by_param(
                node, _RESUME_SCOPE, offset)
            verdict["kind"] = "resume_scope"
            verdict["by_param"] = by_param
            verdict["kwargs_unproven"] = kwargs_unproven
            key_expr = by_param.get("key")
            generation_expr = by_param.get("generation")
            verdict["key_expr"] = key_expr
            verdict["generation_expr"] = generation_expr
            verdict["expected_sig"] = self._sig(
                key_expr, env, func, ctx) if key_expr is not None \
                else None
            verdict["prov"] = self._prov_of(
                generation_expr, env, func, ctx) \
                if generation_expr is not None else None
            verdict["gen_base_sig"] = self._sig(
                generation_expr.value, env, func, ctx) \
                if isinstance(generation_expr, ast.Attribute) \
                and generation_expr.attr == "generation" else None
        self.verdicts.append(verdict)

    # -- signatures and provenance --------------------------------------
    def _sig(self, expr, env, func, ctx):
        if expr is None:
            return None
        if isinstance(expr, ast.Name):
            if expr.id in env["alias"]:
                return env["alias"][expr.id]
            return f"name:{expr.id}@{env['ver'].get(expr.id, 0)}"
        if isinstance(expr, ast.Attribute):
            if isinstance(expr.value, ast.Name) \
                    and expr.value.id == "self":
                if expr.attr in env["self_alias"]:
                    return env["self_alias"][expr.attr]
                return f"self@0.{expr.attr}@" \
                    f"{env['self_ver'].get(expr.attr, 0)}"
            return f"{self._sig(expr.value, env, func, ctx)}" \
                f".{expr.attr}"
        if isinstance(expr, ast.Subscript):
            return f"{self._sig(expr.value, env, func, ctx)}" \
                f"[{self._sig(expr.slice, env, func, ctx)}]"
        if isinstance(expr, ast.Call):
            call_func = expr.func
            if isinstance(call_func, ast.Attribute) \
                    and call_func.attr == "normalized" \
                    and not expr.args and not expr.keywords:
                return self._sig(call_func.value, env, func, ctx)
            func_name = call_func.id if isinstance(
                call_func, ast.Name) else call_func.attr if \
                isinstance(call_func, ast.Attribute) else None
            args = ",".join(
                self._sig(arg, env, func, ctx) or "?"
                for arg in expr.args)
            kwargs = ",".join(
                f"{keyword.arg}="
                f"{self._sig(keyword.value, env, func, ctx) or '?'}"
                for keyword in expr.keywords)
            joined = ",".join(part for part in (args, kwargs) if part)
            if func_name == "CheckpointKey":
                return f"CheckpointKey({joined})"
            return f"call:{self._sig(call_func, env, func, ctx)}" \
                f"({joined})"
        if isinstance(expr, ast.Constant):
            return repr(expr.value)
        if isinstance(expr, (ast.Tuple, ast.List)):
            inner = ",".join(
                self._sig(element, env, func, ctx) or "?"
                for element in expr.elts)
            return f"({inner})"
        if isinstance(expr, ast.IfExp):
            return f"ifexp({self._sig(expr.test, env, func, ctx)}," \
                f"{self._sig(expr.body, env, func, ctx)}," \
                f"{self._sig(expr.orelse, env, func, ctx)})"
        if isinstance(expr, ast.BinOp):
            return f"({self._sig(expr.left, env, func, ctx)}" \
                f"{type(expr.op).__name__}" \
                f"{self._sig(expr.right, env, func, ctx)})"
        if isinstance(expr, ast.UnaryOp):
            return f"{type(expr.op).__name__}" \
                f"({self._sig(expr.operand, env, func, ctx)})"
        if isinstance(expr, ast.Starred):
            return f"*{self._sig(expr.value, env, func, ctx)}"
        if isinstance(expr, ast.NamedExpr):
            return self._sig(expr.value, env, func, ctx)
        if isinstance(expr, ast.Await):
            return self._sig(expr.value, env, func, ctx)
        return ast.dump(expr)


    @staticmethod
    def _requirement_with_kind(requirement, req_kind):
        if requirement is None:
            return None
        if requirement[0] == "all":
            return ("all", tuple(
                _GenerationGate._requirement_with_kind(item, req_kind)
                for item in requirement[1]))
        if requirement[0] == "param":
            return ("param", requirement[1], requirement[2],
                    req_kind)
        if requirement[0] == "call_arg":
            return ("call_arg", requirement[1], requirement[2],
                    req_kind, requirement[4])
        return requirement

    def _prov_of(self, expr, env, func, ctx):
        if expr is None:
            return None
        if isinstance(expr, ast.Name):
            return env["prov"].get(expr.id)
        if isinstance(expr, ast.Attribute):
            if expr.attr == "generation":
                base = self._prov_of(expr.value, env, func, ctx)
                origin = self._sig(expr.value, env, func, ctx)
                if base is None:
                    return None
                kind, key_sig, base_origin, requirement = base
                if kind == "grant":
                    if base_origin and "acquire@" in base_origin:
                        origin = f"{origin}|{base_origin}"
                    return _prov("gen", key_sig, origin, requirement)
                if kind == "param":
                    return _prov(
                        "gen", None, origin,
                        self._requirement_with_kind(
                            requirement, "grant"))
                if kind == "param_subscript":
                    return _prov(
                        "gen", key_sig, origin,
                        self._requirement_with_kind(
                            requirement, "grant_map"))
                return None
            if isinstance(expr.value, ast.Name) \
                    and expr.value.id == "self":
                return env["self_prov"].get(expr.attr)
            return None
        if isinstance(expr, ast.Subscript):
            base = self._prov_of(expr.value, env, func, ctx)
            if base is None:
                return None
            kind, _key_sig, _origin, requirement = base
            index_sig = self._sig(expr.slice, env, func, ctx)
            origin = self._sig(expr, env, func, ctx)
            if kind == "gen_map":
                return _prov("gen", index_sig, None, requirement)
            if kind == "grant_map":
                return _prov("grant", index_sig, origin, requirement)
            if kind == "gen_list":
                return _prov("gen", None, None, requirement)
            if kind == "grant_list":
                return _prov("grant", None, origin, requirement)
            if kind == "param":
                return _prov(
                    "param_subscript", index_sig, origin,
                    self._requirement_with_kind(
                        requirement, "any_map"))
            return None
        if isinstance(expr, ast.Call):
            target, strength, offset = self._call_target_of(
                expr, env, func, ctx)
            if target == _LEASE_ACQUIRE \
                    and strength != "distinctive":
                by_param, _kwargs = self._arg_by_param(
                    expr, target, offset)
                key_expr = by_param.get("key")
                if key_expr is None:
                    return None
                session_expr = by_param.get("session")
                session_sig = self._sig(session_expr, env, func,
                                        ctx) if session_expr \
                    is not None else "?"
                return _prov(
                    "grant",
                    self._sig(key_expr, env, func, ctx),
                    f"acquire@{expr.lineno}:"
                    f"session={session_sig};")
            if target is None or target in self.graph.classes \
                    or target in (_RESUME_SCOPE, _RESUME_ALL):
                return None
            returned = self._return_prov(target)
            if returned is None:
                return None
            return self._transfer_return(
                returned, expr, target, offset, env, func, ctx)
        if isinstance(expr, ast.IfExp):
            body = self._prov_of(expr.body, env, func, ctx)
            orelse = self._prov_of(expr.orelse, env, func, ctx)
            if body is None or orelse is None:
                return None
            if body == orelse:
                return body
            if body[0] == orelse[0] and body[1] == orelse[1] \
                    and body[0] in ("grant", "gen"):
                requirements = [req for req in (body[3], orelse[3])
                                if req is not None]
                requirement = None
                if len(requirements) == 1:
                    requirement = requirements[0]
                elif len(requirements) > 1:
                    requirement = ("all", tuple(requirements))
                origin = body[2] if body[2] == orelse[2] else None
                return _prov(body[0], body[1], origin, requirement)
            return None
        if isinstance(expr, ast.NamedExpr):
            return self._prov_of(expr.value, env, func, ctx)
        if isinstance(expr, ast.Await):
            return self._prov_of(expr.value, env, func, ctx)
        if isinstance(expr, ast.Starred):
            return self._prov_of(expr.value, env, func, ctx)
        if isinstance(expr, ast.Dict):
            if not expr.keys:
                return _prov("empty_map")
            kinds = set()
            for key_node, value_node in zip(expr.keys, expr.values):
                if key_node is None:
                    unpacked = self._prov_of(value_node, env, func,
                                             ctx)
                    if unpacked is None or unpacked[0] not in (
                            "grant_map", "gen_map"):
                        return None
                    kinds.add(unpacked[0])
                    continue
                value = self._prov_of(value_node, env, func, ctx)
                if value is None or value[0] not in ("grant", "gen") \
                        or value[1] != self._sig(
                            key_node, env, func, ctx):
                    return None
                kinds.add(f"{value[0]}_map")
            if len(kinds) != 1:
                return None
            return _prov(kinds.pop())
        if isinstance(expr, ast.DictComp):
            comp_env = _copy_env(env)
            for generator in expr.generators:
                self._bind_iter(generator.target, generator.iter,
                                comp_env, func, ctx)
            value = self._prov_of(expr.value, comp_env, func, ctx)
            if value is None or value[0] not in ("grant", "gen") \
                    or value[1] != self._sig(
                        expr.key, comp_env, func, ctx):
                return None
            return _prov(f"{value[0]}_map")
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            if not expr.elts:
                return _prov("empty_list")
            kinds = set()
            for element in expr.elts:
                value = self._prov_of(element, env, func, ctx)
                if value is None or value[0] not in ("grant", "gen"):
                    return None
                kinds.add(f"{value[0]}_list")
            if len(kinds) != 1:
                return None
            return _prov(kinds.pop())
        if isinstance(expr, (ast.ListComp, ast.SetComp,
                             ast.GeneratorExp)):
            comp_env = _copy_env(env)
            for generator in expr.generators:
                self._bind_iter(generator.target, generator.iter,
                                comp_env, func, ctx)
            value = self._prov_of(expr.elt, comp_env, func, ctx)
            if value is None or value[0] not in ("grant", "gen"):
                return None
            return _prov(f"{value[0]}_list")
        return None

    def _transfer_return(self, returned, call, target, offset, env,
                         func, ctx):
        kind, key_sig, origin_sig, requirement = returned
        by_param, _kwargs = self._arg_by_param(call, target, offset)
        params, _defaults = self._params(target)

        def substitute(sig):
            if sig is None:
                return None
            for param in params:
                token = f"name:{param}@0"
                if token in sig:
                    if param not in by_param:
                        return None
                    sig = sig.replace(
                        token,
                        self._sig(by_param[param], env, func, ctx)
                        or "?")
            if "self@0" in sig and isinstance(
                    call.func, ast.Attribute):
                receiver_sig = self._sig(
                    call.func.value, env, func, ctx)
                if receiver_sig:
                    sig = sig.replace("self@0", receiver_sig)
            return sig

        key_sig = substitute(key_sig)
        origin_sig = substitute(origin_sig)
        if kind in ("grant", "gen") and returned[1] is not None \
                and key_sig is None:
            return None

        def transfer(req):
            if req is None:
                return None
            if req[0] == "all":
                return ("all", tuple(transfer(item) for item in req[1]))
            if req[0] == "param" and req[1] == target:
                return ("call_arg", id(call), req[2], req[3],
                        returned[1])
            return req

        return _prov(kind, key_sig, origin_sig,
                     transfer(requirement))

    # -- binding ---------------------------------------------------------
    def _bind(self, target, value_expr, prov, env, func, ctx,
              annotation=None):
        if isinstance(target, ast.Name):
            env["ver"][target.id] = env["ver"].get(target.id, 0) + 1
            env["prov"][target.id] = prov
            if value_expr is not None and isinstance(
                    value_expr, (ast.Name, ast.Attribute,
                                 ast.Subscript)) or (
                    isinstance(value_expr, ast.Call)
                    and isinstance(value_expr.func, ast.Attribute)
                    and value_expr.func.attr == "normalized"):
                env["alias"][target.id] = self._sig(
                    value_expr, env, func, ctx) \
                    if not (isinstance(value_expr, ast.Name)
                            and value_expr.id == target.id) else \
                    f"name:{target.id}@{env['ver'][target.id]}"
            elif isinstance(value_expr, ast.Call) and isinstance(
                    value_expr.func, (ast.Name, ast.Attribute)) \
                    and (value_expr.func.id if isinstance(
                        value_expr.func, ast.Name)
                        else value_expr.func.attr) == "CheckpointKey":
                env["alias"][target.id] = self._sig(
                    value_expr, env, func, ctx)
            else:
                env["alias"][target.id] = \
                    f"name:{target.id}@{env['ver'][target.id]}"
            value_class = None
            if annotation is not None:
                value_class = self.graph._resolve_class(
                    func[0], annotation, ctx["local_imports"])
            if value_class is None and value_expr is not None:
                value_class = self._value_class(
                    value_expr, env, func, ctx)
            if value_class is None:
                env["var_type"].pop(target.id, None)
            else:
                env["var_type"][target.id] = value_class
            ref = self._reference_target(value_expr, env, func, ctx) \
                if isinstance(value_expr, (ast.Name, ast.Attribute)) \
                else None
            if ref is not None:
                env["method_alias"][target.id] = ref
            else:
                env["method_alias"].pop(target.id, None)
            return
        if isinstance(target, (ast.Tuple, ast.List)):
            elements = value_expr.elts if isinstance(
                value_expr, (ast.Tuple, ast.List)) and len(
                    value_expr.elts) == len(target.elts) else \
                [None] * len(target.elts)
            for element_target, element_value in zip(
                    target.elts, elements):
                element_prov = self._prov_of(
                    element_value, env, func, ctx) \
                    if element_value is not None else None
                self._bind(element_target, element_value,
                           element_prov, env, func, ctx)
            return
        if isinstance(target, ast.Starred):
            self._bind(target.value, None, None, env, func, ctx)
            return
        if isinstance(target, ast.Attribute):
            if isinstance(target.value, ast.Name) \
                    and target.value.id == "self":
                env["self_ver"][target.attr] = \
                    env["self_ver"].get(target.attr, 0) + 1
                env["self_prov"][target.attr] = prov
                if isinstance(value_expr, (ast.Name, ast.Attribute,
                                           ast.Subscript)) or (
                        isinstance(value_expr, ast.Call)
                        and isinstance(value_expr.func, ast.Attribute)
                        and value_expr.func.attr == "normalized"):
                    env["self_alias"][target.attr] = self._sig(
                        value_expr, env, func, ctx)
                else:
                    env["self_alias"][target.attr] = \
                        f"self@0.{target.attr}@" \
                        f"{env['self_ver'][target.attr]}"
                value_class = None
                if annotation is not None:
                    value_class = self.graph._resolve_class(
                        func[0], annotation, ctx["local_imports"])
                if value_class is None and value_expr is not None:
                    value_class = self._value_class(
                        value_expr, env, func, ctx)
                if value_class is None:
                    env["self_type"].pop(target.attr, None)
                else:
                    env["self_type"][target.attr] = value_class
                return
            # Mutating a grant's generation/key voids its proof.
            if target.attr in ("generation", "key"):
                if isinstance(target.value, ast.Name):
                    env["prov"][target.value.id] = None
                elif isinstance(target.value, ast.Attribute) \
                        and isinstance(target.value.value, ast.Name) \
                        and target.value.value.id == "self":
                    env["self_prov"][target.value.attr] = None
            return
        if isinstance(target, ast.Subscript):
            index_sig = self._sig(target.slice, env, func, ctx)
            container = None
            section = None
            key = None
            if isinstance(target.value, ast.Name):
                section, key = "prov", target.value.id
                container = env["prov"].get(key)
            elif isinstance(target.value, ast.Attribute) \
                    and isinstance(target.value.value, ast.Name) \
                    and target.value.value.id == "self":
                section, key = "self_prov", target.value.attr
                container = env["self_prov"].get(key)
            if section is None:
                return
            updated = None
            if prov is not None and container is not None:
                if prov[0] in ("grant", "gen") \
                        and prov[1] == index_sig and container[0] \
                        in ("empty_map", f"{prov[0]}_map"):
                    updated = _prov(f"{prov[0]}_map")
                elif prov[0] in ("grant", "gen") \
                        and container[0] in (
                            "empty_list", f"{prov[0]}_list"):
                    updated = _prov(f"{prov[0]}_list")
            env[section][key] = updated
            return

    def _bind_iter(self, target, iter_expr, env, func, ctx):
        provs = None
        if isinstance(iter_expr, ast.Call) and isinstance(
                iter_expr.func, ast.Attribute) and iter_expr.func.attr \
                in ("items", "values", "keys"):
            base = self._prov_of(iter_expr.func.value, env, func, ctx)
            if base is not None and base[0] in ("grant_map",
                                                "gen_map"):
                item_kind = base[0].split("_")[0]
                if iter_expr.func.attr == "items" and isinstance(
                        target, (ast.Tuple, ast.List)) \
                        and len(target.elts) == 2:
                    self._bind(target.elts[0], None, None, env, func,
                               ctx)
                    key_sig = self._sig(target.elts[0], env, func,
                                        ctx) if isinstance(
                                            target.elts[0],
                                            ast.Name) else None
                    self._bind(target.elts[1], None,
                               _prov(item_kind, key_sig, None,
                                     base[3]),
                               env, func, ctx)
                    return
                if iter_expr.func.attr == "values":
                    provs = _prov(item_kind, None, None, base[3])
                else:
                    provs = None
        if provs is None and isinstance(iter_expr, ast.Call) \
                and isinstance(iter_expr.func, ast.Name) \
                and iter_expr.func.id == "enumerate" \
                and iter_expr.args:
            inner = self._prov_of(iter_expr.args[0], env, func, ctx)
            if inner is not None and inner[0] in ("grant_list",
                                                  "gen_list") \
                    and isinstance(target, (ast.Tuple, ast.List)) \
                    and len(target.elts) == 2:
                self._bind(target.elts[0], None, None, env, func, ctx)
                self._bind(target.elts[1], None,
                           _prov(inner[0].split("_")[0], None, None,
                                 inner[3]),
                           env, func, ctx)
                return
        if provs is None and isinstance(
                iter_expr, (ast.Tuple, ast.List)) and iter_expr.elts:
            element_provs = [self._prov_of(element, env, func, ctx)
                             for element in iter_expr.elts]
            if all(prov is not None and prov[0] == "grant"
                   for prov in element_provs):
                provs = _prov("grant")
            elif all(prov is not None and prov[0] == "gen"
                     for prov in element_provs):
                provs = _prov("gen")
        if provs is None:
            iter_prov = self._prov_of(iter_expr, env, func, ctx)
            if iter_prov is not None and iter_prov[0] in (
                    "grant_list", "gen_list"):
                provs = _prov(iter_prov[0].split("_")[0], None, None,
                              iter_prov[3])
        if isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._bind(element, None, None, env, func, ctx)
        else:
            self._bind(target, None, provs, env, func, ctx)

    # -- requirement resolution -------------------------------------------
    def _discover_callers(self, func):
        """Analyze every reachable function that references func
        (direct callers and external-reference holders), plus
        potential callers calling an unresolved same-named
        attribute/name, so no call site escapes the check."""
        for caller in sorted(self._reverse.get(func, ())):
            if caller in self.reachable and caller != func:
                self.analyze(caller)
        name = func[1].rsplit(".", 1)[-1]
        for module in list(self.graph.trees):
            if name not in self._module_text(module):
                continue
            for candidate in self._defs_in_module(module):
                if candidate not in self.reachable \
                        or candidate == func \
                        or candidate in self.analyzed:
                    continue
                node = self.graph.defs[candidate]
                for sub in self.graph._walk_pruned(node):
                    if isinstance(sub, ast.Call) and (
                            (isinstance(sub.func, ast.Attribute)
                             and sub.func.attr == name)
                            or (isinstance(sub.func, ast.Name)
                                and sub.func.id == name)):
                        self.analyze(candidate)
                        break
        # Dynamic reference by exact name string.
        for module in list(self.graph.trees):
            if name not in self._module_text(module):
                continue
            for candidate in self._defs_in_module(module):
                if candidate not in self.reachable:
                    continue
                node = self.graph.defs[candidate]
                for sub in self.graph._walk_pruned(node):
                    if isinstance(sub, ast.Call) and isinstance(
                            sub.func, ast.Name) and sub.func.id in (
                            "getattr", "hasattr", "setattr") \
                            and len(sub.args) >= 2 and isinstance(
                                sub.args[1], ast.Constant) \
                            and sub.args[1].value == name:
                        self.external.add(func)

    def _call_sites(self, func):
        self._discover_callers(func)
        records = list(self.records_by_target.get(func, ()))
        name = func[1].rsplit(".", 1)[-1]
        for record in getattr(self, "unresolved_calls", []):
            if record.get("unresolved_name") == name \
                    and record["func"] in self.reachable:
                potential = dict(record)
                potential["target"] = func
                potential["potential"] = True
                # Attribute call on an unknown receiver supplies
                # params after self; a bare name call does not.
                potential["offset"] = 1 if isinstance(
                    record["node"].func, ast.Attribute) \
                    and "." in func[1] else 0
                records.append(potential)
        return records

    def _resolve_requirement(self, requirement, expected_sig,
                             visited):
        if requirement is None:
            return True, ""
        if requirement[0] == "all":
            for item in requirement[1]:
                ok, reason = self._resolve_requirement(
                    item, expected_sig, visited)
                if not ok:
                    return False, reason
            return True, ""
        if requirement[0] == "param":
            _tag, func, param, req_kind = requirement
            return self._resolve_param(
                func, param, req_kind, expected_sig, visited)
        if requirement[0] == "call_arg":
            _tag, call_id, param, req_kind, _expected = requirement
            record = self.call_records.get(call_id)
            if record is None or record["target"] is None:
                return False, "helper call site was not recorded"
            return self._check_call_argument(
                record, param, req_kind, expected_sig, visited)
        return False, f"unknown requirement {requirement!r}"

    def _resolve_param(self, func, param, req_kind, expected_sig,
                       visited):
        if param.startswith("lambda:"):
            return False, "generation comes from a lambda parameter, " \
                "whose caller is not proven"
        marker = (func, param, req_kind, expected_sig)
        if marker in visited:
            return False, f"circular generation requirement on " \
                f"{func[1]}({param}) with no proven base caller"
        visited = visited | {marker}
        if func in self.roots:
            return False, f"{func[1]} is a production entry point; " \
                f"its {param} parameter is supplied by the " \
                f"framework, not by an acquire-proven caller"
        records = self._call_sites(func)
        if func in self.external:
            return False, f"{func[1]} escapes as a callback/" \
                f"stored callable, so its {param} parameter is " \
                f"not supplied only by proven callers"
        enclosing = self.graph._enclosing_class(*func)
        if enclosing is not None and enclosing in self.external:
            return False, f"{enclosing[1]} escapes as a stored " \
                f"object/class, so {func[1]}({param}) is not " \
                f"supplied only by proven callers"
        if not records:
            return False, f"no reachable production caller supplies " \
                f"{func[1]}({param})"
        for record in records:
            ok, reason = self._check_call_argument(
                record, param, req_kind, expected_sig, visited)
            if not ok:
                node = record["node"]
                return False, f"caller {record['func'][0]}:" \
                    f"{node.lineno} does not supply an acquired " \
                    f"generation for {func[1]}({param}): {reason}"
        return True, ""

    def _check_call_argument(self, record, param, req_kind,
                             expected_sig, visited):
        target = record["target"]
        node = record["node"]
        env, func, ctx = record["env"], record["func"], record["ctx"]
        by_param, kwargs_unproven = self._arg_by_param(
            node, target, record["offset"])
        # Substitute the callee-frame expected signature into
        # caller-frame terms.
        expected = expected_sig
        if expected is not None:
            params, _defaults = self._params(target)
            for name in params:
                token = f"name:{name}@0"
                if token in expected:
                    if name not in by_param:
                        return False, f"scope key parameter {name} " \
                            f"is not supplied by this caller"
                    expected = expected.replace(
                        token, self._sig(by_param[name], env, func,
                                         ctx) or "?")
            if "self@0" in expected and isinstance(
                    node.func, ast.Attribute):
                receiver_sig = self._sig(node.func.value, env, func,
                                         ctx)
                if receiver_sig:
                    expected = expected.replace("self@0",
                                                receiver_sig)
        if param not in by_param:
            if kwargs_unproven:
                return False, "argument is supplied through " \
                    "unproven **kwargs"
            _params, defaults = self._params(target)
            default = defaults.get(param)
            if default is None:
                return False, f"argument {param} is not supplied"
            prov = self._prov_of(default, _new_env(), target,
                                 self.graph._context(*target))
            return self._check_prov(
                prov, req_kind, expected, None, visited)
        arg_expr = by_param[param]
        prov = self._prov_of(arg_expr, env, func, ctx)
        arg_sig = self._sig(arg_expr, env, func, ctx)
        return self._check_prov(prov, req_kind, expected, arg_sig,
                                visited)

    def _check_prov(self, prov, req_kind, expected_sig, arg_sig,
                    visited):
        if req_kind == "any":
            req_kind = "gen"
        elif req_kind == "any_map":
            req_kind = "gen_map"
        if prov is None:
            return False, "value is not derived from " \
                "WorkerLeaseStore.acquire"
        kind, key_sig, origin_sig, requirement = prov
        if kind == "param":
            return self._resolve_requirement(
                self._requirement_with_kind(requirement, req_kind),
                expected_sig, visited)
        if kind == "param_subscript":
            map_kind = "grant_map" if req_kind == "grant" \
                else "gen_map"
            return self._resolve_requirement(
                self._requirement_with_kind(requirement, map_kind),
                expected_sig, visited)
        if req_kind in ("gen_map", "grant_map"):
            if kind != req_kind:
                return False, f"value is {kind}, not a proven " \
                    f"{req_kind} of acquired generations"
            return self._resolve_requirement(
                requirement, expected_sig, visited)
        if kind != req_kind:
            return False, f"value is {kind}, not an acquired " \
                f"{req_kind}"
        if key_sig is not None and expected_sig is not None \
                and key_sig != expected_sig:
            origin_match = origin_sig is not None and \
                expected_sig == f"{origin_sig}.key"
            arg_match = arg_sig is not None and \
                expected_sig == f"{arg_sig}.key"
            if not (origin_match or arg_match):
                return False, f"generation was acquired for scope " \
                    f"{key_sig}, not the resumed scope " \
                    f"{expected_sig}"
        if key_sig is None and requirement is None:
            origin_match = origin_sig is not None and \
                expected_sig == f"{origin_sig}.key"
            arg_match = arg_sig is not None and \
                expected_sig == f"{arg_sig}.key"
            if not (origin_match or arg_match):
                return False, "acquired scope is not proven to be " \
                    "the resumed scope"
        return self._resolve_requirement(
            requirement, expected_sig, visited)

    # -- verdicts ---------------------------------------------------------
    def _resolve_resume_scope(self, verdict):
        location = verdict["location"]
        if verdict["target"] is None:
            return False, f"{location}: resume_scope call on an " \
                f"unresolved receiver is not auditable wiring"
        if verdict["strength"] == "distinctive":
            return False, f"{location}: resume_scope receiver is " \
                f"not typed or explicitly named as the resumer"
        if verdict["key_expr"] is None:
            return False, f"{location}: resume_scope call supplies " \
                f"no scope key"
        if verdict["generation_expr"] is None:
            if verdict["kwargs_unproven"]:
                return False, f"{location}: resume_scope generation " \
                    f"is supplied through unproven **kwargs; pass " \
                    f"generation=grant.generation explicitly"
            return False, f"{location}: resume_scope call omits " \
                f"generation=, so generation=None acquires the " \
                f"checkpoint generation directly, bypassing " \
                f"WorkerLeaseStore.acquire ownership"
        generation_expr = verdict["generation_expr"]
        if isinstance(generation_expr, ast.Constant) \
                and generation_expr.value is None:
            return False, f"{location}: resume_scope passes " \
                f"generation=None explicitly, bypassing " \
                f"WorkerLeaseStore.acquire ownership"
        prov = verdict["prov"]
        if prov is not None and prov[0] == "param_subscript":
            prov = _prov("gen", prov[1], prov[2], prov[3])
        ok, reason = self._check_prov(
            prov, "gen", verdict["expected_sig"],
            verdict["gen_base_sig"], frozenset())
        if not ok:
            return False, f"{location}: resume_scope generation= " \
                f"is not proven acquired for the resumed scope: " \
                f"{reason}"
        return True, f"{location}: resume_scope generation= " \
            f"proven from WorkerLeaseStore.acquire for the " \
            f"resumed scope"

    def _resolve_resume_all(self, verdict):
        location = verdict["location"]
        if verdict["target"] is None:
            return False, f"{location}: resume_all call on an " \
                f"unresolved receiver is not auditable wiring"
        if verdict["strength"] == "distinctive":
            return False, f"{location}: resume_all receiver is " \
                f"not typed or explicitly named as the resumer"
        # The definition must forward a caller-supplied acquired
        # generation to resume_scope; the merged definition
        # forwards nothing, so every such call resumes with
        # generation=None.
        self.analyze(_RESUME_ALL)
        internal = [item for item in self.verdicts
                    if item["func"] == _RESUME_ALL
                    and item["kind"] == "resume_scope"]
        forwarding = None
        for item in internal:
            prov = item["prov"]
            if prov is None:
                continue
            requirement = prov[3]
            if requirement is not None \
                    and requirement[0] == "param" \
                    and requirement[1] == _RESUME_ALL:
                forwarding = (requirement[2], requirement[3],
                              item["expected_sig"])
                break
            if prov[0] == "param":
                _tag, req_func, name, _any = prov[3]
                if req_func == _RESUME_ALL:
                    forwarding = (name, "gen", item["expected_sig"])
                    break
            if prov[0] == "param_subscript":
                _tag, req_func, name, _any = prov[3]
                if req_func == _RESUME_ALL:
                    forwarding = (name, "gen_map",
                                  item["expected_sig"])
                    break
        if forwarding is None:
            return False, f"{location}: resume_all forwards no " \
                f"caller-supplied acquired generation to " \
                f"resume_scope, so it resumes with generation=None " \
                f"bypassing WorkerLeaseStore.acquire ownership; " \
                f"loop resume_scope(key, " \
                f"generation=grant.generation) per scope or make " \
                f"resume_all forward generations"
        param, req_kind, internal_expected = forwarding
        by_param = verdict["by_param"]
        if param not in by_param:
            return False, f"{location}: resume_all caller does " \
                f"not supply {param}= with acquired generations"
        if req_kind == "gen":
            keys_expr = by_param.get("keys")
            if not (isinstance(keys_expr, (ast.List, ast.Tuple))
                    and len(keys_expr.elts) == 1):
                return False, f"{location}: a single generation= " \
                    f"cannot prove ownership of every scope in " \
                    f"resume_all(keys); supply generations per scope"
            expected = self._sig(keys_expr.elts[0], verdict["env"],
                                 verdict["func"], verdict["ctx"])
        else:
            expected = internal_expected
        prov = self._prov_of(by_param[param], verdict["env"],
                             verdict["func"], verdict["ctx"])
        ok, reason = self._check_prov(
            prov, req_kind, expected, None, frozenset())
        if not ok:
            return False, f"{location}: resume_all {param}= is " \
                f"not proven acquired per scope: {reason}"
        return True, f"{location}: resume_all {param}= proven " \
            f"from WorkerLeaseStore.acquire and forwarded to " \
            f"resume_scope"

    def run(self):
        for func in self._candidates():
            self.analyze(func)
        proven = []
        violations = []
        seen = set()
        index = 0
        while index < len(self.verdicts):
            verdict = self.verdicts[index]
            index += 1
            if verdict["func"][0] == _RESUMER_MODULE:
                # Definition-internal call: judged through the
                # resume_all forwarding check, never as a
                # production caller.
                continue
            if verdict["kind"] == "resume_all":
                ok, message = self._resolve_resume_all(verdict)
            else:
                ok, message = self._resolve_resume_scope(verdict)
            marker = (verdict["func"], verdict["node"].lineno,
                      verdict["kind"], ok, message)
            if marker in seen:
                continue
            seen.add(marker)
            (proven if ok else violations).append(message)
        for message in self.escape_violations:
            if message not in violations:
                violations.append(message)
        if not proven:
            violations.append(
                "no reachable production caller passes generation= "
                "derived from WorkerLeaseStore.acquire(...) for "
                "the same scope to BootProgressResumer."
                "resume_scope; reachability with generation=None "
                "is not live wiring")
        return proven, violations


def _resumer_generation_gate(graph, reachable, roots=None):
    return _GenerationGate(
        graph, reachable, ROOTS if roots is None else roots).run()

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
def wiring():
    graph = _Graph()
    for root in ROOTS:
        assert root in graph.defs, f"entry point vanished: {root}"
    return graph, graph.reachable(ROOTS)


def _assert_wired(reachable, module, qualnames, owner):
    missing = [q for q in qualnames if (module, q) not in reachable]
    assert not missing, (
        f"{owner} is not wired into the live path: "
        f"{', '.join(missing)} unreachable from production entry "
        f"points (startup/build_services/AlertService.start/"
        f"PriceStreamer). Library-only code is not live wiring.")


def test_wiring_gate_boot_resumer_passes_acquired_generation(
        wiring):
    graph, reachable = wiring
    proven, violations = _resumer_generation_gate(graph, reachable)
    if (_RESUMER_MODULE, "BootProgressResumer.resume_scope") \
            not in reachable:
        violations = [
            "BootProgressResumer.resume_scope unreachable from "
            "production entry points (startup/build_services/"
            "AlertService.start/PriceStreamer). Library-only "
            "code is not live wiring."] + violations
    assert not violations, (
        "startup resumer is not wired into the live path with "
        "an acquired generation (reachability alone can resume "
        "with generation=None, bypassing lease ownership):\n"
        + "\n".join(violations))
    assert proven


def test_wiring_gate_worker_lease_reachable_in_live_path(wiring):
    _graph, reachable = wiring
    _assert_wired(
        reachable,
        "capitalguard.application.services.worker_lease",
        ["WorkerLeaseStore.acquire", "WorkerLeaseStore.renew",
         "WorkerLeaseStore.verify_fencing"],
        "worker lease/fencing")


def test_wiring_gate_selective_recovery_reachable_in_live_path(
        wiring):
    _graph, reachable = wiring
    _assert_wired(
        reachable,
        "capitalguard.application.services.selective_recovery_service",
        ["SelectiveRecoveryService.plan",
         "SelectiveRecoveryService.capture",
         "SelectiveRecoveryService.verify",
         "SelectiveRecoveryService.evaluate"],
        "selective recovery")


# Generation-gate self-tests: synthetic wiring snippets against a
# minimal stub tree prove the analyzer itself accepts only an
# acquired generation and rejects every generation=None-shaped
# bypass.  They claim nothing about live wiring; the gate above
# is the live-path evidence.
_GATE_CASE_HEADER = '''
from capitalguard.application.services.progress_resumer import (
    BootProgressResumer)
from capitalguard.application.services.worker_lease import (
    WorkerLeaseStore)
from capitalguard.application.services.evaluation_checkpoint import (
    EvaluationCheckpointStore)

session = None
key = object()
other_key = object()
keys = [key]
owner = "worker-a"
resumer = BootProgressResumer()
lease_store = WorkerLeaseStore()
checkpoint_store = EvaluationCheckpointStore()


def register(callback):
    pass

'''

_GATE_CASES = [
    ("grant_loop", True, '''
def build_services():
    for scope_key in keys:
        grant = lease_store.acquire(session, scope_key, owner)
        resumer.resume_scope(scope_key,
                             generation=grant.generation)
'''),
    ("inline_acquire", True, '''
def build_services():
    resumer.resume_scope(
        key,
        generation=lease_store.acquire(
            session, key, owner).generation)
'''),
    ("generation_variable_alias", True, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    generation = grant.generation
    proven = generation
    resumer.resume_scope(key, generation=proven)
'''),
    ("grant_key", True, '''
def build_services():
    for scope_key in keys:
        grant = lease_store.acquire(session, scope_key, owner)
        resumer.resume_scope(grant.key,
                             generation=grant.generation)
'''),
    ("helper_parameter", True, '''
def _resume(scope_key, generation):
    resumer.resume_scope(scope_key, generation=generation)


def build_services():
    grant = lease_store.acquire(session, key, owner)
    _resume(key, grant.generation)
'''),
    ("helper_return", True, '''
def _acquired_generation(scope_key):
    grant = lease_store.acquire(session, scope_key, owner)
    return grant.generation


def build_services():
    resumer.resume_scope(
        key, generation=_acquired_generation(key))
'''),
    ("grant_dict_items", True, '''
def build_services():
    grants = {scope_key: lease_store.acquire(
        session, scope_key, owner) for scope_key in keys}
    for scope_key, grant in grants.items():
        resumer.resume_scope(scope_key,
                             generation=grant.generation)
'''),
    ("self_attr_grant", True, '''
class Wiring:
    def __init__(self, scope_key):
        self._key = scope_key
        self._grant = lease_store.acquire(
            session, self._key, owner)

    def start(self):
        resumer.resume_scope(
            self._key, generation=self._grant.generation)


def build_services():
    Wiring(key).start()
'''),
    ("local_alias_proven", True, '''
def build_services():
    resume = resumer.resume_scope
    grant = lease_store.acquire(session, key, owner)
    resume(key, generation=grant.generation)
'''),
    ("kwargs_dict_proven", True, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    resumer.resume_scope(
        key, **{"generation": grant.generation})
'''),
    ("resume_all_forwarding", True, '''
def build_services():
    generations = {scope_key: lease_store.acquire(
        session, scope_key, owner).generation
        for scope_key in keys}
    resumer.resume_all(keys, generations=generations)
'''),
    ("resume_all_only", False, '''
def build_services():
    resumer.resume_all(keys)
'''),
    ("generation_omitted", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    resumer.resume_scope(key)
'''),
    ("generation_none", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    resumer.resume_scope(key, generation=None)
'''),
    ("generation_constant", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    resumer.resume_scope(key, generation=1)
'''),
    ("checkpoint_acquire", False, '''
def build_services():
    store = EvaluationCheckpointStore()
    generation = store.acquire(session, key)
    resumer.resume_scope(key, generation=generation)
'''),
    ("decoy_acquire_marker", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    marker = checkpoint_store.get(session, key)
    resumer.resume_scope(key, generation=marker.generation)
'''),
    ("wrong_scope", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    resumer.resume_scope(other_key,
                         generation=grant.generation)
'''),
    ("grant_reassigned", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    grant = None
    resumer.resume_scope(key, generation=grant.generation)
'''),
    ("generation_reassigned_none", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    generation = grant.generation
    generation = None
    resumer.resume_scope(key, generation=generation)
'''),
    ("conditional_none", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    generation = grant.generation if keys else None
    resumer.resume_scope(key, generation=generation)
'''),
    ("branch_none", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    if keys:
        generation = grant.generation
    else:
        generation = None
    resumer.resume_scope(key, generation=generation)
'''),
    ("previous_loop_grant", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    for scope_key in keys:
        resumer.resume_scope(scope_key,
                             generation=grant.generation)
        grant = lease_store.acquire(session, scope_key, owner)
'''),
    ("helper_parameter_none", False, '''
def _resume(scope_key, generation):
    resumer.resume_scope(scope_key, generation=generation)


def build_services():
    _resume(key, None)
'''),
    ("helper_callback_escape", False, '''
def _resume(scope_key, generation):
    resumer.resume_scope(scope_key, generation=generation)


def build_services():
    register(_resume)
    grant = lease_store.acquire(session, key, owner)
    _resume(key, grant.generation)
'''),
    ("alias_no_generation", False, '''
def build_services():
    resume = resumer.resume_scope
    grant = lease_store.acquire(session, key, owner)
    resume(key)
'''),
    ("dynamic_getattr", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    getattr(resumer, "resume_scope")(
        key, generation=grant.generation)
'''),
    ("escaped_callable", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    callback = resumer.resume_scope
    register(callback)
    resumer.resume_scope(key, generation=grant.generation)
'''),
    ("kwargs_none", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    resumer.resume_scope(key, **{"generation": None})
'''),
    ("dead_acquire_decoy", False, '''
def _dead():
    grant = lease_store.acquire(session, key, owner)
    return grant.generation


def build_services():
    resumer.resume_scope(key)
'''),
    ("typed_parameters", True, '''
def _start(resumer_typed: BootProgressResumer,
           lease_typed: WorkerLeaseStore):
    grant = lease_typed.acquire(session, key, owner)
    resumer_typed.resume_scope(key, generation=grant.generation)


def build_services():
    _start(resumer, lease_store)
'''),
    ("services_dict", True, '''
def build_services():
    services = {"boot_resumer": resumer,
                "lease_store": lease_store}
    grant = services["lease_store"].acquire(session, key, owner)
    services["boot_resumer"].resume_scope(
        key, generation=grant.generation)
'''),
    ("helper_return_grant", True, '''
def _acquire(scope_key):
    return lease_store.acquire(session, scope_key, owner)


def build_services():
    resumer.resume_scope(
        key, generation=_acquire(key).generation)
'''),
    ("await_helper_generation", True, '''
async def _acquired_generation(scope_key):
    grant = lease_store.acquire(session, scope_key, owner)
    return grant.generation


async def _start():
    resumer.resume_scope(
        key, generation=await _acquired_generation(key))


def build_services():
    _start()
'''),
    ("walrus_grant", True, '''
def build_services():
    resumer.resume_scope(
        key,
        generation=(grant := lease_store.acquire(
            session, key, owner)).generation)
'''),
    ("branch_both_acquire", True, '''
def build_services():
    if keys:
        grant = lease_store.acquire(session, key, owner)
    else:
        grant = lease_store.acquire(session, key, owner)
    resumer.resume_scope(key, generation=grant.generation)
'''),
    ("commit_then_close", True, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    session.commit()
    session.close()
    resumer.resume_scope(key, generation=grant.generation)
'''),
    ("dead_branch_none", True, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    if False:
        resumer.resume_scope(key, generation=None)
    resumer.resume_scope(key, generation=grant.generation)
'''),
    ("receiver_reassigned_fake", False, '''
class FakeResumer:
    def resume_scope(self, scope_key, *, generation=None):
        pass


def build_services():
    grant = lease_store.acquire(session, key, owner)
    local_resumer = BootProgressResumer()
    local_resumer = FakeResumer()
    local_resumer.resume_scope(key, generation=grant.generation)
'''),
    ("lease_reassigned_checkpoint", False, '''
def build_services():
    local_lease_store = WorkerLeaseStore()
    local_lease_store = EvaluationCheckpointStore()
    grant = local_lease_store.acquire(session, key)
    resumer.resume_scope(key, generation=grant.generation)
'''),
    ("try_swallow_reacquire", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    try:
        grant = lease_store.acquire(session, key, owner)
    except Exception:
        pass
    resumer.resume_scope(key, generation=grant.generation)
'''),
    ("rollback_voids_grant", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    session.rollback()
    resumer.resume_scope(key, generation=grant.generation)
'''),
    ("close_uncommitted_voids_grant", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    session.close()
    resumer.resume_scope(key, generation=grant.generation)
'''),
    ("helper_parameter_wrong_scope", False, '''
def _resume(scope_key, generation):
    resumer.resume_scope(scope_key, generation=generation)


def build_services():
    grant = lease_store.acquire(session, key, owner)
    _resume(other_key, grant.generation)
'''),
    ("one_proven_one_none", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    resumer.resume_scope(key, generation=grant.generation)
    resumer.resume_scope(other_key, generation=None)
'''),
    ("key_alias_and_normalized", True, '''
def build_services():
    scope_key = key
    grant = lease_store.acquire(
        session, scope_key.normalized(), owner)
    resumer.resume_scope(key, generation=grant.generation)
'''),
    ("helper_parameter_grant", True, '''
def _resume(scope_key, grant):
    resumer.resume_scope(scope_key,
                         generation=grant.generation)


def build_services():
    grant = lease_store.acquire(session, key, owner)
    _resume(key, grant)
'''),
    ("generation_dict_subscript", True, '''
def build_services():
    generations = {key: lease_store.acquire(
        session, key, owner).generation}
    resumer.resume_scope(key, generation=generations[key])
'''),
    ("unbound_calls", True, '''
def build_services():
    grant = WorkerLeaseStore.acquire(
        lease_store, session, key, owner)
    BootProgressResumer.resume_scope(
        resumer, key, generation=grant.generation)
'''),
    ("conditional_both_acquire", True, '''
def build_services():
    generation = lease_store.acquire(
        session, key, owner).generation if keys else \
        lease_store.acquire(session, key, owner).generation
    resumer.resume_scope(key, generation=generation)
'''),
    ("try_acquire_except_raise", True, '''
def build_services():
    try:
        grant = lease_store.acquire(session, key, owner)
    except Exception:
        raise
    resumer.resume_scope(key, generation=grant.generation)
'''),
    ("verified_generation", True, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    generation = lease_store.verify_fencing(
        session, key, owner, grant.generation)
    resumer.resume_scope(key, generation=generation)
'''),
    ("key_reassigned_after_acquire", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    local_key = key
    local_key = other_key
    resumer.resume_scope(local_key,
                         generation=grant.generation)
'''),
    ("generation_arithmetic", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    resumer.resume_scope(key, generation=grant.generation + 0)
'''),
    ("generation_int_cast", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    resumer.resume_scope(key, generation=int(grant.generation))
'''),
    ("generation_getattr", False, '''
def build_services():
    grant = lease_store.acquire(session, key, owner)
    resumer.resume_scope(
        key, generation=getattr(grant, "generation"))
'''),
    ("fake_grant_construction", False, '''
from capitalguard.application.services.worker_lease import (
    LeaseGrant)


def build_services():
    grant = LeaseGrant()
    resumer.resume_scope(key, generation=grant.generation)
'''),
]

@pytest.mark.parametrize(
    "name,expected,boot_code", _GATE_CASES,
    ids=[case[0] for case in _GATE_CASES])
def test_generation_gate_analyzer_cases(
        tmp_path, name, expected, boot_code):
    src = tmp_path / "src"
    services = src / "capitalguard" / "application" / "services"
    services.mkdir(parents=True)
    (src / "capitalguard" / "__init__.py").write_text("")
    (src / "capitalguard" / "application"
     / "__init__.py").write_text("")
    (services / "__init__.py").write_text("")
    forwarding = name == "resume_all_forwarding"
    resume_all = '''
    def resume_all(self, keys, *, generations=None,
                   frontier_agg_id=None):
        for scope_key in keys:
            self.resume_scope(
                scope_key, generation=generations[scope_key],
                frontier_agg_id=frontier_agg_id)
''' if forwarding else '''
    def resume_all(self, keys, *, frontier_agg_id=None):
        for scope_key in keys:
            self.resume_scope(
                scope_key, frontier_agg_id=frontier_agg_id)
'''
    (services / "progress_resumer.py").write_text(
        "class BootProgressResumer:\n" + resume_all + '''
    def resume_scope(self, key, *, generation=None,
                     frontier_agg_id=None):
        pass
''')
    (services / "worker_lease.py").write_text('''
class LeaseGrant:
    generation = 1


class WorkerLeaseStore:
    def acquire(self, session, key, owner_id, **kwargs):
        return LeaseGrant()

    def renew(self, session, key, owner_id, generation):
        pass

    def verify_fencing(self, session, key, owner_id, generation):
        return generation
''')
    (services / "evaluation_checkpoint.py").write_text('''
class EvaluationCheckpointStore:
    def acquire(self, session, key):
        return 1

    def get(self, session, key):
        return None
''')
    (src / "capitalguard" / "boot.py").write_text(
        _GATE_CASE_HEADER + boot_code)
    graph = _Graph(src=src)
    roots = [("capitalguard.boot", "build_services")]
    reachable = graph.reachable(roots)
    proven, violations = _resumer_generation_gate(
        graph, reachable, roots)
    if expected:
        assert proven and not violations, (
            f"{name}: proven={proven} violations={violations}")
    else:
        assert violations, (
            f"{name}: gate accepted unproven wiring, "
            f"proven={proven}")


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
    if request.param == "postgresql":
        # Event log/heads/anchor are append-only (truncate is
        # blocked by trigger); reset the disposable schema by
        # drop/create instead.
        Base.metadata.drop_all(handle.engine, tables=TABLES)
    Base.metadata.create_all(handle.engine, tables=TABLES)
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
