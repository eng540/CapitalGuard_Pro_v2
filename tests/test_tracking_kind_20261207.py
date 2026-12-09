"""M1a (Smart Forwarding): `tracking_kind` on user_trades. NULL (every legacy row) and 'PERSONAL' are portfolio trades;
only an explicit 'WATCH' is outside the portfolio. Nothing writes 'WATCH' yet; these tests put such rows in by hand and
pin every portfolio query site (inventory in the PR text) plus the tracking-engine site that must still see them."""
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select

from capitalguard.application.services.entitlement_service import EntitlementService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum, WatchedChannel
from capitalguard.infrastructure.db.performance_repository import PerformanceRepository
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

NOW = datetime.now(timezone.utc)


def _user(db_session, tid):
    u = UserRepository(db_session).find_or_create(telegram_id=tid, first_name="T")
    u.is_active = True
    return u


def _trade(db_session, user, *, kind, status, pnl=None, activated=None, channel=None, asset="BTCUSDT"):
    t = UserTrade(user_id=user.id, asset=asset, side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                  targets=[{"price": "105", "close_percent": 100.0}], status=status, pnl_percentage=pnl,
                  activated_at=activated, watched_channel_id=channel.id if channel else None, tracking_kind=kind)
    db_session.add(t)
    return t


def _matrix(db_session, tid=88801):
    """legacy NULL + PERSONAL are the two portfolio kinds; the WATCH twin of each shape carries poison values."""
    user = _user(db_session, tid)
    ch = WatchedChannel(user_id=user.id, telegram_channel_id=tid + 1, channel_title="C", is_active=True)
    db_session.add(ch)
    db_session.flush()
    for kind, pnl in ((None, Decimal("10")), ("PERSONAL", Decimal("20")), ("WATCH", Decimal("-500"))):
        _trade(db_session, user, kind=kind, status=UserTradeStatusEnum.CLOSED, pnl=pnl, activated=NOW, channel=ch)
    for kind in (None, "PERSONAL", "WATCH"):
        _trade(db_session, user, kind=kind, status=UserTradeStatusEnum.ACTIVATED, activated=NOW, channel=ch, asset="ETHUSDT")
    db_session.commit()
    return user, ch


def test_column_is_nullable_and_a_legacy_insert_leaves_it_null(db_session):
    assert UserTrade.__table__.c.tracking_kind.nullable is True
    assert UserTrade.__table__.c.tracking_kind.default is None and UserTrade.__table__.c.tracking_kind.server_default is None
    user = _user(db_session, 88790)
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=Decimal("1"), stop_loss=Decimal("0.9"),
                  targets=[{"price": "2", "close_percent": 100.0}], status=UserTradeStatusEnum.WATCHLIST)
    db_session.add(t)
    db_session.commit()
    assert t.tracking_kind is None and t.is_personal is True


def test_is_personal_in_python_and_in_sql(db_session):
    user, _ = _matrix(db_session, 88791)
    rows = db_session.execute(select(UserTrade).where(UserTrade.user_id == user.id)).scalars().all()
    assert {(r.tracking_kind, r.is_personal) for r in rows} == {(None, True), ("PERSONAL", True), ("WATCH", False)}
    kinds = db_session.execute(select(UserTrade.tracking_kind).where(UserTrade.user_id == user.id, UserTrade.is_personal)).scalars().all()
    assert sorted(k or "" for k in kinds) == ["", "", "PERSONAL", "PERSONAL"]


def test_performance_repository_never_counts_a_watch_item(db_session):
    user, _ = _matrix(db_session, 88792)
    repo = PerformanceRepository(db_session)
    closed = repo.get_closed_activated_trades_for_user(user.id)
    assert sorted(float(t.pnl_percentage) for t in closed) == [10.0, 20.0]
    funnel = repo.get_trader_funnel_metrics(user.id)
    assert funnel["total_logged"] == 4 and funnel["activated"] == 4 and funnel["closed_activated"] == 2
    summary = repo.get_activated_portfolio_summary(user.id)
    assert summary["total_trades"] == 2 and Decimal(summary["total_loss"]) == Decimal("0")
    assert Decimal(summary["total_profit"]) == Decimal("30")


def test_open_trades_and_channel_summary_exclude_watch(db_session):
    user, ch = _matrix(db_session, 88793)
    repo = RecommendationRepository()
    open_kinds = [t.tracking_kind for t in repo.get_open_trades_for_trader(db_session, user.id)]
    assert sorted(k or "" for k in open_kinds) == ["", "PERSONAL"]
    summary = repo.get_watched_channels_summary(db_session, user.id)
    assert [s["count"] for s in summary if s["id"] == ch.id] == [2]


def test_plan_meter_does_not_count_a_watch_item(db_session):
    user, _ = _matrix(db_session, 88794)
    assert EntitlementService().active_tracked_recs_used(db_session, user.id) == 2


def test_the_tracking_engine_still_loads_watch_items(db_session):
    """A WATCH item must be tracked live (price, triggers); only the portfolio/stat queries exclude it."""
    user, _ = _matrix(db_session, 88795)
    triggers = RecommendationRepository().list_all_active_triggers_data(db_session)
    mine = [t for t in triggers if t.get("item_type") == "user_trade" and t.get("user_db_id") == user.id]
    assert len(mine) == 3, "the three open rows (legacy, PERSONAL, WATCH) are all tracked"


def test_the_migration_is_one_nullable_column_chained_to_the_single_head():
    import re
    from pathlib import Path
    text = Path("alembic/versions/20261207b_add_tracking_kind.py").read_text()
    assert 'down_revision = "20261207_add_leverage_x"' in text
    assert re.findall(r"add_column\(", text) == ["add_column("] and "nullable=True" in text
    assert "server_default" not in text and "execute(" not in text, "no default and no backfill"
    heads = [p for p in Path("alembic/versions").glob("*.py") if '"20261207b_add_tracking_kind"' in p.read_text() and "down_revision" in p.read_text()]
    others = [p for p in Path("alembic/versions").glob("*.py") if 'down_revision = "20261207_add_leverage_x"' in p.read_text()]
    assert len(others) == 1, "one child of the previous head: no second head"


def _svc():
    from capitalguard.application.services.trade_service import TradeService
    svc = TradeService.__new__(TradeService)
    svc.repo = RecommendationRepository()
    return svc


def test_direct_input_count_in_channel_summary_excludes_watch(db_session):
    user = _user(db_session, 88796)
    for kind in (None, "PERSONAL", "WATCH"):
        _trade(db_session, user, kind=kind, status=UserTradeStatusEnum.ACTIVATED, activated=NOW)
    db_session.commit()
    summary = RecommendationRepository().get_watched_channels_summary(db_session, user.id)
    assert [s["count"] for s in summary if s["id"] == "direct"] == [2]


def test_history_for_user_excludes_a_closed_watch_item(db_session):
    user = _user(db_session, 88797)
    _trade(db_session, user, kind=None, status=UserTradeStatusEnum.CLOSED, pnl=Decimal("5"), activated=NOW, asset="AAAUSDT")
    _trade(db_session, user, kind="WATCH", status=UserTradeStatusEnum.CLOSED, pnl=Decimal("-9"), activated=NOW, asset="WWWUSDT")
    db_session.commit()
    assets = [e.asset.value for e in _svc().get_history_for_user(db_session, "88797")]
    assert assets == ["AAAUSDT"]


def test_recent_assets_list_excludes_a_watch_only_asset(db_session):
    user = _user(db_session, 88798)
    _trade(db_session, user, kind=None, status=UserTradeStatusEnum.ACTIVATED, activated=NOW, asset="AAAUSDT")
    _trade(db_session, user, kind="WATCH", status=UserTradeStatusEnum.WATCHLIST, asset="WWWUSDT")
    db_session.commit()
    assets = _svc().get_recent_assets_for_user(db_session, "88798", limit=2)
    assert "AAAUSDT" in assets and "WWWUSDT" not in assets


def test_trader_recommendation_list_excludes_a_watch_item(db_session, monkeypatch):
    import asyncio
    from contextlib import contextmanager
    from types import SimpleNamespace
    from capitalguard.interfaces.api.routers import webapp
    user = _user(db_session, 88799)
    _trade(db_session, user, kind=None, status=UserTradeStatusEnum.ACTIVATED, activated=NOW, asset="AAAUSDT")
    _trade(db_session, user, kind="WATCH", status=UserTradeStatusEnum.WATCHLIST, asset="WWWUSDT")
    db_session.commit()

    @contextmanager
    def _scope():
        yield db_session

    monkeypatch.setattr(webapp, "session_scope", _scope)
    monkeypatch.setattr(webapp, "require_core_service_key", lambda *_: None)
    req = SimpleNamespace(headers={})
    out = asyncio.run(webapp.get_trader_recommendation_read_model(88799, req))
    text = repr(out)
    assert "AAAUSDT" in text and "WWWUSDT" not in text


# ---- structure guards (source-text/AST tests: weak by nature, declared in the PR) ----
import ast
from pathlib import Path

SRC = Path("src/capitalguard")
_ENUMS = {"RecommendationStatusEnum", "UserTradeStatusEnum"}


def _status_enum_writes(root=SRC):
    """(file, line) of every `x.status = <...Enum...>` assignment in src, plus `status=<...Enum...>` keywords in constructors."""
    hits = []
    for p in root.rglob("*.py"):
        tree = ast.parse(p.read_text())
        for n in ast.walk(tree):
            if isinstance(n, ast.Assign) and any(isinstance(t, ast.Attribute) and t.attr == "status" for t in n.targets):
                if any(isinstance(x, ast.Name) and x.id in _ENUMS for x in ast.walk(n.value)):
                    hits.append((p.as_posix(), n.lineno, "assign"))
            if isinstance(n, ast.keyword) and n.arg == "status":
                if any(isinstance(x, ast.Name) and x.id in _ENUMS for x in ast.walk(n.value)):
                    hits.append((p.as_posix(), n.value.lineno, "birth"))
    return hits


def test_recommendation_and_trade_status_is_written_only_by_lifecycle_and_the_birth_sites():
    hits = _status_enum_writes()
    assigns = {h[0].split("src/capitalguard/")[1] for h in hits if h[2] == "assign"}
    births = {h[0].split("src/capitalguard/")[1] for h in hits if h[2] == "birth"}
    assert assigns <= {"application/services/lifecycle_service.py"}, assigns
    assert births <= {"application/services/creation_service.py", "application/services/lifecycle_service.py"}, births


def test_status_write_guard_would_catch_a_stray_writer(tmp_path):
    """The scanner itself: a file that assigns a status enum is reported."""
    bad = tmp_path / "capitalguard" / "x.py"
    bad.parent.mkdir()
    bad.write_text("def f(t):\n    t.status = UserTradeStatusEnum.CLOSED\n")
    assert [h[2] for h in _status_enum_writes(tmp_path)] == ["assign"]


def test_user_trade_creation_from_forwarding_has_exactly_the_approved_callers():
    callers = set()
    for p in SRC.rglob("*.py"):
        for n in ast.walk(ast.parse(p.read_text())):
            if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "create_trade_from_forwarding_async":
                callers.add(p.as_posix().split("src/capitalguard/")[1])
    # trade_service.py is the thin wrapper (it forwards to creation_service); the three real callers sit beside it, and (M3) the WATCH writer inside creation_service itself (status/kind are constants).
    assert callers == {"interfaces/telegram/forward_parsing_handler.py", "interfaces/telegram/log_handler.py",
                       "application/services/web_command_service.py", "application/services/trade_service.py",
                       "application/services/creation_service.py",
                       "interfaces/telegram/historical_forwarding_handler.py"}   # M3 PR-1: _personal_press, only after the ContinuumHandoffGate refusal return (pinned in test_gate_callers_20261209)
