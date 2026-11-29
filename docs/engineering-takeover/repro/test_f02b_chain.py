from datetime import datetime, timezone, timedelta
from decimal import Decimal as D
from sqlalchemy import select
from capitalguard.config import settings
from capitalguard.application.services.historical_market_replay_service import MarketCandle
from capitalguard.application.services.web_command_service import WebCommandService
from capitalguard.application.services.historical_reputation_service import HistoricalReputationService
from capitalguard.infrastructure.db.models import HistoricalSignalEvent, HistoricalMarketEvidence
from capitalguard.infrastructure.market import historical_ohlcv_provider as prov
from tests.test_historical_market_replay_service import _reviewed_batch_signal

def test_chain(db_session, monkeypatch):
    tg = 97777
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", str(tg))
    batch, sig = _reviewed_batch_signal(db_session, tg)
    sig.targets = [{'price':'110','close_percent':100}]; db_session.flush()
    d0 = sig.decision_timestamp
    print("SIGNAL", sig.side, sig.entry, sig.stop_loss, sig.targets, "decision", d0)
    def C(h, o, hi, lo, c): return MarketCandle("BTCUSDT","Futures", d0 + timedelta(hours=h), D(o), D(hi), D(lo), D(c), D(1), "gap-chain-test")
    # hour +2 candle MISSING (price would have crashed through the stop 90 there)
    candles = [C(0,"100","100.5","99","100"), C(1,"100","105","95","104"), C(3,"104","125","100","124")]
    def fake_fetch(self, **kw): return candles, "TEST_ENDPOINT"
    monkeypatch.setattr(prov.BinanceHistoricalOhlcvProvider, "fetch", fake_fetch)
    out = WebCommandService().replay_historical_signal_from_binance(db_session, actor_telegram_id=tg, signal_id=sig.id, start=d0, end=d0+timedelta(hours=4), interval="1h", limit=1500, idempotency_key="chain-gap-1")
    print("WEB RESPONSE", out)
    evs = db_session.execute(select(HistoricalSignalEvent).where(HistoricalSignalEvent.signal_id==sig.id)).scalars().all()
    print("EVENTS", sorted((e.event_type, e.replay_status) for e in evs))
    ev=db_session.execute(select(HistoricalMarketEvidence).where(HistoricalMarketEvidence.signal_id==sig.id)).scalars().first(); print("EVIDENCE columns with coverage/gap:", {k:getattr(ev,k,None) for k in dir(ev) if ("cover" in k or "gap" in k) and not k.startswith("_")}, "| metadata_json:", ev.metadata_json)
    print("MARKET_EVIDENCE rows", len(db_session.execute(select(HistoricalMarketEvidence).where(HistoricalMarketEvidence.signal_id==sig.id)).scalars().all()), "(any coverage field?)")
    s = HistoricalReputationService.summarize(db_session)
    print("REPUTATION winning", s.winning_signals, "losing", s.losing_signals, "pnl_sum_percent", s.pnl_sum_percent, "win_rate", s.win_rate_percent, "verified_events", s.verified_replay_events)
