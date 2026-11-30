import contextlib, threading, time
from unittest.mock import MagicMock
import pytest
from capitalguard.application.services import alert_service as als
from capitalguard.application.services.alert_service import AlertService
class _St:
    def start(s,*a,**k): pass
    def stop(s): pass
class Repo:
    def __init__(s):
        s.db="1650"; s.gate=None; s.reached=threading.Event(); s.fail_after=False
    def list_all_active_triggers_data(s, session):
        snap=s.db
        if s.gate is not None:
            s.reached.set(); s.gate.wait(5); s.gate=None   # stale snapshot taken, apply delayed
        if s.fail_after and snap=="1700": raise ConnectionError("x")
        return [{"id":1,"item_type":"recommendation","asset":"ETHUSDT","market":"Futures","stop_loss":snap}]
def mk(mp):
    mp.setattr(als,"session_scope",contextlib.nullcontext); mp.setattr(als,"independent_read_session",contextlib.nullcontext); mp.setattr(als,"_REBUILD_RETRY_DELAYS",(0,0.05,0.05))
    r=Repo(); s=AlertService(MagicMock(),MagicMock(),r,MagicMock(),streamer=_St()); s.start()
    t=time.monotonic()+5
    while time.monotonic()<t and not (s.is_running() and getattr(s,'_bg_loop',None) is not None and s._bg_loop.is_running()): time.sleep(.02)
    assert s._bg_loop.is_running()
    assert s.schedule_rebuild_index(); time.sleep(.3); return s,r
def stop(s): return str(s.active_triggers["ETHUSDT:Futures"][0]["stop_loss"])
def race(mp, fail):
    s,r=mk(mp); assert stop(s)=="1650"
    r.gate=threading.Event(); r.reached.clear()
    assert s.schedule_rebuild_index()            # pre-commit rebuild reads 1650 and stalls
    assert r.reached.wait(3)
    r.db="1700"                                   # commit
    r.fail_after=fail
    assert s.apply_committed_stop("recommendation",1,"1700")
    assert s.schedule_rebuild_index()            # post-commit rebuild queued behind
    r.gate.set()                                  # stale apply happens now
    time.sleep(.15); mid=stop(s)
    time.sleep(1.0); end=stop(s); s.stop(); return mid,end
def test_race_post_commit_ok(monkeypatch):
    mid,end=race(monkeypatch,False); print("OK",mid,end); assert end=="1700"
def test_race_post_commit_fails(monkeypatch):
    mid,end=race(monkeypatch,True); print("FAIL",mid,end); assert end=="1700"
