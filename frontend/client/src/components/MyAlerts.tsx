import React from "react";
import { Link } from "wouter";
import { Bell } from "lucide-react";
import { trpc } from "@/lib/trpc";
import { Button } from "@/components/ui/button";
import { adenTime } from "@/lib/face";
import type { CorePersonalAlerts } from "../../../server/core-adapter";

type Alert = CorePersonalAlerts["items"][number];
const muted = "text-xs leading-relaxed text-slate-300";

function Time({ value }: { value: string | null }) {
  const text = adenTime(value);
  return text ? <time dateTime={value ?? undefined}><bdi dir="ltr" className="tabular-nums">{text}</bdi></time> : null;
}

function AlertRow({ alert, onRead, reading }: { alert: Alert; onRead: (id: number) => void; reading: boolean }) {
  return <li className="min-w-0 rounded-lg bg-slate-900/80 p-3">
    <div className="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1">
      <h4 className="text-sm font-medium text-slate-100">
        {alert.alert_type}
        {alert.asset ? <> · <bdi dir="ltr">{alert.asset}</bdi>{alert.side ? <> {alert.side}</> : null}</> : null}
      </h4>
      <span className={`rounded px-2 py-1 text-xs ${alert.failed ? "bg-rose-400/10 text-rose-200" : "bg-slate-950/60 text-cyan-100"}`}>
        {alert.delivery_state_label}
      </span>
    </div>
    <p className="mt-1 text-sm text-slate-200">{alert.title}</p>
    {alert.detail ? <p className={`mt-1 whitespace-pre-line ${muted}`}>{alert.detail}</p> : null}
    {(alert.share || alert.remaining || alert.result_pct) ? <p className="mt-1 flex flex-wrap gap-x-3 text-sm">
      {alert.share ? <span>الحصة <bdi dir="ltr" className="tabular-nums font-semibold">{alert.share}</bdi></span> : null}
      {alert.remaining ? <span>المتبقي <bdi dir="ltr" className="tabular-nums font-semibold">{alert.remaining}</bdi></span> : null}
      {alert.result_pct ? <span>النتيجة <bdi dir="ltr" className="tabular-nums font-semibold">{alert.result_pct}</bdi></span> : null}
    </p> : null}
    {alert.failed && alert.failure_step_ar
      ? <p role="alert" className="mt-1 text-xs leading-relaxed text-rose-200">{alert.failure_step_ar}</p> : null}
    <div className={`mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 ${muted}`}>
      <span><Time value={alert.created_at} /></span>
      {alert.recommendation_ref
        ? <Link className="inline-flex min-h-11 items-center text-cyan-200 underline underline-offset-2"
            href={`/record/${encodeURIComponent(alert.recommendation_ref)}?layer=${alert.record_layer ?? "follower"}`}>سجل التوصية</Link>
        : null}
      {alert.read_at
        ? <span>اطّلعت عليه: <Time value={alert.read_at} /></span>
        : <Button type="button" variant="outline" size="sm" disabled={reading}
            onClick={() => onRead(alert.alert_id)}>سجّل اطلاعي</Button>}
    </div>
  </li>;
}

export default function MyAlerts() {
  const utils = trpc.useUtils();
  const query = trpc.capitalguard.myAlerts.useQuery(undefined, { retry: false, refetchOnWindowFocus: false });
  const markRead = trpc.capitalguard.markAlertRead.useMutation({
    onSuccess: () => { void utils.capitalguard.myAlerts.invalidate(); },
  });
  const paused = query.fetchStatus === "paused";
  const read = !paused && !query.isError && query.data?.state === "ready" ? query.data.read : undefined;
  const refusal = query.error?.data?.code === "UNAUTHORIZED" || query.error?.data?.code === "FORBIDDEN";
  return <section id="my-alerts" aria-labelledby="my-alerts-heading" tabIndex={-1}
    className="mb-3 min-w-0 scroll-mt-6 rounded-2xl border border-white/10 bg-card/75 p-3 outline-none focus-visible:outline-2 focus-visible:outline-cyan-300 sm:p-4">
    <h2 id="my-alerts-heading" className="flex items-center gap-2 font-semibold text-cyan-100"><Bell className="size-4" aria-hidden="true"/>تنبيهاتي</h2>
    <p className={`mt-1 ${muted}`}>{read ? <>آخر تحديث: <Time value={read.as_of} /></> : null}</p>
    {paused ? <p role="status" className={`mt-2 ${muted}`}>أنت غير متصل الآن؛ تنبيهاتك محفوظة وتظهر عند عودة الاتصال.</p>
    : query.isError ? <div className="mt-2 flex flex-wrap items-center gap-2">
        <p role="status" className={muted}>{refusal ? "تعذر التحقق من هوية حساب التنبيهات. أعد فتح التطبيق من حسابك الموثق." : "تعذر تحميل تنبيهاتك الآن."}</p>
        {!refusal ? <Button type="button" variant="outline" onClick={() => { void query.refetch({ cancelRefetch: false }); }}>أعد قراءة التنبيهات</Button> : null}
      </div>
    : read ? <>
        {query.isFetching ? <p role="status" className={`mt-1 ${muted}`}>جارٍ التحديث؛ المعروض من آخر قراءة ناجحة.</p> : null}
        {read.items.length ? <ul className="mt-3 grid max-h-[30rem] gap-2 overflow-y-auto rounded-xl focus-visible:outline-2 focus-visible:outline-cyan-300" tabIndex={0} aria-label="تنبيهاتي">
          {read.items.map(alert => <AlertRow key={alert.alert_id} alert={alert}
            reading={markRead.isPending} onRead={id => markRead.mutate({ alertId: id })} />)}
        </ul> : <p className={`mt-2 ${muted}`}>لا تنبيهات بعد. تابع توصية من قناتها وستصلك أحداثها هنا وفي تيليجرام.</p>}
        {markRead.isError ? <p role="alert" className="mt-2 text-xs text-rose-200">{markRead.error.message}</p> : null}
      </>
    : query.isLoading ? <p role="status" className={`mt-2 ${muted}`}>جارٍ قراءة تنبيهاتك…</p>
    : <p className={`mt-2 ${muted}`}>{query.data?.state === "unavailable" && "reason" in query.data && query.data.reason
        ? query.data.reason : "قراءة تنبيهاتك غير مكتملة الآن؛ لا يعني ذلك عدم وجود تنبيهات. أعد القراءة بعد قليل."}</p>}
  </section>;
}
