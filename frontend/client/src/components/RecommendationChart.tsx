import React, { Component, lazy, Suspense, useEffect, useState, type ReactNode } from "react";
import { trpc } from "@/lib/trpc";
import { localizedUserTradeEventLabel } from "@/lib/user-trade-event-copy";
import { recordedCandleWindow, recordedDecimal, recordedPrice, recordedShare, recordedUtcTimestamp } from "@/lib/recommendation-chart-values";
import type { RecommendationChartLevel, RecommendationChartPlan } from "@shared/recommendation-chart";

const CandlePlot = lazy(() => import("./RecommendationCandles"));
const levelClass = { entry: "text-cyan-200", stop: "text-rose-200", target: "text-emerald-200" };
const levelName = (level: RecommendationChartLevel, isTrade: boolean) => level.kind === "entry" ? "سعر الدخول" : level.kind === "stop" ? (isTrade ? "وقف الخسارة الحالي" : "الوقف") : `الهدف ${level.number}`;
const plotFallback = <p className="p-3 text-xs text-amber-200">تعذّر عرض الرسم. المستويات المسجلة متاحة نصياً أدناه.</p>;

class PlotBoundary extends Component<{children: ReactNode}, {failed: boolean}> {
  state = {failed: false};
  static getDerivedStateFromError() { return {failed: true}; }
  render() { return this.state.failed ? plotFallback : this.props.children; }
}

function UtcTime({ value }: {value: string}) {
  const stamp = recordedUtcTimestamp(value);
  if (stamp === null) return <span>وقت غير متاح</span>;
  return <time dateTime={value}><bdi dir="ltr">{stamp}</bdi></time>;
}

function Metric({ value, suffix = "" }: {value: string | null; suffix?: string}) {
  return value === null ? <span className="text-slate-400">غير متاح</span> : <bdi dir="ltr" className="break-all font-mono tabular-nums">{value}{suffix}</bdi>;
}

export function TradeResultLimit({ compact = false }: { compact?: boolean }) {
  const limit = "العائد الجزئي أو الكلي: لا ترد القيمة أو أساسها في قراءة Core لهذا السجل.";
  return compact ? <p className="text-xs leading-relaxed text-slate-300">{limit}</p> :
    <section className="rounded-lg border border-white/10 bg-white/[.025] p-2.5 text-xs leading-5" aria-label="أساس النتيجة">
      <h4 className="font-semibold text-slate-100">أساس النتيجة</h4>
      <p className="text-slate-300">{limit} الحجم المتبقي عند توفره من الحجم الأصلي، وليس عائداً. لا يُستنتج أي عائد من الشموع أو حصص الأهداف.</p>
    </section>;
}

/** Market reads never take part in preview binding, confirmation, or trade actions. */
export function RecommendationChart({ asset, market, plan, allowMarket = true, trade }: {
  asset: string;
  market: string;
  plan: RecommendationChartPlan;
  allowMarket?: boolean;
  trade?: { stateLabel: string; remainingLabel: string; latestEvent?: { label: string; timestamp: string } };
}) {
  const supported = allowMarket && /^[A-Z0-9]{3,24}$/.test(asset) && (market === "Spot" || market === "Futures");
  const read = trpc.capitalguard.recommendationChartMarket.useQuery({asset, market: market === "Spot" ? "Spot" : "Futures"}, {
    enabled: supported, retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false,
    staleTime: 0, gcTime: 0,
  });
  // Check result identity even if an older cached response was present during a symbol change.
  const snapshot = supported && read.data?.asset === asset && read.data.market === market ? read.data : null;
  const quote = snapshot?.quote.status === "available" ? snapshot.quote : null;
  const [now, setNow] = useState(Date.now);
  const quoteExpiry = quote ? Math.min(Date.parse(quote.expires_at), read.dataUpdatedAt + quote.remaining_ms) : 0;
  const candleExpiry = snapshot ? Date.parse(snapshot.window_end) + 3_600_000 : 0;
  useEffect(() => {
    setNow(Date.now());
    const timers = [quoteExpiry, candleExpiry].filter(expiry => expiry > Date.now())
      .map(expiry => setTimeout(() => setNow(Date.now()), expiry - Date.now() + 5));
    const resume = () => setNow(Date.now());
    document.addEventListener("visibilitychange", resume);
    return () => {
      timers.forEach(clearTimeout);
      document.removeEventListener("visibilitychange", resume);
    };
  }, [quoteExpiry, candleExpiry]);
  const current = Boolean(quote && quoteExpiry > Math.max(now, Date.now()) && !read.isError && read.fetchStatus !== "paused");
  const candlesStale = snapshot?.candles.status === "stale" || Boolean(snapshot && candleExpiry <= now);
  const candleWindow = recordedCandleWindow(snapshot);
  const present = candleWindow !== null;
  const targetCount = plan.levels.filter(level => level.kind === "target").length;
  const hasLevels = plan.levels.some(level => recordedPrice(level.price) !== null);
  const missingLevel = targetCount === 0 || plan.levels.some(level => recordedPrice(level.price) === null);
  const plot = present || current || hasLevels;
  const failed = supported && (read.isError || read.fetchStatus === "paused");
  const waiting = supported && read.isLoading;
  const showPlannedMetrics = plan.levels.some(level => level.kind !== "entry" && (level.distance_pct !== null || level.reward_risk !== null));
  const levels = <div className="space-y-2">
    <h4 className="text-xs font-semibold text-slate-100">مستويات التوصية</h4>
    {showPlannedMetrics ? <p className="text-xs leading-relaxed text-slate-300">المسافات والعائد إلى المخاطرة من مستويات الخطة في Core، وليست عائداً محققاً.</p> : null}
    <ul className="grid gap-1.5 sm:grid-cols-2">
      {plan.levels.map(level => <li key={`${level.kind}-${level.number}`} className="min-w-0 rounded-md border border-white/10 px-2 py-1.5 text-xs">
        <div className="flex flex-wrap justify-between gap-1"><span className={`font-semibold ${levelClass[level.kind]}`}>{levelName(level, Boolean(trade))}</span><Metric value={recordedPrice(level.price)}/></div>
        <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-slate-300">
          {level.kind !== "entry" && showPlannedMetrics ? <span>المسافة: <Metric value={recordedDecimal(level.distance_pct)} suffix="%"/></span> : null}
          {level.kind === "target" ? <><span>الحصة: <Metric value={recordedShare(level.share_pct)} suffix="%"/></span>{showPlannedMetrics ? <span>العائد/المخاطرة: <Metric value={recordedDecimal(level.reward_risk)} suffix="×"/></span> : null}</> : null}
        </div>
      </li>)}
    </ul>
    {targetCount === 0 ? <p className="text-xs text-slate-300">لا ترد أهداف في قراءة هذا السجل.</p> : null}
  </div>;
  return <section className="mt-4 min-w-0 space-y-3 rounded-2xl border border-cyan-300/20 bg-slate-900/80 p-3 text-sm sm:p-4" aria-label="رسم التوصية" dir="rtl">
    <header className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1">
      <div><h3 className="font-semibold text-cyan-100">رسم التوصية</h3><p className="text-xs text-slate-300"><bdi>{asset}</bdi> · {market === "Spot" ? "فوري" : market === "Futures" ? "عقود آجلة" : "السوق غير معروف"}</p></div>
      {supported ? <button type="button" className="min-h-11 rounded-lg border border-cyan-300/35 px-3 text-xs text-cyan-100 disabled:opacity-50"
        disabled={read.isFetching || read.fetchStatus === "paused"} onClick={() => void read.refetch({cancelRefetch: false})}>تحديث بيانات الرسم</button> : null}
    </header>
    {trade ? <>
      <dl className="grid grid-cols-2 gap-2 text-xs" aria-label="الحالة والحجم المسجلان">
        <div className="min-w-0 rounded-lg border border-white/10 px-2.5 py-2"><dt className="text-slate-300">الحالة</dt><dd className="mt-1 font-semibold text-slate-100">{trade.stateLabel}</dd></div>
        <div className="min-w-0 rounded-lg border border-white/10 px-2.5 py-2"><dt className="text-slate-300">الحجم المتبقي</dt><dd className="mt-1 font-semibold text-slate-100"><bdi>{trade.remainingLabel}</bdi></dd></div>
      <div className="col-span-full rounded-lg border border-white/10 px-2.5 py-2">
        <dt className="text-slate-300">مرحلة المتابعة المسجّلة</dt>
        {trade.latestEvent ? <dd className="mt-1 flex flex-wrap justify-between gap-x-2 font-medium text-slate-100">
          <span>آخر حدث مسجّل: {trade.latestEvent.label}</span><span className="text-slate-300"><UtcTime value={trade.latestEvent.timestamp}/></span>
        </dd> : <dd className="mt-1 text-slate-300">لا أحداث مسجّلة في هذه القراءة.</dd>}
      </div>
      </dl>
      <TradeResultLimit/>
      {levels}
    </> : null}
    <div className="space-y-1 rounded-lg border border-white/10 px-3 py-2 text-xs">
      {quote ? <>
        <p className={current ? "font-medium text-slate-100" : "font-medium text-amber-200"}>
          {current ? "سعر السوق الحالي" : "آخر سعر مُلاحظ؛ غير حديث"}: <Metric value={quote.price}/></p>
        <p className="text-slate-300">المصدر: <bdi>{quote.source.name}</bdi> · وقت المنصة: <UtcTime value={quote.observed_at}/></p>
      </> : <p className="text-amber-200">{waiting ? "جارٍ قراءة سعر السوق من Core…" : "سعر السوق الحالي غير متاح من Core."}</p>}
    </div>
    {snapshot ? <p className="text-xs leading-relaxed text-slate-300">
      مصدر الشموع: <bdi>{snapshot.candle_source.name}</bdi> عبر Core · شمعة ساعة واحدة · آخر {snapshot.window_hours} ساعة مكتملة (UTC).
      {candleWindow ? <> المتاح: {candleWindow.slots.size} من {snapshot.window_hours} شمعة؛ الفراغ يعني غياب بيانات.</> : null}
      {" "}وقت قراءة Core: <UtcTime value={snapshot.as_of}/>.
    </p> : null}
    {failed ? <p role="status" className="text-xs text-amber-200">تعذّر تحديث بيانات السوق من Core. لا تُستخدم القراءة المحتفظ بها كسعر حالي.</p> : null}
    {candlesStale ? <p role="status" className="text-xs text-amber-200">الشموع المعروضة متأخرة؛ أحدث ساعة مكتملة غير متاحة في هذه القراءة.</p> : null}
    {!present ? <p className="rounded-lg border border-amber-300/25 p-2 text-xs text-amber-100" role="status">
      {waiting ? "جارٍ قراءة الشموع من Core…" : hasLevels || current ? "لا تتوفر شموع من Core؛ الرسم يوضح مستويات السعر فقط، دون محور زمني." : "لا تتوفر شموع أو مستويات سعر قابلة للرسم في هذه القراءة."}
    </p> : null}
    {plot ? <>
      <PlotBoundary key={`${asset}:${market}:${snapshot?.window_end ?? "levels"}`}>
        <Suspense fallback={<p className="text-xs text-slate-300">جارٍ تحميل الرسم…</p>}>
          <CandlePlot snapshot={snapshot} plan={plan} freshQuotePrice={current ? quote?.price ?? null : null}/>
        </Suspense>
      </PlotBoundary>
      {missingLevel ? <p className="text-xs text-slate-300">يعرض الرسم الأسعار المسجّلة فقط؛ المستويات غير المتاحة لا تُرسم ولا تُقدّر.</p> : null}
      {present && plan.events.length ? <p className="text-xs text-violet-300">الخط العمودي البنفسجي: وقت حدث مسجّل داخل شمعة متاحة، لا إثبات لسعر تنفيذه.</p> : null}
    </> : null}
    {!trade ? levels : null}
    {!trade ? <section className="border-t border-white/10 pt-2 text-xs" aria-label="الأحداث المسجلة في الرسم">
      <h4 className="font-semibold text-slate-100">الأحداث المسجّلة</h4>
      {plan.events.length ? <><p className="mt-1 text-slate-300">هذه أوقات التسجيل، وليست أسعاراً مستنتجة أو تنفيذ أوامر في البورصة.</p><ul className="mt-1 space-y-1">
        {plan.events.map((event, index) => <li key={index} className="flex flex-wrap justify-between gap-2 text-slate-200"><span>{localizedUserTradeEventLabel(event.event_type)}</span><UtcTime value={event.event_timestamp}/></li>)}
      </ul></> : <p className="mt-1 text-slate-300">لا أحداث مسجّلة في هذه القراءة. لا تستنتج الشموع تفعيل التوصية أو تحقق أهدافها.</p>}
    </section> : null}
  </section>;
}
