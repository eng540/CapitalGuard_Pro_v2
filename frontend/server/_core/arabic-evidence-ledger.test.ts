import { createServer } from 'node:http';
import express from 'express';
import { expect, it, vi } from 'vitest';
import { registerArabicEvidenceLedger } from './arabic-evidence-ledger';

const analyst = 'AN-000001', channel = 'CH-000001';
const path = `/evidence/analysts/${analyst}/channels/${channel}`;
const fixture = {
  contract: 'public_evidence_file_v1', method: 'summary_c_v1',
  scope: {kind:'channel', analyst_code:analyst, channel_code:channel, approved_channel_codes:[channel], population:'EXACT_SENT_CREATE_IN_APPROVED_CHANNELS', window_basis:'RECORD_CREATED_AT_UTC', created_from_inclusive:null, created_before_exclusive:null},
  analyst:{code:analyst, public_name:'<test>'},
  performance:{received:2, denominator:1, wins:0, losses:1, ties:0, exclusions:{ACTIVE:1}, sample_status:'INSUFFICIENT_SAMPLE_NO_VERDICT',win_rate_pct:null},
  records:[
    {asset:'BTCUSDT',state:'CLOSED',side:'LONG',market:'Futures',ref:'R-1',created_at:'2026-12-16T10:00:00+00:00',closed_at:'2026-12-16T11:00:00+00:00',result_basis:'FIXTURE',result_unavailable_reason:null,result_pct:'-2.15',lifecycle_price_sources:[{venue:'BINANCE',market:'Futures',kind:'LIVE_AGGTRADE'}]},
    {asset:'ETHUSDT',state:'ACTIVE',side:'SHORT',market:'Futures',ref:'R-2',created_at:'2026-12-16T10:00:00+00:00',closed_at:null,result_basis:null,result_unavailable_reason:'ACTIVE',result_pct:null,lifecycle_price_sources:[]},
  ],
};
async function withApp(env: NodeJS.ProcessEnv, read: typeof fetch, run: (url: string) => Promise<void>) {
  const app=express(); registerArabicEvidenceLedger(app,env,read);
  const server=createServer(app); await new Promise<void>(r=>server.listen(0,'127.0.0.1',r));
  try { const addr=server.address(); if (!addr || typeof addr==='string') throw Error('no test port'); await run(`http://127.0.0.1:${addr.port}`); }
  finally {await new Promise<void>(r=>server.close(()=>r()));}
}
const enabled={CAPITALGUARD_PUBLIC_LEDGER_WEB_ENABLED:'true',CAPITALGUARD_CORE_BASE_URL:'https://core.invalid'};
it('defaults to no network, same 404 document with no-store and noindex', async()=>{
  const upstream=vi.fn<typeof fetch>();
  await withApp({},upstream,async base=>{
    const results=await Promise.all([path,`${path}?day=2026-12-17`,`${path}?day=x`,`${path}?day=2026-12-16&day=2026-12-16`].map(url=>fetch(base+url)));
    for (const r of results) {expect(r.status).toBe(404); expect(r.headers.get('cache-control')).toBe('no-store'); expect(r.headers.get('x-robots-tag')).toContain('noindex');}
    expect(new Set(await Promise.all(results.map(r=>r.text()))).size).toBe(1); expect(upstream).not.toHaveBeenCalled();
  });
});
it('renders losses, exclusions and real source labels from an anonymous Core grant only',async()=>{
  const upstream=vi.fn<typeof fetch>().mockImplementation(async()=>Response.json(fixture));
  await withApp(enabled,upstream,async base=>{
    const r=await fetch(base+path,{headers:{authorization:'Bearer never',cookie:'private=never'}}); expect(r.status).toBe(200);
    const html=await r.text(); expect(html).toContain('lang="ar" dir="rtl"'); expect(html).toContain('&lt;test&gt;');
    expect(html).toContain('-2.15%'); expect(html).toContain('المقام المقاس: 1'); expect(html).toContain('عينة غير كافية'); expect(html).toContain('BINANCE'); expect(html).not.toContain('Bearer never');
    const [url,opts]=upstream.mock.calls[0]; expect(String(url)).toBe(`https://core.invalid/api/public${path}`); expect(opts?.headers).toEqual({Accept:'application/json'});
  });
});
it('uniformly denies non-grants, scope mismatches and Core errors', async()=>{
  const upstream=vi.fn<typeof fetch>().mockImplementationOnce(async()=>new Response(null,{status:404})).mockImplementationOnce(async()=>Response.json({...fixture,scope:{...fixture.scope,channel_code:'CH-999999'}})).mockRejectedValueOnce(Error('private Core detail'));
  await withApp(enabled,upstream,async base=>{
    const results=[];for(let i=0;i<3;i++) {const r=await fetch(base+path);expect(r.status).toBe(404); results.push(await r.text());}
    expect(new Set(results).size).toBe(1);expect(results[0]).not.toContain('private Core detail');
  });
});
