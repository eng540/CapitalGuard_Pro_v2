import asyncio, json
from datetime import timedelta
from decimal import Decimal as D
from sqlalchemy import select
from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService, MarketCandle
from capitalguard.application.services.historical_signal_materialization_service import HistoricalSignalMaterializationService
from capitalguard.application.services.alert_service import AlertService
from capitalguard.infrastructure.db.models import HistoricalSignalMaterialization, RecommendationStatusEnum
from tests.test_historical_signal_materialization_service import accepted_g5_draft

class FP:
    def __init__(s,c): s.c=c
    def fetch(s,**k): return s.c,"fake://klines"

class FakeLC:
    def __init__(s): s.calls=[]
    async def process_activation_event(s,i): s.calls.append(("ACTIVATED",i))
    async def process_invalidation_event(s,i): s.calls.append(("INVALIDATED",i))
    async def process_tp_hit_event(s,i,n,p): s.calls.append((f"TP{n}",str(p)))

def live_events(side, entry, sl, tps, series):
    a=AlertService.__new__(AlertService); a.lifecycle_service=FakeLC()
    trig=dict(id=1,status=RecommendationStatusEnum.PENDING,side=side,entry=D(entry),stop_loss=D(sl),targets=[{"price":str(t)} for t in tps],processed_events=set(),item_type="recommendation")
    out=[]
    for i,(hi,lo) in enumerate(series):
        n=len(a.lifecycle_service.calls)
        acts=asyncio.run(a._evaluate_core_triggers(trig,D(hi),D(lo)))
        for c in a.lifecycle_service.calls[n:]:
            out.append((i,c[0]))
            if c[0]=="ACTIVATED": trig["status"]=RecommendationStatusEnum.ACTIVE; trig["processed_events"].add("ACTIVATED")
            if c[0].startswith("TP"): trig["processed_events"].add(c[0]+"_HIT")
        for ac in acts: out.append((i,ac.reason)); return out
    return out

def run_case(db_session, name, side, entry, sl, tps, series):
    draft,_=accepted_g5_draft(db_session)
    sig=HistoricalSignalMaterializationService().materialize(db_session,draft_id=draft.id)
    br=db_session.execute(select(HistoricalSignalMaterialization).where(HistoricalSignalMaterialization.signal_id==sig.id)).scalar_one()
    sig.side=side; sig.entry=D(entry); sig.stop_loss=D(sl); sig.targets=[{"price":str(t),"close_percent":100 if i==len(tps)-1 else 0} for i,t in enumerate(tps)]
    t0=sig.decision_timestamp
    def mk(i,hi,lo):
        hi=D(str(hi)); lo=D(str(lo)); mid=(hi+lo)/2
        return MarketCandle(asset=sig.asset,market=sig.market,open_time=t0+timedelta(minutes=i),open=mid,high=hi,low=lo,close=mid,volume=D(1),data_source="fake")
    candles=[mk(i,hi,lo) for i,(hi,lo) in enumerate(series)]
    res=HistoricalMarketReplayService().replay_g6(db_session,signal_id=sig.id,materialization_id=br.id,start=t0,replay_end=t0+timedelta(minutes=len(series)),interval="1m",provider=FP(candles))
    rep=[(e.event_timestamp.isoformat()[11:16],e.event_type) for e in res["events"]]
    live=live_events(side,entry,sl,tps,series)
    print(json.dumps(dict(case=name,side=side,asset=sig.asset,entry=entry,sl=sl,tps=tps,series_hi_lo=series,start_status="PENDING",
        live=live,g6_status=res["status"],g6_coverage=res["coverage"].status.value,g6_events=rep,t0=t0.isoformat()[11:16]),default=str))

def test_xpath_A(db_session):
    s=[(101,99),(101,99),(100,97.5),(103,99),(106,102),(106,104)]
    run_case(db_session,"A_LONG_limit_pullback","LONG","98","95",["105"],s)

def test_xpath_B(db_session):
    run_case(db_session,"B_LONG_entry_above_market","LONG","110","95",["115"],[(101,99)]*3+[(111,100),(116,109)])

def test_xpath_C(db_session):
    run_case(db_session,"C_LONG_never_pulls_back_to_entry","LONG","98","95",["105"],[(101,99),(102,99.5),(104,100),(106,103)])

def test_xpath_D(db_session):
    run_case(db_session,"D_SHORT_entry_below_market","SHORT","90","105",["85"],[(101,99),(100,97),(99,96),(98,94),(95,84)])
