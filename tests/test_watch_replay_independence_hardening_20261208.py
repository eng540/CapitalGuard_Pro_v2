"""Hardening of the #615 independence scan (Waffar's notes): (a) the marker may not be written by setattr, by an UPDATE .values(...) or
by any Python file outside src/capitalguard (scripts, ai_service, alembic data steps), found with the AST not a regex; (b) the
no-owner-notice pin is behavioural: a real terminal event through the shared _commit_and_dispatch sends nothing and queues nothing."""
import ast
import asyncio
import pathlib
from unittest.mock import AsyncMock

from tests.test_watch_replay_executor_20261208 import Prov, _full, _run, _state, _watch, life  # noqa: F401
from capitalguard.application.services import lifecycle_service as lm

ROOTS = ["src", "scripts", "ai_service", "alembic", "config", "chart_eval"]
MARK = "replay_marker_at"


def _pyfiles():
    for r in ROOTS:
        base = pathlib.Path(r)
        if base.exists():
            yield from (p for p in base.rglob("*.py") if "__pycache__" not in p.parts)


def _writes(tree):
    """Every way the column can be written: attribute assignment, setattr(x, 'replay_marker_at', ..), a keyword replay_marker_at=
    (update().values / UserTrade(...)), a dict key 'replay_marker_at' (values({...}) / update mappings)."""
    out = []
    for n in ast.walk(tree):
        if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            out += [n.lineno for t in targets if isinstance(t, ast.Attribute) and t.attr == MARK]
        if isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Name) and f.id == "setattr" and len(n.args) >= 2 and isinstance(n.args[1], ast.Constant) and n.args[1].value == MARK:
                out.append(n.lineno)
            out += [n.lineno for k in n.keywords if k.arg == MARK]
        if isinstance(n, ast.Dict):
            out += [n.lineno for k in n.keys if isinstance(k, ast.Constant) and k.value == MARK]
    return out


def test_the_marker_is_written_in_exactly_one_place_in_the_whole_repo_python():
    found = {}
    for p in _pyfiles():
        if p.suffix == ".py":
            hits = _writes(ast.parse(p.read_text(), filename=str(p)))
            if hits:
                found[str(p)] = hits
    assert list(found) == ["src/capitalguard/application/services/lifecycle_service.py"] and len(found["src/capitalguard/application/services/lifecycle_service.py"]) == 1, found


def test_the_scanner_itself_catches_every_write_shape():
    for code in ("t.replay_marker_at = 1", "setattr(t, 'replay_marker_at', 1)", "update(T).values(replay_marker_at=1)",
                 "update(T).values({'replay_marker_at': 1})", "T(replay_marker_at=1)"):
        assert _writes(ast.parse(code)), code
    assert not _writes(ast.parse("x = t.replay_marker_at\nif t.replay_marker_at is None: pass"))


def test_a_replay_cancel_sends_no_message_and_queues_no_notice(db_session, life, monkeypatch):
    sent = AsyncMock()
    notify = AsyncMock()
    life.notifier.send_private_text = sent
    life._notify_trade_event = notify
    seen = []
    orig = life._flush_follower_notices

    async def spy(session):
        seen.append(list(session.info.get(lm.FOLLOWER_NOTICES_KEY, [])))
        return await orig(session)

    life._flush_follower_notices = spy
    life._commit_and_dispatch = lm.LifecycleService._commit_and_dispatch.__get__(life)  # the REAL shared function, not the fixture's stub
    t = _watch(db_session, 94201)
    assert _run(life, t, Prov(_full(3)))["status"] == "ENDED"
    row, evs = _state(db_session, t)
    assert evs == ["WATCH_STOP_TOUCHED"] and seen and all(x == [] for x in seen)
    notify.assert_not_called()
    assert not life.notifier.method_calls or not any("send" in c[0] for c in life.notifier.method_calls)


def test_a_replay_marker_and_partial_also_send_nothing(db_session, life):
    notify = AsyncMock()
    life._notify_trade_event = notify
    life._commit_and_dispatch = lm.LifecycleService._commit_and_dispatch.__get__(life)
    a, b = _watch(db_session, 94202), _watch(db_session, 94203)
    assert _run(life, a, Prov(_full()))["status"] == "MARKED"
    assert _run(life, b, Prov(boom=True))["status"] == "PARTIAL"
    notify.assert_not_called()
    assert not any("send" in c[0] for c in life.notifier.method_calls)
