import React from "react";
import { Link } from "wouter";
import { ArrowUpLeft, Bell, ClipboardList, Layers3 } from "lucide-react";
import { StatusPill } from "@/components/finance-ui";
import { recordedShare, recordedUtcTimestamp } from "@/lib/recommendation-chart-values";
import { localizedUserTradeEventLabel } from "@/lib/user-trade-event-copy";
import type { CoreAnalystDashboard, CoreTraderRecommendation } from "../../../server/core-adapter";

const card = "min-w-0 rounded-2xl border border-white/10 bg-card/75 p-3 sm:p-4";
const muted = "text-xs leading-relaxed text-slate-300";
const unavailable = "غير متاح";
const focus = "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-cyan-300";

export function CoreReadStamp({ source, time, refreshing }: {source: string; time: unknown; refreshing?: boolean}) {
  const utc = recordedUtcTimestamp(time);
  return <p className="flex flex-wrap gap-x-1.5 gap-y-0.5 text-[11px] leading-relaxed text-slate-300">
    <span>{source} من Core</span><span>· {refreshing ? "آخر قراءة ناجحة" : "وقت القراءة"}:</span>
    {utc ? <time dateTime={typeof time === "string" ? time : undefined}><bdi className="inline-block whitespace-nowrap" dir="ltr">{utc}</bdi></time> : <span>غير متاح</span>}
  </p>;
}

function Note({ children }: {children: React.ReactNode}) {
  return <p className="mt-3 rounded-lg border border-dashed border-white/12 p-2.5 text-xs leading-relaxed text-slate-300">{children}</p>;
}

const activeStates = new Set(["ACTIVATED", "PENDING_ACTIVATION", "WATCHLIST"]);
function publicRefValid(value: unknown): value is string {
  if (typeof value !== "string" || !value.length || value.length > 80 || value.trim() !== value || /[\u0000-\u001f]/.test(value)) return false;
  try { encodeURIComponent(value); return true; } catch { return false; }
}
function tradeHref(ref: string) { return `/recommendations?ref=${encodeURIComponent(ref)}`; }
const eventValid = (event: {event_type: string} | null | undefined) => typeof event?.event_type === "string" && Boolean(event.event_type.trim());
function recentPersonalEvents(items: CoreTraderRecommendation[]) {
  return items.flatMap(item => Array.isArray(item.timeline) ? item.timeline.filter(eventValid).map((event, index) => ({ event, item, index,
    instant: recordedUtcTimestamp(event.event_timestamp) === null ? null : Date.parse(event.event_timestamp) })) : [])
    .sort((a,b) => a.instant === null ? (b.instant === null ? 0 : 1) : b.instant === null ? -1 : b.instant - a.instant).slice(0,6);
}

export function TodayTracked({ items, asOf, refreshing, readNote }: {items: CoreTraderRecommendation[] | undefined; asOf: unknown; refreshing: boolean; readNote: string | null}) {
  const safe = (items ?? []).filter(row => row && publicRefValid(row.public_ref) && typeof row.asset === "string" && row.asset.trim());
  const attention = safe.filter(item => activeStates.has(item.status)).slice(0,3);
  const events = recentPersonalEvents(safe);
  const hasInvalidRecords = items !== undefined && safe.length !== items.length;
  const eventsIncomplete = hasInvalidRecords || safe.some(item => !Array.isArray(item.timeline) || item.timeline.some(event => !eventValid(event)));
  return <div className="grid items-start gap-3 xl:grid-cols-[minmax(0,1.5fr)_minmax(0,1fr)]">
    <section className={`${card} border-cyan-300/25`} aria-labelledby="today-attention-heading">
      <h2 id="today-attention-heading" className="flex items-center gap-2 font-semibold text-cyan-100"><Layers3 className="size-4" aria-hidden="true"/>توصياتك المتتبعة · ما يحتاج انتباهك</h2>
      <div className="mt-1"><CoreReadStamp source="سجل التوصيات الشخصية" time={asOf} refreshing={refreshing}/></div>
      <p className="mt-1 text-xs text-slate-300">حتى ثلاثة سجلات مفعّلة أو معلقة من آخر قراءة، بترتيب Core. لا تعني القائمة أن إجراءً مطلوب أو أن أمراً نُفذ في البورصة.</p>
      {readNote ? <Note>{readNote}</Note> : attention.length ? <ul className="mt-3 space-y-2">
        {attention.map(item => {
          const latest = Array.isArray(item.timeline) ? item.timeline[0] : undefined;
          const share = item.status === "ACTIVATED" && recordedUtcTimestamp(asOf) !== null ? recordedShare(item.open_size_percent) : null;
          const remaining = item.status !== "ACTIVATED" ? "لا مركز مفتوح" : share === null ? unavailable : `${share}%`;
          return <li key={item.public_ref}><Link href={tradeHref(item.public_ref)} className={`block min-w-0 space-y-1 rounded-xl border border-white/12 bg-slate-950/45 px-3 py-2.5 hover:border-cyan-300/40 ${focus}`}>
            <div className="flex flex-wrap items-center justify-between gap-2"><span className="font-semibold"><bdi>{item.asset}</bdi></span><StatusPill value={item.status}/></div>
            <p className={muted}>المتبقي من الحجم الأصلي: <bdi className="font-semibold text-slate-100">{remaining}</bdi></p>
            <p className={muted}>آخر حدث مسجّل: {latest && eventValid(latest) ? localizedUserTradeEventLabel(latest.event_type) : unavailable}
              {latest && eventValid(latest) ? <> · <bdi dir="ltr" className="inline-block whitespace-nowrap">{recordedUtcTimestamp(latest.event_timestamp) ?? "وقت غير متاح"}</bdi></> : null}</p>
            <span className="inline-flex items-center gap-1 text-xs text-cyan-200">التفاصيل والإدارة <ArrowUpLeft className="size-3" aria-hidden="true"/></span>
          </Link></li>;
        })}
      </ul> : <Note>{hasInvalidRecords ? "غير متاح: تعذر عرض السجلات من هذه القراءة." : refreshing ? "لم تُظهر آخر قراءة ناجحة سجلات مفعّلة أو معلقة في هذا النطاق." : "لا توجد سجلات مفعّلة أو معلقة في القراءة الحالية."}</Note>}
    </section>
    <section className={card} aria-labelledby="today-events-heading">
      <h2 id="today-events-heading" className="flex items-center gap-2 font-semibold text-cyan-100"><Bell className="size-4" aria-hidden="true"/>أحدث أحداثك المسجّلة</h2>
      <div className="mt-1"><CoreReadStamp source="أحداث السجل الشخصي" time={asOf} refreshing={refreshing}/></div>
      <p className="mt-1 text-xs text-slate-300">من أحدث السجلات التي أعادها Core، وحتى ثمانية أحداث لكل سجل. وقت الحدث غير وقت القراءة.</p>
      {readNote ? <Note>{readNote}</Note> : events.length ? <ol className="mt-3 space-y-2">
        {events.map(({event,item,index}) => <li key={`${item.public_ref}-${index}`} className="min-w-0 rounded-lg bg-slate-950/45 px-2.5 py-2">
          <p className="text-xs font-medium text-slate-100">{localizedUserTradeEventLabel(event.event_type)} · <bdi>{item.asset}</bdi></p>
          <div className="mt-1 flex flex-wrap items-baseline justify-between gap-x-2 gap-y-0.5 text-[11px] text-slate-300">
            <Link className={`max-w-full break-all text-cyan-200 underline underline-offset-2 ${focus}`} href={tradeHref(item.public_ref)}><bdi>{item.display_ref || item.public_ref}</bdi></Link>
            <bdi dir="ltr" className="inline-block whitespace-nowrap">{recordedUtcTimestamp(event.event_timestamp) ?? "وقت غير متاح"}</bdi>
          </div>
        </li>)}
      </ol> : <Note>{eventsIncomplete ? "سجل الأحداث غير متاح في هذه القراءة." : refreshing ? "لا توجد أحداث متاحة في آخر قراءة ناجحة." : "لا توجد أحداث متاحة في القراءة الحالية."}</Note>}
      <p className="mt-3 border-t border-white/10 pt-2 text-xs text-slate-300">هذه أحداث لدورة حياة التوصية، وليست إيصالات تنبيه للحساب.</p>
    </section>
  </div>;
}

// No account-scoped alert receipt read exists. Do not substitute events or browser notifications.
export function MyAlerts() {
  return <section id="my-alerts" aria-labelledby="my-alerts-heading" tabIndex={-1}
    className={`${card} mb-3 scroll-mt-6 outline-none focus-visible:outline-2 focus-visible:outline-cyan-300`}>
    <h2 id="my-alerts-heading" className="flex items-center gap-2 font-semibold text-cyan-100"><Bell className="size-4" aria-hidden="true"/>تنبيهاتي</h2>
    <div className="mt-2 flex flex-wrap items-baseline gap-x-2 gap-y-1">
      <p className="text-sm font-medium text-slate-100">سجل تنبيهات هذا الحساب: <strong>غير متاح</strong></p>
      <p className={muted}>وقت القراءة: غير متاح</p>
    </div>
    <p className={`mt-1 ${muted}`}>لا توفر قراءات Core الحالية إيصالات تنبيهات لهذا الحساب مع مرجع التوصية وحالة التسليم. لذلك لا تُعرض تنبيهات مجمّعة بالتوصية هنا؛ هذا لا يعني أنك لم تتلقَّ تنبيهات.</p>
  </section>;
}

export function TodayDrafts({ canCreate }: {canCreate: boolean}) {
  return <section className={card} aria-labelledby="today-drafts-heading">
    <h2 id="today-drafts-heading" className="flex items-center gap-2 font-semibold"><ClipboardList className="size-4 text-cyan-200" aria-hidden="true"/>المسودات وما بانتظار المراجعة</h2>
    <p className="mt-1 text-sm text-slate-200"><strong>غير متاح.</strong> لا تعيد قراءة Core القائمة قائمةً لمسودات التوصيات أو مراجعاتها. هذا لا يعني عدم وجودها.</p>
    <p className={`mt-1 ${muted}`}>{canCreate ? "المعاينة الموقّعة والتأكيد يبقيان داخل رحلة الإنشاء القائمة." : "إنشاء التوصيات غير متاح لهذا الحساب بصلاحياته الحالية."}</p>
  </section>;
}

function declaredCount(value: unknown) {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? String(value) : unavailable;
}

export function TodayAnalyst({ data, refreshing, loading }: {data?: CoreAnalystDashboard; refreshing: boolean; loading: boolean}) {
  const accepted = data?.ok === true && recordedUtcTimestamp(data.as_of) !== null ? data : undefined;
  const code = accepted?.profile?.analyst_code;
  const dossier = typeof code === "string" && /^[A-Z0-9-]{1,40}$/.test(code) ? `/analysts/${encodeURIComponent(code)}#analyst-recommendations` : null;
  return <section className={card} aria-labelledby="today-analyst-heading">
    <h2 id="today-analyst-heading" className="font-semibold text-cyan-100">سجل توصيات المحلل</h2>
    <div className="mt-1"><CoreReadStamp source="لوحة المحلل المملوكة" time={accepted?.as_of} refreshing={refreshing && Boolean(accepted)}/></div>
    {!accepted ? <Note>{loading ? "جارٍ قراءة لوحة المحلل…" : "قراءة سجل المحلل غير متاحة."}</Note> : <dl className="mt-2 grid grid-cols-2 gap-2 text-xs">
      <div className="rounded-lg bg-slate-950/50 p-2.5"><dt>توصيات المحلل المفعّلة</dt><dd className="mt-1 font-semibold"><bdi>{declaredCount(accepted.health?.active_recommendations)}</bdi></dd></div>
      <div className="rounded-lg bg-slate-950/50 p-2.5"><dt>العينة المغلقة ذات نتيجة مقاسة</dt><dd className="mt-1 font-semibold"><bdi>{declaredCount(accepted.health?.sample_size)}</bdi></dd></div>
    </dl>}
    <p className={`mt-2 ${muted}`}>تفاصيل توصيات النشر الفردية وحجمها وأحداثها غير متاحة في هذه القراءة. لا تُخلط مع سجلات المتابعة الشخصية.</p>
    <div className="mt-2 flex flex-wrap gap-3 text-xs text-cyan-200">
      {dossier ? <Link href={dossier} className={`underline ${focus}`}>عرض سجل توصياتي بحسب السوق والفترة</Link> : null}
      <a href="#private-ledger" className={`underline ${focus}`}>انتقل إلى سجل الأداء الخاص</a>
    </div>
  </section>;
}
