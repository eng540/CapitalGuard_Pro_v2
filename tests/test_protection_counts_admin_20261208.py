"""/protection_counts: admin-only, read-only COUNTS of ACTIVE recommendations by profit-stop mode. No ids, no users."""
import inspect
from decimal import Decimal as D

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.historical_inspect_service import protection_counts
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum, User
from capitalguard.infrastructure.db.models.base import Base


def _s():
    e = create_engine("sqlite://")
    Base.metadata.create_all(e)
    s = sessionmaker(bind=e)()
    u = User(telegram_user_id=555123)
    s.add(u)
    s.flush()
    s.uid = u.id
    return s


def _rec(s, side="LONG", sl="90", entry="100", status=RecommendationStatusEnum.ACTIVE, mode="NONE", active=False, be=None):
    s.add(Recommendation(analyst_id=s.uid, asset="ETHUSDT", side=side, entry=D(entry), stop_loss=D(sl), targets=[{"price": "110"}],
                         status=status, market="Futures", profit_stop_mode=mode, profit_stop_active=active, break_even_after_profit_pct=be))


def test_counts_by_mode_break_even_and_stop_already_beyond_entry():
    s = _s()
    _rec(s, mode="TRAILING", active=True)                          # trailing, stop below entry
    _rec(s, mode="TRAILING", active=True, sl="101")                # LONG stop already above entry
    _rec(s, side="SHORT", sl="95", entry="100", mode="TRAILING", active=True)   # SHORT stop already below entry
    _rec(s, mode="FIXED", active=True, be=D("1"))
    _rec(s, mode="FIXED", active=True, sl="100")                   # LONG stop exactly at entry: counts (>=)
    _rec(s, side="SHORT", sl="100", entry="100", mode="FIXED", active=True)   # SHORT stop exactly at entry: counts (<=)
    _rec(s, mode="TRAILING", active=False)                         # protection off: not counted
    _rec(s, mode="TRAILING", active=True, status=RecommendationStatusEnum.CLOSED)   # closed: not counted
    _rec(s)                                                        # plain active
    s.commit()
    out = protection_counts(s)
    assert "صفقات ACTIVE: 8، بحماية فعّالة: 6" in out
    assert "FIXED=3، TRAILING=3" in out
    assert "بقاعدة break-even: 1" in out
    assert "LONG=2، SHORT=2" in out
    assert "555123" not in out and "#" not in out


def test_empty_database():
    out = protection_counts(_s())
    assert "صفقات ACTIVE: 0، بحماية فعّالة: 0" in out and "حسب الوضع: -" in out


def test_registered_admin_only_and_read_only():
    from capitalguard.interfaces.telegram import admin_commands as a
    assert 'CommandHandler("protection_counts", protection_counts_cmd, filters=admin_filter)' in inspect.getsource(a) or \
        'CommandHandler("protection_counts", a.protection_counts_cmd, filters=admin_filter)' in inspect.getsource(a)
    body = inspect.getsource(a.protection_counts_cmd)
    assert "_is_admin(update.effective_chat.id)" in body and ".add(" not in body and ".commit(" not in body
    svc = inspect.getsource(protection_counts)
    assert all(w not in svc for w in (".add(", ".commit(", ".delete(", ".update(", ".execute("))
