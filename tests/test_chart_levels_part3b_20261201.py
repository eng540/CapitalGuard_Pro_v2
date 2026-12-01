import asyncio
from datetime import datetime, timezone
from decimal import Decimal

from capitalguard.application.services import historical_ai_routing as r
from capitalguard.application.services.chart_levels_card import build_chart_levels_card, build_record_blobs, chart_levels_allowed_for
from capitalguard.application.services.chart_plausibility import evaluate_chart_plausibility, normalize_chart_asset

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
CL = {"asset": "BTCUSDT.P", "independent_routes": True, "levels": [
    {"price": "60000", "role": "entry", "level_class": "LABELED"},
    {"price": "58000", "role": "stop_loss", "level_class": "LABELED"},
    {"price": "63000", "role": "target", "level_class": "LABELED"}]}
REPLY = {"status": "success", "data": None, "chart_levels": CL}


class PS:
    def __init__(self, p): self.p = p
    async def get_cached_price(self, *a, **k): return self.p


def run(c): return asyncio.run(c)
def img(reply, **kw): return run(r.route_image(lambda: _co(reply), retry_delay=0, **kw))
async def _co(x): return x


def test_independence_line_follows_flag():  # 1
    plaus = {"status": "OK", "reference_price": "60000", "market": "Futures"}
    assert "قراءتان مستقلتان متفقتان: نعم" in build_chart_levels_card(CL, plaus)
    same = dict(CL, independent_routes=False)
    t = build_chart_levels_card(same, plaus)
    assert "قراءتان من نفس المسار" in t and "مستقلتان" not in t


def test_gate_out_of_list_is_non_signal(monkeypatch):  # 2 / 5
    monkeypatch.setenv("CHART_LEVELS_REVIEW_CHAT_IDS", "")
    assert not chart_levels_allowed_for(5)
    d = img(REPLY, chart_levels_allowed=chart_levels_allowed_for(5))
    assert d.outcome == r.NON_SIGNAL and d.failure_class == "AI_NO_SIGNAL" and d.image_result is None and not d.stage
    monkeypatch.setenv("CHART_LEVELS_REVIEW_CHAT_IDS", "5, 7")
    d = img(REPLY, chart_levels_allowed=chart_levels_allowed_for(5))
    assert d.outcome == r.CHART_LEVELS and not d.stage


def test_default_flag_off_equivalence():
    assert img(REPLY).outcome == r.NON_SIGNAL


def test_storage_isolation_no_trade_keys():  # 3 / 4
    lb, pb = build_record_blobs(CL, {"status": "OK", "out_of_band": []})
    def keys(o):
        if isinstance(o, dict):
            for k, v in o.items():
                yield k
                yield from keys(v)
        elif isinstance(o, list):
            for v in o:
                yield from keys(v)
    assert not set(keys(lb)) & {"entry", "stop_loss", "targets", "target", "side"}
    assert any(l["role_text"] == "entry" for l in lb["levels"])  # role words stay text values
    from capitalguard.infrastructure.db.models import ChartLevelsRecord
    cols = {c.name for c in ChartLevelsRecord.__table__.columns}
    assert not cols & {"entry", "stop_loss", "targets", "side"}


def test_asset_normalization():  # 4
    assert normalize_chart_asset("FET/USDT") == "FETUSDT"
    assert normalize_chart_asset("BTCUSDT.P") == "BTCUSDT"
    assert normalize_chart_asset("???") is None and normalize_chart_asset(None) is None


def test_plausibility_states_and_market_line():
    ok = run(evaluate_chart_plausibility(CL, NOW, price_service=PS(60500), now=NOW))
    assert ok["status"] == "OK" and ok["market"] == "Futures"
    t = build_chart_levels_card(CL, ok)
    assert "لا تعارض ظاهر مع السعر وقت المنشور" in t and "Futures" in t and "غير مؤكدة" in t and "verified" not in t.lower()
    bad = run(evaluate_chart_plausibility(CL, NOW, price_service=PS(20000), now=NOW))
    assert bad["status"] == "FLAGGED"
    old = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    assert run(evaluate_chart_plausibility(CL, old, price_service=PS(60000), now=NOW))["status"] == "UNVERIFIABLE"
    assert run(evaluate_chart_plausibility(dict(CL, asset="???"), NOW, price_service=PS(1), now=NOW))["status"] == "NO_ASSET"


def test_geometry_broken_flagged():
    cl = {"asset": "BTCUSDT", "levels": [
        {"price": "60000", "role": "entry", "level_class": "LABELED"},
        {"price": "61000", "role": "stop_loss", "level_class": "LABELED"},
        {"price": "62000", "role": "target", "level_class": "LABELED"}]}
    res = run(evaluate_chart_plausibility(cl, NOW, price_service=PS(60000), now=NOW))
    assert res["status"] == "FLAGGED" and res["geometry"] == "broken"


def test_header_numbers_seen_and_no_trade_levels():  # LOW 5
    t = build_chart_levels_card(CL, {"status": "OK", "reference_price": "60000", "market": "Futures"})
    assert "أرقام شوهدت على صورة شارت" in t and "غير مؤكدة" in t


def test_missing_timestamp_is_unverifiable():  # LOW 4
    res = run(evaluate_chart_plausibility(CL, None, price_service=PS(60000), now=NOW))
    assert res["status"] == "UNVERIFIABLE" and res["reason"] == "no_timestamp"
    assert "لا طابع زمني" in build_chart_levels_card(CL, res)


def test_idempotency_unique_key():  # MEDIUM 3
    from capitalguard.infrastructure.db.models import ChartLevelsRecord
    names = {c.name for c in ChartLevelsRecord.__table__.constraints if hasattr(c, "name")}
    assert "uq_chart_levels_records_chat_message" in names


def test_savepoint_rolls_back_only_the_record():  # reviewer: begin_nested, not session rollback
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from capitalguard.infrastructure.db.models.base import Base
    from capitalguard.infrastructure.db.models import ChartLevelsRecord
    from capitalguard.interfaces.telegram.historical_forwarding_handler import _write_chart_levels_record

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[ChartLevelsRecord.__table__])
    s = sessionmaker(bind=engine)()
    kw = dict(chat_id=5, message_id=1, telegram_user_id=9, levels_blob={"levels": []}, plausibility_blob={})
    assert _write_chart_levels_record(s, **kw) is True
    s.flush()
    # a pending sibling write in the same transaction must survive a duplicate conflict
    assert _write_chart_levels_record(s, **dict(kw, message_id=2)) is True
    assert _write_chart_levels_record(s, **kw) is False  # duplicate: savepoint rollback only
    s.flush()
    assert s.query(ChartLevelsRecord).count() == 2
    assert _write_chart_levels_record(s, **dict(kw, message_id=2)) is False
