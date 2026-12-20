import React from "react";
import { Link } from "wouter";
import { Bell } from "lucide-react";
import { trpc } from "@/lib/trpc";
import { Button } from "@/components/ui/button";
import { CoreReadStamp } from "@/components/TodayBoard";
import { recordedUtcTimestamp } from "@/lib/recommendation-chart-values";
import type { CorePersonalAlerts } from "../../../server/core-adapter";

type Receipt = CorePersonalAlerts["items"][number];
const muted = "text-xs leading-relaxed text-slate-300";
const unavailable = "غير متاح";

function RecordedTime({ value }: { value: string | null }) {
  const utc = recordedUtcTimestamp(value);
  return utc ? <time dateTime={value ?? undefined}><bdi dir="ltr" className="inline-block whitespace-nowrap">{utc}</bdi></time> : <span>{unavailable}</span>;
}

function ReceiptGroup({ reference, receipts }: { reference: string | null; receipts: Receipt[] }) {
  const detail = receipts[0]?.detail_ref;
  return <section className="min-w-0 rounded-xl border border-white/10 bg-slate-950/40 p-3" aria-label={reference ? `تنبيهات ${reference}` : "إيصالات بلا مرجع توصية متاح"}>
    <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-2">
      <h3 className="min-w-0 break-all text-sm font-semibold text-slate-100">{reference ? <>التوصية <bdi>{reference}</bdi></> : "مرجع التوصية: غير متاح"}</h3>
      {detail && receipts.every(row => row.detail_ref === detail)
        ? <Link className="text-xs text-cyan-200 underline underline-offset-2" href={`/recommendations?ref=${encodeURIComponent(detail)}`}>تفاصيل التوصية</Link>
        : <span className={muted}>رابط التفاصيل: غير متاح</span>}
    </div>
    <ul className="mt-2 grid gap-2 md:grid-cols-2">
      {receipts.map((row, index) => <li key={index} className="min-w-0 rounded-lg bg-slate-900/80 p-3">
        <div className="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1">
          <h4 className="text-sm font-medium text-slate-100">{row.alert_type}</h4>
          <span className="rounded bg-slate-950/60 px-2 py-1 text-xs text-cyan-100">{row.delivery_state_label ?? "الحالة: غير متاح"}</span>
        </div>
        <p className={`mt-1 ${muted}`}>المصدر: {row.source}</p>
        <dl className={`mt-2 space-y-0.5 ${muted}`}>
          <div className="flex flex-wrap gap-x-1"><dt>أُنشئ:</dt><dd><RecordedTime value={row.created_at}/></dd></div>
          <div className="flex flex-wrap gap-x-1"><dt>وقت الإرسال:</dt><dd><RecordedTime value={row.sent_at}/></dd></div>
          <div className="flex flex-wrap gap-x-1"><dt>وقت الاطلاع:</dt><dd><RecordedTime value={row.read_at}/></dd></div>
        </dl>
      </li>)}
    </ul>
  </section>;
}

export default function MyAlerts() {
  const query = trpc.capitalguard.myAlerts.useQuery(undefined, { retry: false, refetchOnWindowFocus: false });
  const paused = query.fetchStatus === "paused";
  const read = !paused && !query.isError && query.data?.state === "ready" ? query.data.read : undefined;
  const refusal = query.error?.data?.code === "UNAUTHORIZED" || query.error?.data?.code === "FORBIDDEN";
  const groups = new Map<string | null, Receipt[]>();
  for (const receipt of read?.items ?? []) {
    const group = groups.get(receipt.recommendation_ref);
    if (group) group.push(receipt);
    else groups.set(receipt.recommendation_ref, [receipt]);
  }
  return <section id="my-alerts" aria-labelledby="my-alerts-heading" tabIndex={-1}
    className="mb-3 min-w-0 scroll-mt-6 rounded-2xl border border-white/10 bg-card/75 p-3 outline-none focus-visible:outline-2 focus-visible:outline-cyan-300 sm:p-4">
    <h2 id="my-alerts-heading" className="flex items-center gap-2 font-semibold text-cyan-100"><Bell className="size-4" aria-hidden="true"/>تنبيهاتي</h2>
    <div className="mt-1"><CoreReadStamp source="سجل إرسال تنبيهات الحساب" time={read?.as_of} refreshing={Boolean(read) && query.isFetching}/></div>
    {paused ? <p role="status" className={`mt-2 ${muted}`}>قراءة التنبيهات غير متاحة دون اتصال.</p>
    : query.isError ? <div className="mt-2 flex flex-wrap items-center gap-2">
        <p role="status" className={muted}>{refusal ? "تعذر التحقق من هوية حساب التنبيهات. أعد فتح التطبيق من حسابك الموثق." : "تعذر تحميل إيصالات التنبيهات من Core."}</p>
        {!refusal ? <Button type="button" variant="outline" size="sm" onClick={() => { void query.refetch({ cancelRefetch: false }); }}>أعد قراءة التنبيهات</Button> : null}
      </div>
    : read ? <>
        <p className={`mt-1 ${muted}`}>أحدث إيصالات الإرسال الخاصة بهذا الحساب، من الأحدث إنشاءً. حدّ القراءة من Core: <bdi>{read.coverage.limit}</bdi> إيصالاً. الإرسال المسجّل لا يثبت الاطلاع.</p>
        {groups.size ? <div className="mt-3 grid max-h-[30rem] gap-2 overflow-y-auto rounded-xl focus-visible:outline-2 focus-visible:outline-cyan-300" tabIndex={0} role="region" aria-label="إيصالات التنبيهات حسب التوصية">
          {Array.from(groups, ([reference, receipts]) => <ReceiptGroup key={reference === null ? "unavailable-ref" : `ref:${reference}`} reference={reference} receipts={receipts}/>)}
        </div> : <p className={`mt-2 ${muted}`}>لا توجد إيصالات تنبيهات مسجّلة لهذا الحساب في نطاق القراءة.</p>}
      </>
    : query.isLoading ? <p role="status" className={`mt-2 ${muted}`}>جارٍ قراءة تنبيهات هذا الحساب…</p>
    : <p className={`mt-2 ${muted}`}><strong>سجل تنبيهات هذا الحساب: غير متاح.</strong> {query.data?.state === "unavailable" && "reason" in query.data && query.data.reason ? query.data.reason : "قراءة إيصالات التنبيهات غير متاحة الآن من Core؛ لا يعني ذلك عدم وجود تنبيهات."}</p>}
  </section>;
}
