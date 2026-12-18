import React, { Component, lazy, Suspense, useEffect, useState, type ReactNode } from "react";
import { trpc } from "@/lib/trpc";
import { localizedUserTradeEventLabel } from "@/lib/user-trade-event-copy";
import type { RecommendationChartLevel, RecommendationChartPlan } from "@shared/recommendation-chart";

const CandlePlot = lazy(() => import("./RecommendationCandles"));
const timeText = new Intl.DateTimeFormat("ar", { timeZone: "UTC", year: "numeric", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });
const levelClass = { entry: "text-cyan-200", stop: "text-rose-200", target: "text-emerald-200" };
const levelName = (level: RecommendationChartLevel) => level.kind === "entry" ? "الدخول" : level.kind === "stop" ? "الوقف" : `الهدف ${level.number}`;
const plotFallback = <p className="p-3 text-xs text-amber-200">تعذّر عرض الرسم. المستويات المسجلة متاحة نصياً أدناه.</p>;

class PlotBoundary extends Component<{children: ReactNode}, {failed: boolean}> {
  state = {failed: false};
  static getDerivedStateFromError() { return {failed: true}; }
  render() { return this.state.failed ? plotFallback : this.props.children; }
}

function UtcTime({ value }: {value: string}) {
  const stamp = Date.parse(value);
  if (!Number.isFinite(stamp) || !/(?:Z|[+-]\d\d:\d\d)$/.test(value)) return <span>وقت غير متاح</span>;
  return <time dateTime={value}><bdi>{timeText.format(new Date(stamp))} UTC</bdi></time>;
}

function Metric({ value, suffix = "" }: {value: string | null; suffix?: string}) {
  return value === null ? <span className="text-slate-400">غير متاح</span> : <bdi dir="ltr" className="break-all font-mono tabular-nums">{value}{suffix}</bdi>;
}

/** Market reads never take part in preview binding, confirmation, or trade actions. */
export function RecommendationChart({ asset, market, plan }: {asset: string; market: string; plan: RecommendationChartPlan}) {
  const supported = /^[A-Z0-9]{3,24}$/.test(asset) && (market === "Spot" || market === "Futures");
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
  const present = Boolean(snapshot?.candles.rows.length && snapshot.candles.status !== "unavailable");
  const failed = read.isError || read.fetchStatus === "paused";
  return <section className="mt-4 min-w-0 space-y-3 rounded-2xl border border-cyan-300/20 bg-slate-900/80 p-3 text-sm sm:p-4" aria-label="رسم التوصية" dir="rtl">
    <header className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1">
      <div><h3 className="font-semibold text-cyan-100">رسم التوصية</h3><p className="text-xs text-slate-300"><bdi>{asset}</bdi> · {market === "Spot" ? "فوري" : market === "Futures" ? "عقود آجلة" : "السوق غير معروف"}</p></div>
      {supported ? <button type="button" className="min-h-11 rounded-lg border border-cyan-300/35 px-3 text-xs text-cyan-100 disabled:opacity-50"
        disabled={read.isFetching || read.fetchStatus === "paused"} onClick={() => void read.refetch({cancelRefetch: false})}>تحديث بيانات الرسم</button> : null}
    </header>
    <div className="space-y-1 rounded-lg border border-white/10 px-3 py-2 text-xs">
      {quote ? <>
        <p className={current ? "font-medium text-slate-100" : "font-medium text-amber-200"}>
          {current ? "سعر السوق الحالي" : "آخر سعر مُلاحظ؛ غير حديث"}: <Metric value={quote.price}/></p>
        <p className="text-slate-300">المصدر: <bdi>{quote.source.name}</bdi> · وقت المنصة: <UtcTime value={quote.observed_at}/></p>
      </> : <p className="text-amber-200">{read.isLoading ? "جارٍ قراءة سعر السوق من Core…" : "سعر السوق الحالي غير متاح من Core."}</p>}
    </div>
    {snapshot ? <p className="text-xs leading-relaxed text-slate-300">
      مصدر الشموع: <bdi>{snapshot.candle_source.name}</bdi> عبر Core · شمعة ساعة واحدة · آخر {snapshot.window_hours} ساعة مكتملة (UTC).
      {present ? <> المتاح: {snapshot.candles.rows.length} من {snapshot.window_hours} شمعة؛ الفراغ يعني غياب بيانات.</> : null}
      {" "}وقت قراءة Core: <UtcTime value={snapshot.as_of}/>.
    </p> : null}
    {failed ? <p role="status" className="text-xs text-amber-200">تعذّر تحديث بيانات السوق من Core. لا تُستخدم القراءة المحتفظ بها كسعر حالي.</p> : null}
    {candlesStale ? <p role="status" className="text-xs text-amber-200">الشموع المعروضة متأخرة؛ أحدث ساعة مكتملة غير متاحة في هذه القراءة.</p> : null}
    {present && snapshot ? <>
      <PlotBoundary key={`${asset}:${market}:${snapshot.window_end}`}>
        <Suspense fallback={<p className="text-xs text-slate-300">جارٍ تحميل الرسم…</p>}>
          <CandlePlot snapshot={snapshot} plan={plan} freshQuotePrice={current ? quote?.price ?? null : null}/>
        </Suspense>
      </PlotBoundary>
      <p className="text-xs leading-relaxed text-slate-300"><span className="text-cyan-200">دخول</span> · <span className="text-rose-200">وقف</span> · <span className="text-emerald-200">أهداف</span>{current ? <> · <span className="text-amber-200">السعر الحالي</span></> : null}{plan.events.length ? <> · <span className="text-violet-300">حدث مسجّل ضمن شمعة</span></> : null}</p>
    </> : <p className="rounded-lg border border-amber-300/25 p-2 text-xs text-amber-100" role="status">
      {read.isLoading ? "جارٍ قراءة الشموع من Core…" : "لا تتوفر شموع من Core؛ تُعرض المستويات والأحداث نصياً."}
    </p>}
    <h4 className="text-xs font-semibold text-slate-100">مستويات التوصية</h4>
    <p className="text-xs leading-relaxed text-slate-300">المسافات محسوبة من سعر الدخول وباتجاه الصفقة. العائد إلى المخاطرة لكل هدف تقديري عند مستويات الخطة، وليس نتيجة تداول أو عائداً بالرافعة.</p>
    <ul className="space-y-1.5">
      {plan.levels.map(level => <li key={`${level.kind}-${level.number}`} className="rounded-md border border-white/10 px-2 py-1.5 text-xs">
        <div className="flex flex-wrap justify-between gap-1"><span className={`font-semibold ${levelClass[level.kind]}`}>{levelName(level)}</span><Metric value={level.price}/></div>
        <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-slate-300">
          {level.kind !== "entry" ? <span>المسافة: <Metric value={level.distance_pct} suffix="%"/></span> : null}
          {level.kind === "target" ? <><span>الحصة: <Metric value={level.share_pct} suffix="%"/></span><span>العائد/المخاطرة: <Metric value={level.reward_risk} suffix="×"/></span></> : null}
        </div>
      </li>)}
    </ul>
    <section className="border-t border-white/10 pt-2 text-xs" aria-label="الأحداث المسجلة في الرسم">
      <h4 className="font-semibold text-slate-100">الأحداث المسجّلة</h4>
      {plan.events.length ? <><p className="mt-1 text-slate-300">هذه أوقات التسجيل، وليست أسعاراً مستنتجة أو تنفيذ أوامر في البورصة.</p><ul className="mt-1 space-y-1">
        {plan.events.map((event, index) => <li key={index} className="flex flex-wrap justify-between gap-2 text-slate-200"><span>{localizedUserTradeEventLabel(event.event_type)}</span><UtcTime value={event.event_timestamp}/></li>)}
      </ul></> : <p className="mt-1 text-slate-300">لا أحداث مسجّلة في هذه القراءة. لا تستنتج الشموع تفعيل التوصية أو تحقق أهدافها.</p>}
    </section>
  </section>;
}
