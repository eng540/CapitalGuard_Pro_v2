import { createServer } from 'node:http';
import express from 'express';
import { expect, it, vi } from 'vitest';
import { publicLedgerCopy as copy } from "../../shared/arabic-user-copy.generated";
import { renderApprovedLedger, registerArabicEvidenceLedger } from './arabic-evidence-ledger';

const analyst = 'AN-000001', channel = 'CH-000001';
const path = `/evidence/analysts/${analyst}/channels/${channel}`;
const fixture = {
  contract: 'public_evidence_file_v1', method: 'summary_c_v1',
  scope: {kind:'channel', analyst_code:analyst, channel_code:channel, approved_channel_codes:[channel], population:'EXACT_SENT_CREATE_IN_APPROVED_CHANNELS', window_basis:'RECORD_CREATED_AT_UTC', created_from_inclusive:null, created_before_exclusive:null},
  analyst:{code:analyst, public_name:'<test>'},
  performance:{received:2, denominator:1, wins:0, losses:1, ties:0, exclusions:{ACTIVE:1}, sample_status:'INSUFFICIENT_SAMPLE_NO_VERDICT',win_rate_pct:null},
  records:[
    {asset:'BTCUSDT',state:'CLOSED',lifecycle_bucket:'closed_stop',side:'LONG',market:'Futures',ref:'R-1',created_at:'2026-12-16T10:00:00+00:00',closed_at:'2026-12-16T11:00:00+00:00',result_basis:'WEIGHTED_EXITS',result_unavailable_reason:null,result_pct:'-2.15',lifecycle_price_sources:[{venue:'BINANCE',market:'Futures',kind:'LIVE_AGGTRADE'}]},
    {asset:'ETHUSDT',state:'ACTIVE',lifecycle_bucket:'active',side:'SHORT',market:'Futures',ref:'R-2',created_at:'2026-12-16T10:00:00+00:00',closed_at:null,result_basis:null,result_unavailable_reason:'ACTIVE',result_pct:null,lifecycle_price_sources:[]},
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
    expect(html).toContain('-2.15%'); expect(html).toContain('<dt>المقام: مغلقة ذات نتيجة مقاسة</dt><dd><bdi class="value" dir="ltr">1</bdi></dd>'); expect(html).toContain('عينة غير كافية'); expect(html).toContain('BINANCE'); expect(html).not.toContain('Bearer never');
    expect(html).toContain(`${copy.stateLabel}: ${copy.state.CLOSED}`);
    expect(html).toContain(`${copy.closeLabel}: ${copy.close.CLOSED_STOP}`);
    expect(html).toContain(copy.basis.WEIGHTED_EXITS);
    expect(html.match(new RegExp(copy.reason.ACTIVE, 'g'))).toHaveLength(2);
    expect(html).not.toMatch(/WEIGHTED_EXITS|CLOSED|\bACTIVE\b|closed_stop/);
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


it.each([
  ['closed_targets', copy.close.CLOSED_TARGETS],
  ['closed_stop', copy.close.CLOSED_STOP],
  ['closed_manual', copy.close.CLOSED_MANUAL],
] as const)('shows the recorded close type for %s without inferring it from status', (lifecycle_bucket, label) => {
  const payload = {...fixture, records:[{...fixture.records[0], lifecycle_bucket},fixture.records[1]]};
  const html = renderApprovedLedger(payload, analyst, channel);
  expect(html).toContain(`${copy.closeLabel}: ${label}`);
  expect(html?.match(new RegExp(copy.closeLabel, 'g'))).toHaveLength(1);
  expect(html).not.toContain(lifecycle_bucket);
});

it('keeps unknown diagnostic values out of visitor HTML without omitting rows, prices, and counts', () => {
  const payload = {
    ...fixture,
    performance:{...fixture.performance,exclusions:{'PRIVATE_EXCLUSION_CODE':1}},
    records:[
      {...fixture.records[0],lifecycle_bucket:'PRIVATE_CLOSE_CODE',result_basis:'PRIVATE_BASIS_CODE'},
      {...fixture.records[1],state:'PRIVATE_STATE_CODE',result_unavailable_reason:'PRIVATE_REASON_CODE'},
    ],
  };
  const html = renderApprovedLedger(payload, analyst, channel);
  expect(html).not.toBeNull();
  expect(html).not.toMatch(/PRIVATE_[A-Z_]+/);
  expect(html).not.toContain(copy.closeLabel);
  expect(html).toContain(copy.unknownState);
  expect(html).toContain(copy.unknownBasis);
  expect(html?.match(new RegExp(copy.unknownReason,'g'))).toHaveLength(2);
  expect(html).toContain('-2.15%');
  expect(html).toContain('R-1');
  expect(html).toContain('R-2');
  expect(html).toContain('BINANCE');
});

it('keeps non-measurable closure separate from a real zero result and an unknown close type', () => {
  const payload = {
    ...fixture,
    performance:{...fixture.performance,wins:0,losses:0,ties:1,exclusions:{EXITS_INCOMPLETE:1}},
    records:[
      {...fixture.records[0],lifecycle_bucket:'closed_manual',result_basis:'LEGACY_LAST_EXIT',result_pct:'0.000'},
      {...fixture.records[1],state:'CLOSED',lifecycle_bucket:'other_unclassified',result_unavailable_reason:'EXITS_INCOMPLETE'},
    ],
  };
  const html = renderApprovedLedger(payload, analyst, channel);
  expect(html).toContain('0.000%');
  expect(html).toContain('تعادل: 1');
  expect(html).toContain(copy.basis.LEGACY_LAST_EXIT);
  expect(html?.match(new RegExp(copy.reason.EXITS_INCOMPLETE,'g'))).toHaveLength(2);
  expect(html?.match(new RegExp(copy.closeLabel, 'g'))).toHaveLength(1);
});

const utcDay = '2026-12-16';
const dated = {
  ...fixture,
  scope: {...fixture.scope, created_from_inclusive:`${utcDay}T00:00:00+00:00`, created_before_exclusive:'2026-12-17T00:00:00+00:00'},
  records: [{...fixture.records[0],created_at:`${utcDay}T00:00:00+00:00`}, {...fixture.records[1],created_at:`${utcDay}T23:59:59.999999+00:00`}],
};

it.each([false, true])('serves a complete exact UTC cohort through the existing read for analyst-only=%s',async (analystOnly)=>{
  const scope = analystOnly ? {...dated.scope,kind:'analyst',channel_code:null} : dated.scope;
  const payload = {...dated,scope};
  const target = analystOnly ? `/evidence/analysts/${analyst}` : path;
  const upstream = vi.fn<typeof fetch>().mockImplementation(async()=>Response.json(payload));
  await withApp(enabled,upstream,async base=>{
    const response=await fetch(`${base}${target}?day=${utcDay}`);
    expect(response.status).toBe(200);
    const html=await response.text();
    expect(html).toContain(`فوج الإنشاء (UTC): <bdi class="value" dir="ltr">${utcDay}</bdi>`);
    expect(html).toContain('<dt>المقام: مغلقة ذات نتيجة مقاسة</dt><dd><bdi class="value" dir="ltr">1</bdi></dd>');
    expect(html).toContain('عينة غير كافية');
    expect(html).toContain('-2.15%');
    expect(html).toContain('23:59:59.999999');
    expect(upstream).toHaveBeenCalledTimes(1);
    expect(String(upstream.mock.calls[0][0])).toContain(`${target}?day=${utcDay}`);
  });
});

it('withholds any drifted or incomplete UTC cohort behind the same anonymous miss', async()=>{
  const scopePatches = [
    {created_from_inclusive:`${utcDay}T00:00:00.000001+00:00`},
    {created_from_inclusive:`${utcDay}T00:00:00+03:00`},
    {created_before_exclusive:'2026-12-18T00:00:00+00:00'},
    {created_before_exclusive:'not a timestamp'},
    {window_basis:'CLOSED_AT_UTC'},
  ];
  const badRows = ['2026-12-15T23:59:59.999999+00:00','2026-12-17T00:00:00+00:00',
    `${utcDay}T22:00:00-02:00`,`${utcDay}T24:00:00+00:00`,'private malformed value'];
  const upstream=vi.fn<typeof fetch>();
  for (const patch of scopePatches) upstream.mockImplementationOnce(async()=>Response.json({...dated,scope:{...dated.scope,...patch}}));
  for (const created_at of badRows) upstream.mockImplementationOnce(async()=>Response.json({...dated,records:[{...dated.records[0],created_at},dated.records[1]]}));
  await withApp(enabled,upstream,async base=>{
    const bodies=[];
    for (let i=0; i<scopePatches.length+badRows.length; i++) {
      const result=await fetch(`${base}${path}?day=${utcDay}`);
      expect(result.status).toBe(404);
      expect(result.headers.get('cache-control')).toBe('no-store');
      bodies.push(await result.text());
    }
    expect(new Set(bodies).size).toBe(1);
    expect(bodies[0]).not.toMatch(/R-1|R-2|BTCUSDT|private malformed value|2\.15/);
  });
});

it('does not query Core for an impossible calendar day and keeps a valid empty cohort honest', async()=>{
  const empty = {...dated,records:[],performance:{...dated.performance,received:0,denominator:0,losses:0,exclusions:{}}};
  const upstream=vi.fn<typeof fetch>().mockImplementation(async()=>Response.json(empty));
  await withApp(enabled,upstream,async base=>{
    expect((await fetch(`${base}${path}?day=2026-02-30`)).status).toBe(404);
    expect(upstream).not.toHaveBeenCalled();
    const response=await fetch(`${base}${path}?day=${utcDay}`);
    expect(response.status).toBe(200);
    const html=await response.text();
    expect(html).toContain('لا سجلات في هذا النطاق المعتمد');
    expect(html).toContain('عينة غير كافية');
    expect(html).not.toMatch(/>0(?:\.0+)?%<|نسبة الفوز:/);
  });
});

it('connects only approved channel files and the analyst file without changing the verified day', async()=>{
  const analystPath = `/evidence/analysts/${analyst}`;
  const another = 'CH-000002';
  const analystPayload = {...dated,scope:{...dated.scope,kind:'analyst',channel_code:null,approved_channel_codes:[channel,another]}};
  const upstream = vi.fn<typeof fetch>().mockImplementation(async url=>{
    const route=new URL(String(url));
    expect(route.searchParams.get('day')).toBe(utcDay);
    if (route.pathname === `/api/public${analystPath}`) return Response.json(analystPayload);
    if (route.pathname === `/api/public${path}`) return Response.json(dated);
    return new Response(null,{status:404});
  });
  const hrefs=(html: string)=>[...html.matchAll(/href="([^"]+)"/g)].map(match=>match[1]).filter(url=>url.startsWith('/evidence/'));
  await withApp(enabled,upstream,async base=>{
    const first = await fetch(`${base}${analystPath}?day=${utcDay}`);
    expect(first.status).toBe(200);
    const links=hrefs(await first.text());
    expect(links).toEqual([`${path}?day=${utcDay}`,`${analystPath}/channels/${another}?day=${utcDay}`]);
    expect(upstream).toHaveBeenCalledTimes(1);
    const selected=await fetch(base+links[0]);
    expect(selected.status).toBe(200);
    const returns=hrefs(await selected.text());
    expect(returns).toEqual([`${analystPath}?day=${utcDay}`]);
    expect((await fetch(base+returns[0])).status).toBe(200);
    const stale=await fetch(base+links[1]);
    expect(stale.status).toBe(404);
    expect(stale.headers.get('cache-control')).toBe('no-store');
    expect(hrefs(await stale.text())).toEqual([]);
    expect(upstream).toHaveBeenCalledTimes(4);
  });
});

it('leaves undated navigation undated and rejects a malformed scope before producing links', ()=>{
  const analystPayload = {...fixture,scope:{...fixture.scope,kind:'analyst',channel_code:null}};
  expect(renderApprovedLedger(analystPayload,analyst)).toContain(`href="${path}"`);
  expect(renderApprovedLedger(fixture,analyst,channel)).toContain(`href="/evidence/analysts/${analyst}"`);
  expect(renderApprovedLedger(analystPayload,analyst)).not.toContain('?day=');
  expect(renderApprovedLedger({...analystPayload,scope:{...analystPayload.scope,approved_channel_codes:['../outside']}},analyst)).toBeNull();
});

function measuredReport(n = 30) {
  const losses = n - 17;
  return {...fixture,
    performance:{received:n + 1,denominator:n,wins:17,losses,ties:0,exclusions:{ACTIVE:1},
      basis_mix:{WEIGHTED_EXITS:n},sample_status:'RATIO_AVAILABLE',win_rate_pct:'56.6789'},
    records:[...Array.from({length:n}, (_, i)=>({...fixture.records[0],ref:`REC-MEASURED-${i}`})),fixture.records[1]],
  };
}

it('names the exact denominator next to the Core win rate without recomputing or rounding it', () => {
  const html = renderApprovedLedger(measuredReport(), analyst, channel);
  expect(html).toContain('56.6789%'); // Not 17/30 rounded in Web.
  expect(html).toMatch(/<p class="rate">[^]*?17<\/bdi> رابحة من [^]*?30<\/bdi> توصية مغلقة ذات نتيجة مقاسة/);
  expect(html).toMatch(/المقام: مغلقة ذات نتيجة مقاسة[^]*?30<\/bdi>/);
  expect(html).toContain('التوصيات في السجل</dt><dd><bdi class="value" dir="ltr">31</bdi>');
  expect(html).toContain(`${copy.basis.WEIGHTED_EXITS}: 30`);
  expect(renderApprovedLedger(measuredReport(29), analyst, channel)).not.toContain('56.6789%');
  const noWins = measuredReport();
  const zero = renderApprovedLedger({...noWins,performance:{...noWins.performance,wins:0,losses:30,win_rate_pct:'0.00'}}, analyst, channel);
  expect(zero).toContain('>0.00%</bdi>');
  expect(zero).toMatch(/0<\/bdi> رابحة من [^]*?30<\/bdi>/);

  for (const win_rate_pct of ['-1', '101', 'NaN', null]) {
    const good = measuredReport();
    const notMeasured = renderApprovedLedger({...good,performance:{...good.performance,win_rate_pct}}, analyst, channel);
    expect(notMeasured).toContain('نسبة الفوز غير متاحة من Core لهذا المقام.');
  }
});

it('states weighted whole, legacy basis, and unknown partial or remaining coverage without a default', () => {
  const records = [fixture.records[0],fixture.records[1],
    {...fixture.records[0],ref:'REC-LEGACY',result_basis:'LEGACY_LAST_EXIT'},
    {...fixture.records[0],ref:'REC-UNKNOWN',result_basis:'DECLARED'},
    {...fixture.records[0],ref:'REC-INCOMPLETE',result_pct:null,result_basis:'EXITS_INCOMPLETE',result_unavailable_reason:'EXITS_INCOMPLETE'},
  ];
  const sample = {...fixture, records, performance:{...fixture.performance,received:5,losses:3,denominator:3,
    exclusions:{ACTIVE:1,EXITS_INCOMPLETE:1}}};
  const html = renderApprovedLedger(sample, analyst, channel)!;
  expect(html).toContain('نتيجة كلية: تغيّر السعر من الدخول، مرجّح بحصص الخروج المسجلة.');
  expect(html).toContain('تغيّر السعر بين الدخول وآخر خروج فقط، وليس نتيجة كلية موزونة.');
  expect(html).toContain('لا يحدد العقد إن كانت النتيجة جزئية أم كلية، أو السعر المرجعي لهذه القيمة.');
  expect(html.match(/الجزء المحقق غير متاح في هذا العقد/g)).toHaveLength(2);
  expect(html.match(/الحصة المتبقية من الحجم الأصلي: <span class="muted">غير متاحة في هذا العقد/g)).toHaveLength(5);
  expect(html).not.toMatch(/(?:>0(?:\.0+)?%<|>100%<)/);
  // The HTML uses Core row order, not order of losses, measured status or rendered labels.
  const order = ['R-1','R-2','REC-LEGACY','REC-UNKNOWN','REC-INCOMPLETE'].map(ref => html.indexOf(`>${ref}</bdi>`));
  expect(order[0]).toBeGreaterThan(0);
  expect(order).toEqual([...order].sort((a,b)=>a-b));
  expect(html).toContain('datetime="2026-12-16T10:00:00+00:00"');
});
