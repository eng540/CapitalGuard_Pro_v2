import asyncio
import json
import logging
from contextlib import asynccontextmanager, contextmanager

import httpx
import pytest
from sqlalchemy.exc import OperationalError
from capitalguard.application.services import native_stage_b_spot_live as live
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_pg_stage_b_native_evaluator import _accept, _events

class Gate:
    def claim(self): return 'synthetic-claim'
    def begin_observation(self, claim): return claim=='synthetic-claim'
    def finish(self, claim, delay): return claim=='synthetic-claim' and delay>=60

@pytest.mark.parametrize('scenario', ('receipt_mismatch','evicted','gap','first_above','wrong_pair','writer_refused', 'writer_rollback', 'commit_ack_lost', 'qualified_cross', 'qualified_touch'))
def test_fault_diagnosis(factory, monkeypatch, caplog, scenario):
    rid=_accept(factory,paper=True)
    with factory.begin() as s:
        by=s.get(Recommendation,rid); by.is_shadow=False; rev=by.native_acceptance_revision
    rollback_raised=[]; refuse=[False]; rejected_claim=[]; stage_state={'phase':0}
    @contextmanager
    def reads():
        with factory() as s: yield s
    @contextmanager
    def writes():
        activated = False
        with factory.begin() as s:
            yield s
            activated = any(isinstance(o, Recommendation) and (o.native_entry_progress or {}).get('acceptance_order')
                            for o in s.dirty)
            if scenario == 'writer_rollback' and activated:
                rollback_raised.append(True)
                raise OperationalError('synthetic pre-commit rollback', {}, Exception('fixture'))
        if scenario == 'commit_ack_lost' and activated:
            raise OperationalError('synthetic lost acknowledgement', {}, Exception('fixture'))
    def fence(session, claim):
        assert claim=='synthetic-claim'
        if refuse[0]: rejected_claim.append(True)
        return not refuse[0]
    dispatch=NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(),None),reads,writes,paper_analyst=3696045,writer_fence=fence)
    owner=live.LiveSpotEvidenceOwner(Gate(), dispatch)
    def tick(seq, price, pair='BTCUSDT'):
        return {'t':seq,'p':price,'s':pair,'T':1797182130123000+seq,'e':'trade'}
    first=[tick(9,'99'),tick(10,'99')]
    rest=[tick(9,'99'),tick(10,'99'),tick(11,'99'), tick(12,'101')]
    second=[rest[-2], rest[-1], tick(13,'102')]
    if scenario=='first_above': rest[2]=second[0]=tick(11,'101')
    if scenario=='qualified_touch': rest[2]=second[0]=tick(11,'100')
    if scenario=='wrong_pair': second[0]=tick(11,'99','ETHUSDT')
    if scenario=='receipt_mismatch': rest[2]=tick(11,'98')
    if scenario=='gap': rest.pop(1)
    if scenario=='evicted':
        rest=[tick(i,'99' if i<510 else '101') for i in range(11,511)]
        second=[rest[-2],rest[-1],tick(511,'102')]
    @asynccontextmanager
    async def connect(url,**opts):
        assert url==live.WS
        it=iter(first if stage_state['phase']==0 else second)
        class Socket:
            async def recv(self):
                v=next(it,None)
                if v is None: raise TimeoutError
                return json.dumps(v)
        socket = Socket()
        socket.closed = False
        try:
            yield socket
        finally:
            socket.closed = True
    def mock_rest(request):
        assert request.method=='GET' and request.url.params['symbol']=='BTCUSDT'
        requested=first if stage_state['phase']==0 else rest
        return httpx.Response(200,json=[{'id':v['t'],'price':v['p'],'time':v['T']} for v in requested])
    monkeypatch.setattr(live.websockets,'connect',connect)
    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock_rest),trust_env=False) as client:
            assert await owner.probe_once(client)
            with factory() as s:
                assert s.get(Recommendation,rid).native_entry_progress['sequence_fence']['point']['sequence']==10
            stage_state['phase']=1; refuse[0]=scenario=='writer_refused'
            assert await owner.probe_once(client) == (scenario not in ('receipt_mismatch','wrong_pair','gap','writer_rollback','commit_ack_lost'))
    with caplog.at_level(logging.INFO, logger=live._log.name):
        asyncio.run(exercise())
    counted = [row.message for row in caplog.records if 'native_spot observation counted' in row.message]
    assert len(counted) == 2
    terminal = counted[-1]
    expected_label = {
        'receipt_mismatch': 'receipt=ws_rest_unverified', 'evicted': 'fence_outside_page',
        'gap': 'receipt=ws_rest_unverified', 'first_above': 'entry_match=no_eligible_entry',
        'wrong_pair': 'receipt=ws_rejected', 'writer_refused': 'write=fence_refused',
        'writer_rollback': 'sql_unconfirmed', 'commit_ack_lost': 'sql_unconfirmed', 'qualified_cross': 'entry_match=ordered_cross_staged',
        'qualified_touch': 'entry_match=exact_touch_staged',
    }[scenario]
    assert expected_label in terminal
    if scenario in ('writer_rollback', 'commit_ack_lost'):
        assert 'match=0 result=observation_unconfirmed finish=not_attempted receipt=verified+unconfirmed' in terminal
    assert ('activation_commit_confirmed' in terminal) == scenario.startswith('qualified')
    assert 'synthetic-claim' not in terminal and rev not in terminal
    assert '1797182130123' not in terminal
    state, _, effects=_events(factory,rid)
    with factory() as s: progress=s.get(Recommendation,rid).native_entry_progress
    qualified = scenario.startswith('qualified') or scenario == 'commit_ack_lost'
    assert (state==RecommendationStatusEnum.ACTIVE)==qualified
    assert bool(effects)==qualified and ('acceptance_order' in progress)==qualified
    if qualified:
        assert len(effects)==1 and effects[0]['revision']==rev and effects[0]['sequence']==(11 if scenario=='qualified_touch' else 12)
        assert progress['acceptance_order']['effect']=={'event':'ACTIVATED','sequence':effects[0]['sequence']}
    assert bool(rollback_raised)==(scenario=='writer_rollback')
    assert bool(rejected_claim)==(scenario=='writer_refused')
    if scenario in ('receipt_mismatch','wrong_pair','gap','evicted','writer_refused'):
        assert set(progress)=={'sequence_fence'}
    if scenario in ('writer_rollback','first_above'):
        assert 'cut' in progress and progress['checkpoint'] is None
