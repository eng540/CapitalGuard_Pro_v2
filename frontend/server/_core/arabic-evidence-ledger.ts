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
const noStyle = "body{max-width:64rem;margin:0 auto;padding:1rem;background:#091321;color:#f1f6fa;font:16px/1.7 system-ui}header{border-bottom:1px solid #415469;padding-bottom:.6rem}a{color:#a8e8f0}section,article{margin:.75rem 0;padding:1rem;background:#13243a;border:1px solid #415469;border-radius:.6rem}h1,h2,h3,p{margin:.2rem 0 .65rem}h1{line-height:1.2}li{margin:.3rem 0}bdi{overflow-wrap:anywhere}a bdi{display:inline-block;max-width:100%}.scope-code{white-space:nowrap}.loss{color:#ffb1ad}.metrics{display:flex;gap:1rem;flex-wrap:wrap}.muted{color:#b9cade}";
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
  return `<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex,nofollow"><title>${e(title)} | CapitalGuard</title><style>${noStyle}</style></head><body><header><a href="/">CapitalGuard</a> · <a href="/methodology">منهجية القياس</a></header><main>${content}</main></body></html>`;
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
  const showRate = Number(perf.denominator) >= 30 && perf.sample_status === 'RATIO_AVAILABLE' && typeof perf.win_rate_pct === 'string' && percent.test(perf.win_rate_pct);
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
    for (const value of row.lifecycle_price_sources) {
      const src=obj(value);
      if (!src || src.venue !== 'BINANCE' || !['Spot','Futures'].includes(String(src.market)) ||
          !['LIVE_AGGTRADE','ORDERED_REPLAY_AGGTRADE'].includes(String(src.kind))) return null;
      sources.push(`<bdi>${e(src.venue)} · ${e(src.market)} · ${src.kind==='LIVE_AGGTRADE'?'صفقة مباشرة':'إعادة مرتبة'}</bdi>`);
    }
    const result = row.result_pct === null ? `لم تُقس نتيجة: <bdi>${e(labelFor(copy.reason, row.result_unavailable_reason, copy.unknownReason))}</bdi>` :
      `<bdi class="${String(row.result_pct).startsWith('-')?'loss':''}">${e(row.result_pct)}%</bdi> · أساس النتيجة: <bdi>${e(labelFor(copy.basis, row.result_basis, copy.unknownBasis))}</bdi>`;
    const recordedClose = labelFor(copy.close, row.lifecycle_bucket, '');
    const closeNote = recordedClose ? `<p class="muted">${e(copy.closeLabel)}: ${e(recordedClose)}</p>` : '';
    rows.push(`<article><h3><bdi>${e(row.asset)} · ${e(row.market)} · ${e(row.side)}</bdi></h3><p><bdi>${e(row.ref)}</bdi> · ${e(copy.stateLabel)}: ${e(labelFor(copy.state, row.state, copy.unknownState))}</p><p>النتيجة السعرية: ${result}</p>${closeNote}<p>مصدر سعر الأحداث: ${sources.join('، ') || 'لا يوجد مصدر نقطي محفوظ'}</p><p class="muted">الإنشاء (UTC): <bdi>${e(row.created_at)}</bdi></p><p class="muted">الإغلاق (UTC): <bdi>${e(row.closed_at)}</bdi></p></article>`);
  }
  const scopeTitle=channel ? `ملف القناة ${channel}` : 'ملف المحلل';
  const heading = channel ? `ملف القناة <bdi class="scope-code">${e(channel)}</bdi>` : 'ملف المحلل';
  const exclusions = Object.entries(excluded).map(([k,v])=>`<li>${e(labelFor(copy.reason, k, copy.unknownReason))}: ${e(v)}</li>`).join('');
  const analystPath = `/evidence/analysts/${encodeURIComponent(analyst)}`;
  const dayQuery = day === undefined ? '' : `?day=${encodeURIComponent(day)}`;
  const scopeLabel = channel ? `<bdi>${e(channel)}</bdi>` : scope.approved_channel_codes.map(channelCode =>
    `<a href="${analystPath}/channels/${encodeURIComponent(channelCode)}${dayQuery}">ملف القناة <bdi>${e(channelCode)}</bdi></a>`).join(' · ');
  const parentLink = channel ? `<p><a href="${analystPath}${dayQuery}">ملف المحلل في قنواته المعتمدة</a></p>` : '';
  return page(scopeTitle, `<h1>${heading}</h1><p><bdi>${e(profile.public_name ?? analyst)} · ${e(analyst)}</bdi></p><p>النطاق: ${scopeLabel} · ${day ? `فوج الإنشاء UTC: <bdi>${e(day)}</bdi>` : 'كل تاريخ النطاق المأذون'}.</p>${parentLink}<section><h2>المقام والاستبعادات</h2><div class="metrics"><span>السجل: ${e(perf.received)}</span><span>المقام المقاس: ${e(perf.denominator)}</span><span>رابحة: ${e(perf.wins)}</span><span>خاسرة: ${e(perf.losses)}</span><span>تعادل: ${e(perf.ties)}</span></div><p>${showRate ? `نسبة الفوز: <bdi>${e(perf.win_rate_pct)}%</bdi> من ${e(perf.denominator)} نتيجة مقاسة` : 'عينة غير كافية لإظهار نسبة الفوز أو إصدار حكم.'}</p>${exclusions?`<ul>${exclusions}</ul>`:'<p>لا استبعادات من مقام النتائج في هذا النطاق.</p>'}<p class="muted">هذه نتائج سعرية نموذجية، لا إثبات ملء أو رسوم أو عائد رأس مال. لا يدل هذا الملف على وجود أرشيف موقّع أو مثبت خارجياً.</p></section><h2>السجل الكامل</h2>${rows.join('') || '<p>لا سجلات في هذا النطاق المعتمد.</p>'}`);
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
