"""Ephemeral nonblocking eval checkpoints. No source text, no auto-resume/durability claim."""
import asyncio
import copy
import io
import json
import logging

log = logging.getLogger(__name__)


def _without_source(value):
    if isinstance(value, dict):
        return {k:_without_source(v) for k,v in value.items()
                if k not in {"text", "source_text", "evidence", "feedback", "raw_text"}}
    if isinstance(value, list):
        return [_without_source(v) for v in value]
    return value


def recovery_ids(snapshot):
    """Manual rerun candidates, preserving input order, with no source texts."""
    rows = {str(r['id']):r for r in snapshot.get('results',[])}
    ids = snapshot.get('header',{}).get('input_ids',[])
    return [i for i in ids if i not in rows or rows[i]['status'] in {'PENDING','NOT_EVALUATED'}]


class Checkpoints:
    def __init__(self, message, job_id, input_ids, every=10, seconds=300, timeout=30):
        self.message, self.job_id = message,job_id
        self.input_ids = list(map(str,input_ids))
        self.every,self.seconds,self.timeout = every,seconds,timeout
        self.rows=[]
        self.sent=self.failures=0
        self._version=self._last=0
        self._event=asyncio.Event()
        self._closed=False
        self._task=None

    def start(self):
        self._task=asyncio.create_task(self._worker())
        return self

    def submit(self, rows):
        # evaluate's rows are already source/evidence-free. Copy protects cumulative snapshot consistency.
        allowed = {"id", "status", "attempts", "failures", "reading", "error"}
        self.rows=copy.deepcopy(_without_source([{k:v for k,v in row.items() if k in allowed} for row in rows]))
        self._version=len(rows)
        if self._version-self._last>=self.every:
            self._event.set()

    def snapshot(self):
        return {'header':{'job_id':self.job_id,'input_ids':self.input_ids,'ephemeral':True},'results':self.rows}

    async def _send(self):
        version=self._version
        if not version or version==self._last:
            return
        snapshot=copy.deepcopy(self.snapshot())
        try:
            data=json.dumps(snapshot,ensure_ascii=False,separators=(',',':')).encode()
            await asyncio.wait_for(self.message.reply_document(document=io.BytesIO(data),
                filename='extracteval_checkpoint_'+self.job_id+'.json',do_quote=True),timeout=self.timeout)
            self.sent+=1
        except Exception as exc:
            self.failures+=1
            log.warning('extract eval checkpoint delivery failed (%s), count=%d',type(exc).__name__,self.failures)
        finally:
            self._last=version

    async def _worker(self):
        while not self._closed:
            try:
                await asyncio.wait_for(self._event.wait(),timeout=self.seconds)
            except asyncio.TimeoutError:
                self._event.clear()  # normal five-minute checkpoint tick
            self._event.clear()
            await self._send()
        await self._send()

    async def close(self):
        self._closed=True
        self._event.set()
        if self._task:
            await self._task
