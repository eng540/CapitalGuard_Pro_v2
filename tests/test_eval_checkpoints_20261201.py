import asyncio
import json
from types import SimpleNamespace
from capitalguard.application.services.eval_checkpoints import Checkpoints,recovery_ids


class Msg:
    def __init__(self,fail=False):self.documents=[];self.fail=fail
    async def reply_document(self,document,**kwargs):
        if self.fail:raise RuntimeError('fake')
        self.documents.append(json.loads(document.getvalue()))


def test_nonblocking_coalesced_cumulative_snapshot_and_header():
    async def run():
        msg=Msg()
        c=Checkpoints(msg,'j1',list(map(str,range(35)))).start()
        rows=[]
        for i in range(30):
            rows.append({'id':str(i),'status':'READ','reading':None})
            c.submit(rows)
        assert not msg.documents  # submit has not yielded to sender/network
        await c.close()
        assert len(msg.documents)==1 and len(msg.documents[0]['results'])==30
        assert msg.documents[0]['header']['job_id']=='j1'
        assert recovery_ids(msg.documents[0])==list(map(str,range(30,35)))
    asyncio.run(run())


def test_timer_and_failed_sender_never_abort_reading():
    async def run():
        msg=Msg(True)
        c=Checkpoints(msg,'j2',['1'],seconds=.005).start()
        c.submit([{'id':'1','status':'PENDING'}])
        await asyncio.sleep(.02)
        assert c.failures==1
        c.submit([{'id':'1','status':'READ'},{'id':'2','status':'PENDING'}])
        await c.close()
        assert c.failures==2
    asyncio.run(run())


def test_recovery_includes_pending_and_unread_in_input_order():
    snapshot={'header':{'input_ids':['c','b','a','d']},'results':[{'id':'b','status':'PENDING'},{'id':'a','status':'READ'},{'id':'d','status':'NOT_EVALUATED'}]}
    assert recovery_ids(snapshot)==['c','b','d']


def test_admin_group_refused_before_parse(monkeypatch):
    from capitalguard.interfaces.telegram import admin_commands as A
    monkeypatch.setattr(A,'_is_admin',lambda _:True)
    u=SimpleNamespace(effective_chat=SimpleNamespace(id=1,type='supergroup'))
    asyncio.run(A.extract_eval_cmd(u,None))


def test_checkpoint_never_includes_raw_source_top_level():
    c=Checkpoints(Msg(),'j',['1'])
    c.submit([{'id':'1','status':'READ','text':'DO-NOT-SEND','source_text':'DO-NOT-SEND'}])
    assert 'DO-NOT-SEND' not in json.dumps(c.snapshot())


def test_nested_evidence_excluded_and_slow_sender_does_not_block_submit():
    async def run():
        entered=asyncio.Event()
        release=asyncio.Event()
        class Slow(Msg):
            async def reply_document(self,**kwargs):
                entered.set()
                await release.wait()
                await super().reply_document(**kwargs)
        m=Slow()
        c=Checkpoints(m,'slow',list(map(str,range(20))),every=1).start()
        c.submit([{'id':'0','status':'READ','reading':{'entries':[{'price':'1','evidence':'PRIVATE'}]}}])
        await entered.wait()
        c.submit([{'id':str(i),'status':'PENDING'} for i in range(20)])
        assert len(c.rows)==20 and c._task is not None
        release.set()
        await c.close()
        assert 'PRIVATE' not in json.dumps(m.documents)
        assert len(m.documents[-1]['results'])==20
    asyncio.run(run())
