import type { Express } from "express";
import { publicLedgerCopy as copy } from "../../shared/arabic-user-copy.generated";

const code = /^[A-Z0-9-]{1,40}$/;
const dayPattern = /^\d{4}-\d{2}-\d{2}$/;
const utcCreated = /^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d{1,6})?(?:Z|\+00:00)$(?![\s\S])/;

function nextUtcDay(day: string) {
  if (!dayPattern.test(day) || day.startsWith('0000')) return null;
  const midnight = Date.parse(`${day}T00:00:00Z`);
  if (!Number.isFinite(midnight) || new Date(midnight).toISOString().slice(0, 10) !== day) return null;
  const next = new Date(midnight + 86_400_000).toISOString().slice(0, 10);
  return dayPattern.test(next) ? next : null;
}

const isMidnight = (value: unknown, day: string) => value === `${day}T00:00:00+00:00` || value === `${day}T00:00:00Z`;

const denyHeaders = {
  "Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", "Referrer-Policy": "no-referrer",
  "X-Content-Type-Options": "nosniff",
  "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'",
};
const styles = `
:root{color-scheme:dark;--base:#0a1421;--panel:#14243a;--line:#34495f;--text:#f2f6fa;--muted:#b9cade;--accent:#a8edf0}
*{box-sizing:border-box}body{max-width:70rem;margin:0 auto;padding:clamp(.8rem,3vw,1.8rem);background:var(--base);color:var(--text);font:16px/1.6 system-ui}
header{display:flex;gap:.8rem;padding-bottom:.65rem;border-bottom:1px solid var(--line);font-size:.88rem}
a{color:var(--accent);text-underline-offset:.2em}a:focus-visible{outline:2px solid var(--accent);outline-offset:.25rem}
h1,h2,h3,p,dl,dd{margin:0}h1{font-size:clamp(1.6rem,5vw,2.4rem);line-height:1.25}h2{font-size:1.2rem}h3{font-size:1.05rem}
section,article{background:var(--panel);border:1px solid var(--line);border-radius:.8rem;padding:clamp(.8rem,3vw,1.2rem)}
main,.identity,.snapshot,.record,.record-list{display:grid;gap:.65rem}main{margin-top:1rem;gap:1rem}.identity{gap:.35rem}
.record-list{background:transparent;border:0;padding:0}.record{min-width:0;gap:.6rem}.record-head{display:flex;gap:.4rem 1rem;align-items:baseline;justify-content:space-between;flex-wrap:wrap}
.metrics,.detail,.counts{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.5rem}.metrics div{padding:.5rem .7rem;background:#0d1c2d;border-radius:.5rem}.metrics dd{font-weight:700;font-size:1.18rem}
.kicker,.muted,dt{color:var(--muted)}.small,dt{font-size:.85rem}.kicker{font-size:.83rem}.rate,.result-block{border-inline-start:3px solid #76d9df;background:#0d1c2d;padding:.55rem .75rem;border-radius:.4rem}.rate bdi,.result-block strong{font-weight:750;color:var(--accent)}.result-block .loss{color:#ffb1ad}
.counts{display:flex;gap:.3rem 1rem;flex-wrap:wrap;font-size:.88rem}.divider{border-top:1px solid var(--line);padding-top:.6rem}ul{margin:.25rem 0 0;padding-inline-start:1.25rem}.channel-links{display:flex;flex-wrap:wrap;gap:.3rem .85rem}
bdi,time{overflow-wrap:anywhere}.stamp{display:inline-block;max-width:100%;vertical-align:bottom;font-variant-numeric:tabular-nums}.value{display:inline-block;max-width:100%}
@media(max-width:35rem){.detail{grid-template-columns:1fr}.record{gap:.5rem}}
`;
const e = (value: unknown) => String(value ?? "غير متاح").replace(/[&<>"']/g, char => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[char]!);
const count = (n: unknown) => Number.isSafeInteger(n) && Number(n) >= 0;
const text = (s: unknown) => typeof s === 'string' && s.length <= 256;
const scalarText = (s: unknown) => s === null || text(s);
const obj = (v: unknown): Record<string, unknown> | null => v && typeof v === 'object' && !Array.isArray(v) ? v as Record<string, unknown> : null;
const percent = /^-?\d+(?:\.\d+)?$/;
const unknownPage = '<h1>ملف الأدلة غير متاح</h1><p>لا توجد بيانات يمكن عرضها على هذا الرابط.</p>';

function labelFor(labels: Readonly<Record<string, string>>, raw: unknown, fallback: string): string {
  const key = typeof raw === 'string' ? raw.trim().toUpperCase() : '';
  return Object.hasOwn(labels, key) ? labels[key] : fallback;
}

function page(title: string, content: string) {
  return `<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex,nofollow"><title>${e(title)} | CapitalGuard</title><style>${styles}</style></head><body><header><a href="/">CapitalGuard</a><a href="/methodology">منهجية القياس</a></header><main>${content}</main></body></html>`;
}

const marketLabel = (value: unknown) => value === 'Spot' ? 'فوري' : value === 'Futures' ? 'عقود آجلة' : 'السوق غير متاح';
const sideLabel = (value: unknown) => value === 'LONG' ? 'شراء' : value === 'SHORT' ? 'بيع' : 'الاتجاه غير متاح';
const value = (v: unknown) => `<bdi class="value" dir="ltr">${e(v)}</bdi>`;
const time = (v: unknown) => typeof v === 'string' && utcCreated.test(v)
  ? `<time class="stamp" dir="ltr" datetime="${e(v)}">${e(v)}</time>` : 'غير متاح';

function resultCoverage(row: Record<string, unknown>) {
  if (row.result_pct === null) return 'لا نتيجة كلية مقاسة، والجزء المحقق غير متاح في هذا العقد.';
  if (row.result_basis === 'WEIGHTED_EXITS' && row.state === 'CLOSED') return 'نتيجة كلية: تغيّر السعر من الدخول، مرجّح بحصص الخروج المسجلة.';
  if (row.result_basis === 'LEGACY_LAST_EXIT') return 'تغيّر السعر بين الدخول وآخر خروج فقط، وليس نتيجة كلية موزونة.';
  return 'لا يحدد العقد إن كانت النتيجة جزئية أم كلية، أو السعر المرجعي لهذه القيمة.';
}

export function renderApprovedLedger(payload: unknown, analyst: string, channel?: string, day?: string): string | null {
  const a = obj(payload);
  if (a?.contract !== 'public_evidence_file_v1' || a.method !== 'summary_c_v1' || !code.test(analyst)) return null;
  const scope = obj(a.scope), profile = obj(a.analyst), perf = obj(a.performance);
  if (!scope || !profile || !perf || scope.analyst_code !== analyst || scope.channel_code !== (channel ?? null) ||
      scope.kind !== (channel ? 'channel' : 'analyst') || profile.code !== analyst || !scalarText(profile.public_name) ||
      scope.population !== 'EXACT_SENT_CREATE_IN_APPROVED_CHANNELS' || !Array.isArray(scope.approved_channel_codes) ||
      scope.approved_channel_codes.some(c => typeof c !== 'string' || !code.test(c)) ||
      (channel && (scope.approved_channel_codes.length !== 1 || scope.approved_channel_codes[0] !== channel))) return null;
  if (day !== undefined) {
    const next = nextUtcDay(day);
    if (!next || scope.window_basis !== 'RECORD_CREATED_AT_UTC' ||
        !isMidnight(scope.created_from_inclusive, day) || !isMidnight(scope.created_before_exclusive, next)) return null;
  } else if (scope.created_from_inclusive !== null || scope.created_before_exclusive !== null) return null;
  if (!Array.isArray(a.records) || a.records.length > 1000 || a.records.length !== perf.received ||
      !['received','denominator','wins','losses','ties'].every(k => count(perf[k])) ||
      Number(perf.wins)+Number(perf.losses)+Number(perf.ties) !== perf.denominator) return null;
  const excluded = obj(perf.exclusions);
  if (!excluded || !Object.values(excluded).every(count) ||
      Number(perf.denominator)+Object.values(excluded).reduce<number>((s,n)=>s+Number(n),0) !== perf.received) return null;
  const showRate = Number(perf.denominator) >= 30 && perf.sample_status === 'RATIO_AVAILABLE' && typeof perf.win_rate_pct === 'string' &&
    percent.test(perf.win_rate_pct) && Number(perf.win_rate_pct) >= 0 && Number(perf.win_rate_pct) <= 100;
  const basisMix = obj(perf.basis_mix);
  const recordedBases = basisMix && Object.values(basisMix).every(count) ? Object.entries(basisMix) : null;
  const rows: string[]=[];
  for (const raw of a.records) {
    const row = obj(raw);
    if (!row || !text(row.asset) || !text(row.state) || !text(row.side) || !scalarText(row.market) || !scalarText(row.ref) ||
        !text(row.created_at) || !scalarText(row.closed_at) || !scalarText(row.result_basis) || !scalarText(row.result_unavailable_reason) ||
        !(row.result_pct === null || (typeof row.result_pct === 'string' && percent.test(row.result_pct))) ||
        !Array.isArray(row.lifecycle_price_sources)) return null;
    // Use the canonical UTC date and time, not a millisecond-parsed timestamp: Core preserves microseconds.
    if (day !== undefined && (typeof row.created_at !== 'string' || !utcCreated.test(row.created_at) ||
        row.created_at.slice(0, 10) !== day)) return null;
    const sources: string[]=[];
    for (const source of row.lifecycle_price_sources) {
      const src=obj(source);
      if (!src || src.venue !== 'BINANCE' || !['Spot','Futures'].includes(String(src.market)) ||
          !['LIVE_AGGTRADE','ORDERED_REPLAY_AGGTRADE'].includes(String(src.kind))) return null;
      sources.push(`${value(src.venue)} · ${marketLabel(src.market)} · ${src.kind==='LIVE_AGGTRADE'?'صفقة مباشرة':'إعادة مرتبة'}`);
    }
    const result = row.result_pct === null
      ? `لم تُقس نتيجة: ${e(labelFor(copy.reason, row.result_unavailable_reason, copy.unknownReason))}`
      : `التغير السعري: <strong class="${String(row.result_pct).startsWith('-')?'loss':''}">${value(`${row.result_pct}%`)}</strong> <span class="small muted">لتوصية واحدة</span>`;
    const basis = row.result_pct !== null || row.result_basis !== null
      ? `<p>أساس النتيجة: ${e(labelFor(copy.basis, row.result_basis, copy.unknownBasis))}</p>` : '';
    const recordedClose = labelFor(copy.close, row.lifecycle_bucket, '');
    const closeNote = recordedClose ? `<p class="muted small">${e(copy.closeLabel)}: ${e(recordedClose)}</p>` : '';
    rows.push(`<article class="record">
      <div class="record-head"><h3>${value(row.asset)} · ${marketLabel(row.market)} · ${sideLabel(row.side)}</h3><p class="muted small">${row.ref === null ? 'مرجع غير متاح' : value(row.ref)} · ${e(copy.stateLabel)}: ${e(labelFor(copy.state, row.state, copy.unknownState))}</p></div>
      <div class="result-block">${result}${basis}<p class="small muted">${resultCoverage(row)}</p></div>
      <p class="small">الحصة المتبقية من الحجم الأصلي: <span class="muted">غير متاحة في هذا العقد.</span></p>
      ${closeNote}<p class="small">مصدر سعر الأحداث: ${sources.join('، ') || 'لا يوجد مصدر نقطي محفوظ'}</p>
      <dl class="detail divider small"><div><dt>الإنشاء (UTC)</dt><dd>${time(row.created_at)}</dd></div><div><dt>الإغلاق (UTC)</dt><dd>${time(row.closed_at)}</dd></div></dl>
    </article>`);

  }
  const scopeTitle = channel ? `سجل القناة ${channel}` : 'سجل المحلل';
  const heading = channel ? `سجل القناة ${value(channel)}` : 'سجل المحلل';
  const exclusions = Object.entries(excluded).sort(([a],[b])=>a<b?-1:a>b?1:0)
    .map(([k,v])=>`<li>${e(labelFor(copy.reason, k, copy.unknownReason))}: ${e(v)}</li>`).join('');
  const bases = recordedBases?.sort(([a],[b])=>a<b?-1:a>b?1:0)
    .map(([k,v])=>`<li>${e(labelFor(copy.basis, k, copy.unknownBasis))}: ${e(v)}</li>`).join('');
  const analystPath = `/evidence/analysts/${encodeURIComponent(analyst)}`;
  const dayQuery = day === undefined ? '' : `?day=${encodeURIComponent(day)}`;
  const scopeLabel = channel ? `القناة ${value(channel)} فقط لهذا المحلل` : 'القنوات المعتمدة لهذا المحلل فقط';
  const scopeLinks = channel
    ? `<a href="${analystPath}${dayQuery}">سجل المحلل في قنواته المعتمدة</a>`
    : scope.approved_channel_codes.map(channelCode=>`<a href="${analystPath}/channels/${encodeURIComponent(channelCode)}${dayQuery}">سجل القناة ${value(channelCode)}</a>`).join('');
  const ratio = showRate
    ? `نسبة الفوز ${value(`${perf.win_rate_pct}%`)}<br><span class="small">${value(perf.wins)} رابحة من ${value(perf.denominator)} توصية مغلقة ذات نتيجة مقاسة، بما فيها التعادل.</span>`
    : Number(perf.denominator) < 30
      ? 'عينة غير كافية لإظهار نسبة الفوز أو إصدار حكم. الحد الأدنى 30 توصية مغلقة ذات نتيجة مقاسة.'
      : 'نسبة الفوز غير متاحة من Core لهذا المقام.';
  return page(scopeTitle, `<div class="identity"><p class="kicker">الأدلة المنشورة ضمن النطاق المأذون</p><h1>${heading}</h1>
    <p>${e(profile.public_name ?? analyst)} · ${value(analyst)}</p>
    <p class="small muted">النطاق: ${scopeLabel} · ${day ? `فوج الإنشاء (UTC): ${value(day)}` : 'كل تاريخ النطاق المأذون'}.</p>
    ${scopeLinks ? `<nav class="channel-links small" aria-label="نطاقات السجل المعتمدة">${scopeLinks}</nav>` : ''}</div>
    <section class="snapshot" aria-labelledby="ledger-measure"><h2 id="ledger-measure">ما الذي دخل في حساب النتيجة؟</h2>
      <dl class="metrics"><div><dt>التوصيات في السجل</dt><dd>${value(perf.received)}</dd></div><div><dt>المقام: مغلقة ذات نتيجة مقاسة</dt><dd>${value(perf.denominator)}</dd></div></dl>
      <p class="rate">${ratio}</p>
      <p class="counts muted"><span>رابحة: ${e(perf.wins)}</span><span>خاسرة: ${e(perf.losses)}</span><span>تعادل: ${e(perf.ties)}</span></p>
      <div class="divider detail small"><div><h3>لم تدخل المقام</h3>${exclusions?`<ul>${exclusions}</ul>`:'<p>لا استبعادات من مقام النتائج في هذا النطاق.</p>'}</div>
      <div><h3>أسس القياس داخل المقام</h3>${bases ? `<ul>${bases}</ul>` : recordedBases ? '<p>لا أسس قياس مسجلة في هذه القراءة.</p>' : '<p>توزيع أسس القياس غير متاح من Core.</p>'}</div></div>
      <p class="muted small">نتائج سعرية لنموذج، لا تثبت تنفيذ الأوامر أو رسومها أو عائد رأس المال. هذا السجل ليس أرشيفاً موقعاً أو مثبتاً خارجياً.</p>
    </section><section class="record-list" aria-labelledby="ledger-records"><h2 id="ledger-records">السجل الكامل</h2><p class="muted small">بترتيب الإنشاء من الأقدم، كما ورد من Core. لا ترتيب بحسب الربح أو الخسارة.</p>
    ${rows.join('') || '<p>لا سجلات في هذا النطاق المعتمد.</p>'}</section>`);

}

export function registerArabicEvidenceLedger(app: Express, env = process.env, read: typeof fetch = fetch) {
  app.get(['/evidence/analysts/:analyst','/evidence/analysts/:analyst/channels/:channel'], async (req,res) => {
    const {analyst,channel} = req.params;
    const day = req.query.day;
    res.set(denyHeaders).type('html');
    const notFound = () => res.status(404).send(page('ملف غير متاح', unknownPage));
    if (env.CAPITALGUARD_PUBLIC_LEDGER_WEB_ENABLED !== 'true' || !code.test(analyst) ||
        (channel !== undefined && !code.test(channel)) || (day !== undefined && (typeof day !== 'string' || !nextUtcDay(day)))) return notFound();
    try {
      const upstream = new URL(env.CAPITALGUARD_CORE_BASE_URL ?? '');
      if (upstream.protocol !== 'https:' || upstream.username || upstream.password || upstream.search || upstream.hash) return notFound();
      upstream.pathname=`/api/public/evidence/analysts/${analyst}${channel?`/channels/${channel}`:''}`;
      if (typeof day === 'string') upstream.searchParams.set('day', day);
      const result = await read(upstream, {method:'GET', redirect:'error', signal:AbortSignal.timeout(2500), headers:{Accept:'application/json'}});
      if (result.status !== 200) return notFound();
      const body = await result.text();
      const content = body.length <= 2_000_000 ? renderApprovedLedger(JSON.parse(body), analyst, channel, typeof day === 'string' ? day : undefined) : null;
      return content ? res.status(200).send(content) : notFound();
    } catch { return notFound(); }
  });
}
