"""Synthetic-only benchmark, with an isolated local PostgreSQL and no external notifier."""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from time import perf_counter_ns
from statistics import median
import asyncio,json,logging
from pgserver import get_server
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from capitalguard.application.services import publication_outbox_service as module
from capitalguard.application.services.publication_pickup_trace import PickupTrace,pickup_stamp
from capitalguard.infrastructure.db.models import PublicationDelivery,PublishedMessage
from capitalguard.infrastructure.db.models.base import Base
from tests.test_publication_outbox_pg_concurrency import CHANNEL,Notifier,StubRepo,_seed

async def benchmark(scope):
    pg=SimpleNamespace(scope=scope)
    r,c=_seed(pg,'SENT')
    with scope() as s:
        s.add(PublishedMessage(recommendation_id=r,telegram_channel_id=CHANNEL,telegram_message_id=20))
        s.get(PublicationDelivery,c).telegram_message_id=20
    notifier=Notifier()
    async def reply(*_a,**_kw): return 41
    notifier.post_notification_reply=reply
    times={False:[],True:[]}
    def p95(a): return sorted(a)[int((len(a)-1)*.95)]
    for i in range(86):
        for flag in ((False,True) if i%2 else (True,False)):
            svc=module.PublicationOutboxService(StubRepo(),notifier,pickup_trace_lab_channel=CHANNEL if flag else None)
            start=perf_counter_ns()
            with scope() as s:
                svc.enqueue_operation(s,r,[CHANNEL],'REPLY',f'bench:{i}:{int(flag)}',{'text':'fixture'},measure_pickup=True)
            assert await svc.process_due_once(isolate_reads=True)==1
            if i>=6: times[flag].append((perf_counter_ns()-start)/1000)
    paired=[b-a for a,b in zip(times[False],times[True])]
    return {'db_pairs':len(paired),'off_median_us':round(median(times[False]),2), 'on_median_us':round(median(times[True]),2),
            'paired_delta_median_us':round(median(paired),2),'paired_delta_p95_us':round(p95(paired),2)}


def clock_cost():
    windows=[]
    for _ in range(5):
        start=perf_counter_ns()
        for _ in range(5000):
            p=PickupTrace(CHANNEL); p.producer_committed(1,pickup_stamp()); sc=p.scan()
            sc.thread_started=pickup_stamp(); sc.query_started=pickup_stamp(); sc.rows_read=pickup_stamp(); p.seen(1,sc)
            for phase in ('entity_load_started','entity_loaded','claim_started','claim_sql_returned','claim_committed'): p.mark(1,phase)
            json.dumps(p.result(1))
        windows.append((perf_counter_ns()-start)/5_000_000)
    return {'trace_only_per_complete_capture_and_serialization_sample_count':25000,
            'median_us':round(median(windows),2),'max_round_mean_us':round(max(windows),2)}

with TemporaryDirectory(prefix='cg-outbox-local-bench-') as root:
    server=get_server(Path(root),cleanup_mode='stop')
    try:
        engine=create_engine(server.get_uri().replace('postgresql://','postgresql+psycopg2://',1),pool_pre_ping=True)
        Base.metadata.create_all(engine)
        factory=sessionmaker(bind=engine,expire_on_commit=False)
        @contextmanager
        def scope():
            with factory() as s:
                yield s
                s.commit()
        module.session_scope=scope
        module.logger.handlers=[logging.NullHandler()]; module.logger.propagate=False; module.logger.setLevel(logging.INFO)
        print(json.dumps({'isolated_pg':asyncio.run(benchmark(scope)),'pure_trace_cost':clock_cost()}))
        engine.dispose()
    finally: server.cleanup()
