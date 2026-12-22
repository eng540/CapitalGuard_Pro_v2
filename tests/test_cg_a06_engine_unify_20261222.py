"""CG-A06 wave 1: one database engine/Base, dead parallel paths deleted.

Diagnosis (audit 04/05, file:line on base 6af3dde9): three modules created
their own engine for the same database with conflicting connection arguments
(db/base.py pooler fix + pre-ping/recycle 1800; db/models/base.py none of
those; db/uow.py keepalives, no pooler fix, recycle 3600), two distinct
declarative ``Base`` registries, a shadowed ``db/models.py`` the ``models/``
package always wins over, a duplicate unimported ``models/channel.py``
Channel on the same ``channels`` table, and a ``CandleCache`` that production
instantiated but never read (key without interval: daily/minute collision).
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "src/capitalguard/infrastructure/db"


def test_one_engine_and_one_base_across_import_paths():
    from capitalguard.infrastructure.db import base as db_base
    from capitalguard.infrastructure.db import uow
    from capitalguard.infrastructure.db.models import base as models_base
    from capitalguard.infrastructure.db.models import Base as package_base

    assert models_base.engine is db_base.engine
    assert uow.engine is db_base.engine
    assert models_base.Base is db_base.Base is package_base
    assert models_base.SessionLocal is db_base.SessionLocal
    assert models_base.get_session is db_base.get_session
    # The real model metadata is the one registry (not an empty parallel one).
    assert "recommendations" in db_base.Base.metadata.tables
    assert "channels" in db_base.Base.metadata.tables


def test_only_one_create_engine_in_db_package():
    offenders = [
        str(p.relative_to(ROOT))
        for p in DB.rglob("*.py")
        if "create_engine(" in p.read_text()
    ]
    assert offenders == ["src/capitalguard/infrastructure/db/base.py"]


def test_session_semantics_preserved_on_the_shared_engine():
    from capitalguard.infrastructure.db import base as db_base
    from capitalguard.infrastructure.db import uow

    plain = db_base.SessionLocal()
    try:
        assert plain.get_bind() is db_base.engine
        assert plain.expire_on_commit is True
    finally:
        plain.close()
    scoped = uow.SessionScoped()
    try:
        assert scoped.get_bind() is db_base.engine
        assert scoped.expire_on_commit is False
    finally:
        uow.SessionScoped.remove()
    gen = db_base.get_session()
    session = next(gen)
    assert session.get_bind() is db_base.engine
    gen.close()


def test_dead_parallel_files_deleted():
    assert not (DB / "models.py").exists()  # shadowed by the models/ package
    assert not (DB / "models/channel.py").exists()  # duplicate Channel, never imported
    import capitalguard.infrastructure.db.models as models_pkg

    assert Path(models_pkg.__file__).name == "__init__.py"
    assert models_pkg.Channel.__tablename__ == "channels"


def test_dead_candle_cache_deleted_replay_journey_intact():
    import inspect

    from capitalguard.application.services import historical_market_replay_service as replay_mod

    assert not hasattr(replay_mod, "CandleCache")
    service = replay_mod.HistoricalMarketReplayService()
    assert not hasattr(service, "candle_cache")
    assert "candle_cache" not in inspect.signature(
        replay_mod.HistoricalMarketReplayService.__init__
    ).parameters


def test_connect_args_split_by_driver():
    from capitalguard.infrastructure.db.base import connect_args_for

    assert connect_args_for("sqlite:///./x.db") == {"check_same_thread": False}
    v3 = connect_args_for("postgresql+psycopg://u@h/db")
    assert v3["prepare_threshold"] is None and v3["keepalives"] == 1
    for url in ("postgresql+psycopg2://u@h/db", "postgresql://u@h/db", "postgres://u@h/db"):
        args = connect_args_for(url)
        assert "prepare_threshold" not in args, url
        assert args["keepalives"] == 1, url
