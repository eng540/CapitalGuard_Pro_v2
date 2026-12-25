import React, { Component, lazy, Suspense, useEffect, useRef, useState, type ReactNode } from "react";
import { trpc } from "@/lib/trpc";
import { localizedUserTradeEventLabel } from "@/lib/user-trade-event-copy";
import { recordedCandleWindow, recordedDecimal, recordedPrice, recordedShare, recordedUtcTimestamp } from "@/lib/recommendation-chart-values";
import type { RecommendationChartLevel, RecommendationChartPlan } from "@shared/recommendation-chart";
import type { CoreRecordedTradeResult } from "../../../server/core-adapter";

const CandlePlot = lazy(() => import("./RecommendationCandles"));
const levelClass = { entry: "text-cyan-200", stop: "text-rose-200", target: "text-emerald-200" };
const levelName = (level: RecommendationChartLevel, isTrade: boolean) => level.kind === "entry"
  ? level.label === "zone_edge_1" ? "حافة المنطقة الأولى" : level.label === "zone_edge_2" ? "حافة المنطقة الثانية"
    : level.label?.startsWith("entry_leg_") ? `مستوى الدخول ${level.number}` : "سعر الدخول"
  : level.kind === "stop" ? (isTrade ? "وقف الخسارة الحالي" : "الوقف") : `الهدف ${level.number}`;
const plotFallback = <p className="p-3 text-xs text-amber-200">تعذّر عرض الرسم. راجع قائمة المستويات المسجلة.</p>;

class PlotBoundary extends Component<{children: ReactNode}, {failed: boolean}> {
  state = {failed: false};
  static getDerivedStateFromError() { return {failed: true}; }
  render() { return this.state.failed ? plotFallback : this.props.children; }
}

function UtcTime({ value }: {value: string}) {
  const stamp = recordedUtcTimestamp(value);
  if (stamp === null) return <span>وقت غير متاح</span>;
  return <time dateTime={value}><bdi dir="ltr" className="inline-block whitespace-nowrap">{stamp}</bdi></time>;
}

function Metric({ value, suffix = "" }: {value: string | null; suffix?: string}) {
  return value === null ? <span className="text-slate-400">غير متاح</span> : <bdi dir="ltr" className="break-all font-mono tabular-nums">{value}{suffix}</bdi>;
}

const closedBasisLabel = {
  WEIGHTED_COMPLETE: "عائد سعري كلي على أساس خروجات موزونة",
  LAST_EXIT_ONLY: "قيمة مسجّلة على أساس آخر خروج فقط. العائد الكلي غير مثبت.",
  EXITS_INCOMPLETE: "قيمة مسجّلة بدليل خروجات غير مكتمل. العائد الكلي غير مثبت.",
  UNCONFIRMED: "قيمة مسجّلة بأساس غير مؤكد. العائد الكلي غير مثبت.",
  NO_RESULT: "لا نتيجة سعريّة مسجّلة قابلة للعرض.",
};

function TradeResultEvidence({ remainingLabel, result, levels }: { remainingLabel: string; result?: CoreRecordedTradeResult; levels: RecommendationChartLevel[] }) {
  const closed = result?.closed;
  const partial = result?.partial_exit;
  const targetExits = result?.target_exits ?? [];
  const missing = levels.filter(level => level.kind === "target" && !targetExits.some(exit => exit.target_number === level.number));
  return <section className="rounded-lg border border-white/10 bg-white/[.025] p-2.5 text-xs leading-5" aria-label="أساس النتيجة">
    <h4 className="font-semibold text-slate-100">أساس النتيجة</h4>
    <dl className="my-2 grid gap-1.5 [grid-template-columns:repeat(auto-fit,minmax(min(100%,8rem),1fr))]">
      <div className="rounded-md bg-slate-950/60 px-2 py-1.5">
        <dt className="text-slate-300">{closed ? "النتيجة المسجّلة عند الإغلاق" : "أساس النتيجة الكلية"}</dt>
        <dd className="font-semibold text-slate-100"><Metric value={closed?.value ?? null} suffix="%" /></dd>
        {closed && <dd className="text-slate-300">{closed.reason === "NOT_ACTIVATED" ? "لا تفعيل مسجّل لهذه الصفقة." : closedBasisLabel[closed.coverage]}</dd>}
      </div>
      <div className="rounded-md bg-slate-950/60 px-2 py-1.5">
        <dt className="text-slate-300">{partial ? "آخر خروج جزئي يدوي" : "أساس النتيجة الجزئية"}</dt>
        {partial ? <><dd className="text-slate-100">عائد سعر هذا الخروج: <Metric value={partial.value} suffix="%" /> · الحصة من الأصل: <Metric value={partial.share_pct} suffix="%" /></dd>
          <dd className="text-slate-300"><UtcTime value={partial.time} /> · ليس عائدًا جزئيًا متراكمًا أو كليًا.</dd></>
          : <dd className="text-slate-100">غير متاح</dd>}
      </div>
      <div className="rounded-md bg-slate-950/60 px-2 py-1.5"><dt className="text-slate-300">الحجم المتبقي</dt><dd className="font-semibold text-slate-100"><bdi>{remainingLabel}</bdi></dd></div>
    </dl>
    <h5 className="font-semibold text-slate-100">الحصص المنجزة من الأهداف</h5>
    {targetExits.length ? <><ul className="my-1 grid gap-1">
      {targetExits.map(exit => <li key={exit.target_number} className="rounded-md bg-slate-950/60 px-2 py-1">
        الهدف {exit.target_number} وقت التسجيل: <Metric value={exit.share_pct} suffix="%" /> · <UtcTime value={exit.time} />
      </li>)}
      {missing.map(level => <li key={`unproved-${level.number}`} className="text-slate-300">الهدف {level.number}: غير متاح</li>)}
    </ul><p className="text-slate-300">الحصص للوقائع المسجّلة وقتها، وليست حصص الخطة الحالية.</p></>
      : <p className="text-slate-300">الحصص المنجزة غير متاحة من دليل هذا السجل.</p>}
    {!closed && !partial && <p className="mt-1 text-slate-300">العائد الجزئي أو الكلي: لا ترد القيمة أو أساسها في القراءة الحالية لهذا السجل.</p>}
  </section>;
}

type TradeTimeline = RecommendationChartPlan["events"];
type TradeDetail = {
  stateLabel: string;
  remainingLabel: string;
  protectionLabel: string;
  source: {label: string; ref: string};
  timeline: TradeTimeline | null;
  recordedResult?: CoreRecordedTradeResult;
};

function recordedLevelEvidence(timeline: TradeTimeline) {
  // Core orders recent events newest first, with its DB tie-breaker. Later edits
  // may replace the price at a numbered slot, without changing older hit events.
  const targets = new Set<string>();
  let stopHit = false;
  let targetsRevised = false;
  let stopRevised = false;
  for (const {event_type} of timeline) {
    switch (event_type) {
      case "SOURCE_TARGETS_UPDATED": targetsRevised = true; break;
      case "SOURCE_SL_UPDATED":
      case "MANUAL_STOP_MOVED_TO_BREAKEVEN": stopRevised = true; break;
      case "SL_HIT": if (!stopRevised) stopHit = true; break;
      default:
        if (!targetsRevised && /^TP[1-9]\d*_HIT$/.test(event_type)) targets.add(event_type);
    }
  }
  return {targets, stopHit};
}

function LevelEvidence({ label, recorded }: { label: string; recorded: boolean }) {
  return <span className="flex flex-wrap items-baseline gap-x-1">{label}: <span className={recorded ? "font-semibold text-cyan-200" : "text-slate-300"}>
    {recorded ? "تحقق مسجّل" : "غير متاح"}
  </span></span>;
}

/** Market reads never take part in preview binding, confirmation, or trade actions. */
export function RecommendationChart({ asset, market, plan, allowMarket = true, trade }: {
  asset: string;
  market: string;
  plan: RecommendationChartPlan;
  allowMarket?: boolean;
  trade?: TradeDetail;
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
  const timeline = trade?.timeline ?? [];
  const latestEvent = timeline[0];
  const levelEvidence = trade ? recordedLevelEvidence(timeline) : null;
  const plotHeading = useRef<HTMLHeadingElement>(null);
  const timelineHeading = useRef<HTMLHeadingElement>(null);
  const goTo = (heading: HTMLHeadingElement | null) => {
    heading?.focus({preventScroll: true});
    heading?.scrollIntoView?.({block: "start"});
  };
  const levels = <div className="space-y-2">
    <h4 className="text-xs font-semibold text-slate-100">مستويات التوصية</h4>
    {trade ? <p className="text-xs leading-relaxed text-slate-300">حالة التحقق من أحداث هذا السجل فقط. «غير متاح» لا يعني عدم التحقق. لا يُنسب حدث أقدم إلى مستوى تغيّر بعده.</p> : null}
    {showPlannedMetrics ? <p className="text-xs leading-relaxed text-slate-300">المسافات والعائد إلى المخاطرة من مستويات الخطة في السجل، وليست عائداً محققاً.</p> : null}
    <ul className={trade ? "grid gap-1.5" : "grid gap-1.5 sm:grid-cols-2"}>
      {plan.levels.map((level, index) => <li key={`${level.kind}-${level.number}-${index}`} className="min-w-0 rounded-md border border-white/10 px-2 py-1.5 text-xs">
        <div className="flex flex-wrap justify-between gap-1"><span className={`font-semibold ${levelClass[level.kind]}`}>{levelName(level, Boolean(trade))}</span><Metric value={recordedPrice(level.price)}/></div>
        <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-slate-300">
          {level.kind !== "entry" && showPlannedMetrics ? <span>المسافة: <Metric value={recordedDecimal(level.distance_pct)} suffix="%"/></span> : null}
          {(level.kind === "target" || level.label) ? <><span>{trade ? "الحصة المخططة" : "الحصة"}: <Metric value={recordedShare(level.share_pct)} suffix="%"/></span>{showPlannedMetrics ? <span>العائد/المخاطرة: <Metric value={recordedDecimal(level.reward_risk)} suffix="×"/></span> : null}</> : null}
          {level.kind === "target" && levelEvidence ? <LevelEvidence label="حالة الهدف" recorded={levelEvidence.targets.has(`TP${level.number}_HIT`)}/> : null}
          {level.kind === "stop" && levelEvidence && trade ? <>
            <LevelEvidence label="حالة الوقف" recorded={levelEvidence.stopHit}/>
            <span>الحماية الآلية: <span>{trade.protectionLabel}</span></span>
          </> : null}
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
      <nav aria-label="انتقل داخل تفاصيل التوصية" className="flex flex-wrap gap-1.5 text-xs text-cyan-100">
        <button className="min-h-10 rounded-lg border border-white/15 px-2.5 hover:bg-white/5" type="button" onClick={() => goTo(plotHeading.current)}>انتقل إلى الرسم الكامل</button>
        <button className="min-h-10 rounded-lg border border-white/15 px-2.5 hover:bg-white/5" type="button" onClick={() => goTo(timelineHeading.current)}>انتقل إلى خطّ الزمن</button>
      </nav>
      <dl className="grid gap-2 text-xs" aria-label="الحالة المسجّلة">
        <div className="min-w-0 rounded-lg border border-white/10 px-2.5 py-2"><dt className="text-slate-300">الحالة</dt><dd className="mt-1 font-semibold text-slate-100">{trade.stateLabel}</dd></div>
      <div className="col-span-full rounded-lg border border-white/10 px-2.5 py-2">
        <dt className="text-slate-300">مرحلة المتابعة المسجّلة</dt>
        {latestEvent ? <dd className="mt-1 flex flex-wrap justify-between gap-x-2 font-medium text-slate-100">
          <span>آخر حدث مسجّل: {localizedUserTradeEventLabel(latestEvent.event_type)}</span><span className="text-slate-300"><UtcTime value={latestEvent.event_timestamp}/></span>
        </dd> : <dd className="mt-1 text-slate-300">لا تظهر محطة مسجّلة في هذه القراءة.</dd>}
      </div>
      </dl>
      <div className="grid items-start gap-3 lg:grid-cols-[minmax(0,1.75fr)_minmax(0,1fr)]">{levels}<TradeResultEvidence remainingLabel={trade.remainingLabel} result={trade.recordedResult} levels={plan.levels}/></div>
      <h4 ref={plotHeading} tabIndex={-1} className="scroll-mt-20 pt-1 text-sm font-semibold text-slate-100">الرسم الكامل</h4>
    </> : null}
    <div className="space-y-1 rounded-lg border border-white/10 px-3 py-2 text-xs">
      {quote ? <>
        <p className={current ? "font-medium text-slate-100" : "font-medium text-amber-200"}>
          {current ? "سعر السوق الحالي" : "آخر سعر مُلاحظ؛ غير حديث"}: <Metric value={quote.price}/></p>
        <p className="text-slate-300">المصدر: <bdi>{quote.source.name}</bdi> · وقت المنصة: <UtcTime value={quote.observed_at}/></p>
      </> : <p className="text-amber-200">{waiting ? "جارٍ قراءة سعر السوق …" : "سعر السوق الحالي غير متاح ."}</p>}
    </div>
    {snapshot ? <p className="text-xs leading-relaxed text-slate-300">
      مصدر الشموع: <bdi>{snapshot.candle_source.name}</bdi>  · شمعة ساعة واحدة · آخر {snapshot.window_hours} ساعة مكتملة (UTC).
      {candleWindow ? <> المتاح: {candleWindow.slots.size} من {snapshot.window_hours} شمعة؛ الفراغ يعني غياب بيانات.</> : null}
      {" "}وقت القراءة: <UtcTime value={snapshot.as_of}/>.
    </p> : null}
    {failed ? <p role="status" className="text-xs text-amber-200">تعذّر تحديث بيانات السوق . لا تُستخدم القراءة المحتفظ بها كسعر حالي.</p> : null}
    {candlesStale ? <p role="status" className="text-xs text-amber-200">الشموع المعروضة متأخرة؛ أحدث ساعة مكتملة غير متاحة في هذه القراءة.</p> : null}
    {!present ? <p className="rounded-lg border border-amber-300/25 p-2 text-xs text-amber-100" role="status">
      {waiting ? "جارٍ قراءة الشموع …" : hasLevels || current ? "لا تتوفر شموع ؛ الرسم يوضح مستويات السعر فقط، دون محور زمني." : "لا تتوفر شموع أو مستويات سعر قابلة للرسم في هذه القراءة."}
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
    {trade ? <section aria-label="الخط الزمني لدورة الحياة" className="space-y-2.5 rounded-xl border border-violet-300/20 bg-violet-300/[.035] p-3">
      <header>
        <h4 ref={timelineHeading} tabIndex={-1} className="scroll-mt-20 font-semibold text-violet-100">الخط الزمني لدورة الحياة</h4>
        <p className="mt-1 text-xs text-slate-300"><bdi>{trade.source.label}</bdi>{trade.source.ref ? <> · مرجع المصدر: <bdi className="break-all">{trade.source.ref}</bdi></> : null}</p>
      </header>
      <p className="text-xs leading-relaxed text-slate-300">من الأقدم إلى الأحدث ضمن آخر ثمانية أحداث . الأوقات أوقات تسجيل، وليست إثباتاً لتنفيذ أمر في البورصة.</p>
      {timeline.length ? <ol className="ms-1.5 space-y-2 border-s border-violet-300/30 ps-3">
        {timeline.slice().reverse().map((event, index) => <li key={`${event.event_timestamp}-${event.event_type}-${index}`} className="relative flex min-w-0 flex-wrap justify-between gap-x-2 gap-y-0.5 rounded-lg bg-slate-950/55 px-2.5 py-1.5 before:absolute before:-start-[17px] before:top-3 before:size-2 before:rounded-full before:bg-violet-300">
          <span className="font-medium text-slate-100">{localizedUserTradeEventLabel(event.event_type)}</span>
          <span className="text-xs text-slate-300"><UtcTime value={event.event_timestamp}/></span>
        </li>)}
      </ol> : <p className="text-xs text-slate-300">{trade.timeline === null ? "سجل الأحداث غير متاح في هذه القراءة." : "لا أحداث مسجّلة في هذه القراءة."}</p>}
    </section> : null}
    {!trade ? levels : null}
    {!trade ? <section className="border-t border-white/10 pt-2 text-xs" aria-label="الأحداث المسجلة في الرسم">
      <h4 className="font-semibold text-slate-100">الأحداث المسجّلة</h4>
      {plan.events.length ? <><p className="mt-1 text-slate-300">هذه أوقات التسجيل، وليست أسعاراً مستنتجة أو تنفيذ أوامر في البورصة.</p><ul className="mt-1 space-y-1">
        {plan.events.map((event, index) => <li key={index} className="flex flex-wrap justify-between gap-2 text-slate-200"><span>{localizedUserTradeEventLabel(event.event_type)}</span><UtcTime value={event.event_timestamp}/></li>)}
      </ul></> : <p className="mt-1 text-slate-300">لا أحداث مسجّلة في هذه القراءة. لا تستنتج الشموع تفعيل التوصية أو تحقق أهدافها.</p>}
    </section> : null}
  </section>;
}
