#!/usr/bin/env python3
"""Derive per-module coverage level from audit docs + execution evidence.
Usage (repo root, Python 3.11 venv with coverage JSON at --cov):
  python docs/engineering-takeover/evidence/coverage_ledger.py --cov /tmp/cov/all.json > module_coverage_levels.csv
Levels are mechanical and conservative; see doc 19 section 7."""
import re,os,sys,glob,json,csv,argparse,collections
ap=argparse.ArgumentParser(); ap.add_argument('--cov'); ap.add_argument('--root',default='.'); a=ap.parse_args()
R=a.root; D=os.path.join(R,'docs/engineering-takeover')
src=[os.path.relpath(os.path.join(dp,f),R) for dp,_,fn in os.walk(os.path.join(R,'src')) for f in fn if f.endswith('.py') and '__pycache__' not in dp]
src.sort()
bybase=collections.defaultdict(list)
for p in src: bybase[os.path.basename(p)].append(p)
loc={p:sum(1 for _ in open(os.path.join(R,p),errors='ignore')) for p in src}
docs=['13-Critical-Findings.md','15-Handover-and-Knowledge-Base.md','16-Appendix-WebApp-Route-Auth-Inventory.md','08-Testing-and-Verification.md','07-Security-and-Reliability.md','06-Data-Flow-and-System-Behavior.md','05-Functional-Audit.md','04-Code-Audit.md']
ment=collections.defaultdict(set); rng=collections.defaultdict(set); full=set()
pat=re.compile(r'([A-Za-z0-9_./\-]+\.py)`?')
for d in docs:
    for ln,line in enumerate(open(os.path.join(D,d),errors='ignore').read().split('\n')):
        for m in pat.finditer(line):
            name=m.group(1); cands=[p for p in src if p.endswith(name)] if '/' in name else bybase.get(name,[])
            if len(cands)!=1: continue
            p=cands[0]; ment[p].add((d,ln))
            tail=line[m.end():m.end()+60]
            for r in re.finditer(r'#?L~?(\d+)(?:\s*[-–]\s*L?(\d+))?',tail):
                lo=int(r.group(1)); hi=int(r.group(2) or lo)
                if hi<=loc[p]+5 and hi-lo<400: rng[p].update(range(lo,hi+1))
# Evidence that the mechanical name search cannot see (named without ".py" in doc 15 batches 112 and 114: "db/models ... read at column level").
MODEL_COLUMN_LEVEL = {"recommendation","recommendation_event","user_trade_event","watched_channel","channel","dedup","auth","base","entitlement","identity","parsing","publication_delivery","historical_signal","historical_message","historical_replay_run","historical_forwarding","web_command_audit"}
# Read directly by the doc 19 reviewer (2026-11-29).
REVIEWED_IN_19 = {"interfaces/api/security/auth.py","interfaces/api/routers/auth.py"}
# HAND-CHOSEN allowlist (not derived from any trace): chains whose end-to-end flow the ORIGINAL auditor says it traced and ran. A file gets the Flow label only if it is on this list AND has >=40 cited lines AND is Detailed Static or Runtime Verified. The label records that claim; it is not a new review. (findings F-44, F-54, F-56, F-33, F-75, F-41, F-02b and their repros).
FLOW = {"alert_service.py","price_streamer.py","engine.py","lifecycle_service.py","publication_outbox_service.py","historical_market_replay_service.py","web_command_service.py"}
cov=json.load(open(a.cov))['files'] if a.cov else {}
w=csv.writer(sys.stdout); w.writerow(['file','loc','doc_mention_sites','cited_lines','cited_pct','funcs_executed_in_repro','level'])
for p in src:
    m=len(ment[p]); cl=len(rng[p]&set(range(1,loc[p]+1))); pct=round(100*cl/max(loc[p],1))
    fx=0
    if p in cov:
        fx=sum(1 for n,f in cov[p].get('functions',{}).items() if n and f['summary']['num_statements']>=3 and f['summary']['percent_covered']>=50)
    if fx>=1: lvl='Runtime Verified (function-scoped, synthetic/local only)'
    elif cl>=40 or pct>=25: lvl='Detailed Static Review'
    elif m>=1 and cl>=1: lvl='Initial Read'  # a doc cites specific line ranges of this file = read evidence
    elif m>=1: lvl='Inventory Only'  # named in docs/census only: no read evidence
    else: lvl='Inventory Only'
    b=os.path.basename(p)
    if lvl=='Inventory Only' and '/db/models/' in p and b[:-3] in MODEL_COLUMN_LEVEL: lvl='Initial Read'
    if lvl in ('Detailed Static Review','Runtime Verified (function-scoped, synthetic/local only)') and b in FLOW and cl>=40: lvl='Flow Review - auditor claim (allowlist + citation gate; not re-reviewed)'
    if lvl=='Inventory Only' and any(p.endswith(x) for x in REVIEWED_IN_19): lvl='Initial Read'
    if lvl=='Inventory Only' and b!='__init__.py' and m==0: lvl='Not Reviewed (no evidence of reading)'
    w.writerow([p,loc[p],m,cl,pct,fx,lvl])
