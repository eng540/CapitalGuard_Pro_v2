import type { ReactNode, Ref } from "react";
import { Button } from "@/components/ui/button";
import type { CoreAnalystRecommendationPreview } from "../../../server/core-adapter";
import type { AnalystMarket, AnalystOrderType, AnalystSide } from "@/lib/analyst-trade-flow";

const unavailable = "غير متاح";
export const orderTitle: Record<AnalystOrderType, string> = { MARKET: "MARKET", LIMIT: "LIMIT", STOP_MARKET: "STOP_MARKET" };
export const marketTitle: Record<AnalystMarket, string> = { Spot: "Spot", Futures: "Futures" };
export const sideTitle: Record<AnalystSide, string> = { LONG: "LONG", SHORT: "SHORT" };

function text(value: unknown): value is string {
  return typeof value === "string" && value.trim() !== "";
}

// Checks whether the existing Core fields can be shown, not financial rules or signature validity.
function decimal(value: unknown): value is string {
  return typeof value === "string" && /^\d+(?:\.\d+)?(?:e[+-]?\d+)?$/i.test(value);
}

function timestamp(value: unknown) {
  return typeof value === "string" && Number.isFinite(Date.parse(value));
}

function validShare(value: unknown): value is number {
  // Stored share precision is 0.01%: a finer share is never promised open.
  return typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= 100
    && Math.abs(value * 100 - Math.round(value * 100)) <= 1e-9;
}

export function reviewDisplayIssues(preview: CoreAnalystRecommendationPreview, selectedIds: number[], submittedNotes: string, submittedValidUntil: string | null = null) {
  const marketKnown = preview.market === "Spot" || preview.market === "Futures";
  const orderKnown = preview.order_type === "MARKET" || preview.order_type === "LIMIT" || preview.order_type === "STOP_MARKET";
  const channels = preview.publication?.channels;
  const issues: string[] = [];
  if (!text(preview.asset)) issues.push("الرمز");
  if (!marketKnown) issues.push("السوق");
  if (preview.side !== "LONG" && preview.side !== "SHORT") issues.push("الاتجاه");
  if (!orderKnown || !decimal(preview.entry)) issues.push("نوع الدخول أو سعره");
  const planLegs = preview.entry_plan_terms?.legs;
  if (preview.entry_plan_terms != null) {
    if (!Array.isArray(planLegs) || !planLegs.length || planLegs.length > 12
        || planLegs.some(leg => !decimal(leg?.price)
          || (leg.price_to != null && !decimal(leg.price_to))
          || (leg.weight != null && !decimal(leg.weight)))
        || (planLegs.length === 1 && planLegs[0].price_to == null)
        || (planLegs.length > 1 && planLegs.some(leg => leg.price_to != null || leg.weight == null)))
      issues.push("شروط منطقة/مستويات الدخول الموقّعة");
  }
  if (!decimal(preview.stop_loss)) issues.push("وقف الخسارة");
  if (!Array.isArray(preview.targets) || !preview.targets.length) issues.push("الأهداف");
  else preview.targets.forEach((row, i) => {
    if (!decimal(row?.price) || !validShare(row?.close_percent)) issues.push(`سعر الهدف ${i + 1} أو حصته`);
  });
  if (!Array.isArray(channels) || preview.publication?.eligible_channel_count !== channels.length || channels.length !== selectedIds.length ||
      new Set(channels.map(row => row?.id)).size !== channels.length ||
      channels.some(row => !row || !selectedIds.includes(row.id) || !text(row.title))) issues.push("القنوات المختارة");
  if (typeof preview.notes !== "string" || preview.notes !== submittedNotes) issues.push("الملاحظات");
  const previewValidUntil = preview.valid_until ? Date.parse(preview.valid_until) : null;
  const submittedValidUntilMs = submittedValidUntil ? Date.parse(submittedValidUntil) : null;
  if (previewValidUntil !== submittedValidUntilMs || (previewValidUntil !== null && !Number.isFinite(previewValidUntil))) issues.push("صلاحية المعلقة");
  if (preview.order_type === "MARKET" && (!decimal(preview.market_entry_band?.min) || !decimal(preview.market_entry_band?.max) || !decimal(preview.market_slippage_pct))) issues.push("نطاق القبول أو نسبة الانزلاق");
  if (preview.order_type === "MARKET" && !timestamp(preview.market_review_observed_at)) issues.push("وقت لقطة السوق");
  if (!timestamp(preview.order_type === "MARKET" ? preview.market_review_expires_at : preview.preview_expires_at)) issues.push("وقت انتهاء المعاينة");
  return issues;
}

function Value({ value }: { value: unknown }) {
  return <bdi>{text(value) ? value : unavailable}</bdi>;
}

function Utc({ value }: { value: string | undefined }) {
  if (!timestamp(value)) return <span>{unavailable}</span>;
  const iso = new Date(value!).toISOString();
  return <time dir="ltr" className="inline-block max-w-full break-all tabular-nums" dateTime={iso}>{iso}</time>;
}

function ReviewFact({ label, children, className = "" }: { label: string; children: ReactNode; className?: string }) {
  return <div className={`min-w-0 rounded-xl bg-background/55 px-3 py-2 [overflow-wrap:anywhere] ${className}`}><dt className="text-xs text-muted-foreground">{label}</dt><dd className="mt-0.5 font-medium tabular-nums">{children}</dd></div>;
}

export function AnalystCreationReview({ preview, headingRef, liveExact, delta, enteredStopPercent, enteredTargets, onEditTerms, onEditChannels }: {
  preview: CoreAnalystRecommendationPreview; headingRef: Ref<HTMLHeadingElement>;
  liveExact: string | null; delta: string | null;
  enteredStopPercent?: string | null;
  enteredTargets?: Array<{ kind: "percent" | "risk"; raw: string } | undefined>;
  onEditTerms: () => void; onEditChannels: () => void;
}) {
  const marketOrder = preview.order_type === "MARKET";
  const marketLabel = preview.market === "Spot" || preview.market === "Futures" ? marketTitle[preview.market] : unavailable;
  const sideLabel = preview.side === "LONG" || preview.side === "SHORT" ? sideTitle[preview.side] : unavailable;
  const orderLabel = preview.order_type === "MARKET" || preview.order_type === "LIMIT" || preview.order_type === "STOP_MARKET" ? orderTitle[preview.order_type] : unavailable;
  const targets = Array.isArray(preview.targets) ? preview.targets : [];
  const channels = Array.isArray(preview.publication?.channels) ? preview.publication.channels : [];
  const ratio = decimal(preview.worst_case_reward_risk_ratio) ? preview.worst_case_reward_risk_ratio : null;
  return <>
    <header className="flex flex-wrap items-start justify-between gap-2">
      <div className="min-w-0">
        <p className="text-xs font-semibold text-cyan-300">المعاينة الموقّعة</p>
        <h2 ref={headingRef} tabIndex={-1} className="mt-1 scroll-mt-6 text-xl font-semibold text-cyan-100">مراجعة التوصية قبل النشر</h2>
        <p className="mt-0.5 text-xs text-muted-foreground">المعاينة لا تحفظ توصية</p>
      </div>
      <Button size="sm" variant="outline" onClick={onEditTerms}>تعديل الشروط</Button>
    </header>
    <dl className="grid grid-cols-2 gap-2 sm:grid-cols-4">
      <ReviewFact label="الرمز"><Value value={preview.asset}/></ReviewFact>
      <ReviewFact label="السوق">{marketLabel}</ReviewFact>
      <ReviewFact label="الاتجاه">{sideLabel}</ReviewFact>
      <ReviewFact label="نوع الدخول">{orderLabel}</ReviewFact>
      <ReviewFact label={marketOrder ? "سعر المعاينة الموقّع" : preview.order_type === "STOP_MARKET" ? "سعر التفعيل" : "سعر الدخول"}><Value value={decimal(preview.entry) ? preview.entry : null}/></ReviewFact>
      <ReviewFact label="وقف الخسارة"><Value value={decimal(preview.stop_loss) ? preview.stop_loss : null}/>{enteredStopPercent ? <> · نسبة الإدخال: <bdi>{enteredStopPercent}%</bdi></> : null}</ReviewFact>
      {preview.market === "Futures" ? <ReviewFact label="الرافعة">{typeof preview.leverage_x === "number" && Number.isFinite(preview.leverage_x) ? <bdi>{preview.leverage_x}×</bdi> : preview.leverage_x === null ? "غير محددة" : unavailable}</ReviewFact> : null}
      {!marketOrder ? <ReviewFact label="صلاحية المعلقة (UTC)">{preview.valid_until ? <Utc value={preview.valid_until}/> : "صالحة حتى يلغيها المحلل"}</ReviewFact> : null}
      {marketOrder ? <ReviewFact className="col-span-2" label="نطاق القبول (الطرفان مشمولان) · سعر السوق">{decimal(preview.market_entry_band?.min) && decimal(preview.market_entry_band?.max) ? <><bdi>{preview.market_entry_band.min}</bdi> إلى <bdi>{preview.market_entry_band.max}</bdi></> : unavailable}</ReviewFact> : null}
      {marketOrder ? <ReviewFact label="الانزلاق المسموح">{decimal(preview.market_slippage_pct) ? <bdi>{preview.market_slippage_pct}%</bdi> : unavailable}</ReviewFact> : null}
    </dl>
    {preview.order_type === "STOP_MARKET" ? <p className="rounded-lg bg-background/55 px-3 py-2 text-xs text-muted-foreground">سعر التفعيل شرط لبدء أمر الوقف، وليس سعر التنفيذ الفعلي. قد يختلف السعر الفعلي عنه بعد التفعيل؛ لا تنفّذ المعاينة تداولاً.</p> : null}
    {Array.isArray(preview.entry_plan_terms?.legs) && preview.entry_plan_terms.legs.length ? (() => {
      const legs = preview.entry_plan_terms.legs;
      const zone = legs.length === 1 && legs[0].price_to != null;
      const total = legs.reduce((sum, leg) => sum + (decimal(leg.weight) ? Number(leg.weight) : 0), 0);
      const remainder = Number((100 - total).toFixed(6));
      return <div className="min-w-0 space-y-2">
        <h3 className="font-semibold">{zone ? "منطقة الدخول الموقّعة" : "مستويات الدخول الموزونة الموقّعة"}</h3>
        <ol className="space-y-1.5" aria-label="شروط الدخول الموقّعة">{legs.map((leg, index) => <li key={index} className="grid grid-cols-[auto_minmax(0,1fr)_auto] gap-2 rounded-lg bg-background/55 px-3 py-1.5 tabular-nums [overflow-wrap:anywhere]">
          <span className="text-muted-foreground">{zone ? "منطقة" : `مستوى ${index + 1}`}</span>
          <span>السعر: <Value value={decimal(leg.price) ? leg.price : null}/>{leg.price_to != null ? <> إلى <Value value={decimal(leg.price_to) ? leg.price_to : null}/></> : null}</span>
          <span>الحصة: {decimal(leg.weight) ? <bdi>{leg.weight}%</bdi> : "غير مذكورة"}</span>
        </li>)}</ol>
        <p className="rounded-lg bg-background/55 px-3 py-2 text-xs text-muted-foreground">
          {zone ? "المنطقة أمر واحد 100% عند أول حافة ملموسة، بلا تقسيم ولا متوسط."
            : <>مجموع حصص الدخول: <bdi>{total}%</bdi>{remainder > 0 ? <> · الباقي غير الممول المعلن: <bdi>{remainder}%</bdi> من رأس المال المخطط، بلا تطبيع.</> : " · الحصص كاملة."} النتيجة على رأس المال المخطط.</>}
        </p>
      </div>;
    })() : null}
    <div className="grid gap-3 sm:grid-cols-2">
      <div className="min-w-0 space-y-2">
        <h3 className="font-semibold">الأهداف وحصصها</h3>
        {targets.length ? <ol className="space-y-1.5" aria-label="الأهداف بترتيب المعاينة">{targets.map((row, index) => <li key={index} className="grid grid-cols-[auto_minmax(0,1fr)_auto] gap-2 rounded-lg bg-background/55 px-3 py-1.5 tabular-nums [overflow-wrap:anywhere]">
          <span className="text-muted-foreground">هدف {index + 1}</span><span>السعر: <Value value={decimal(row?.price) ? row.price : null}/>{enteredTargets?.[index] ? <> · {enteredTargets[index]!.kind === "percent" ? "نسبة الإدخال" : "مضاعف الإدخال"}: <bdi>{enteredTargets[index]!.raw}{enteredTargets[index]!.kind === "percent" ? "%" : "R"}</bdi></> : null}</span><span>الحصة: {validShare(row?.close_percent) ? <bdi>{row.close_percent}%</bdi> : unavailable}</span>
        </li>)}</ol> : <p>{unavailable}</p>}
        {targets.length && targets.every(row => validShare(row?.close_percent)) ? (() => {
          const total = targets.reduce((sum, row) => sum + row.close_percent, 0);
          // Every positive remainder as written (99.95% leaves 0.05%):
          // never rounded away to a complete split.
          const remainder = Number((100 - total).toFixed(6));
          return <p className="rounded-lg bg-background/55 px-3 py-2 text-xs text-muted-foreground">
            مجموع حصص الأهداف: <bdi>{total}%</bdi>
            {remainder > 0
              ? <> · الباقي المعلن: <bdi>{remainder}%</bdi> يبقى مفتوحاً بعد الأهداف، ولا يُغلق تلقائياً عند بلوغ الهدف الأخير.</>
              : <> · الحصص كاملة؛ عند بلوغ الهدف الأخير لا يبقى مركز مفتوح.</>}
          </p>;
        })() : null}
      </div>
      <div className="min-w-0 space-y-2">
        <h3 className="font-semibold">المخاطرة والعائد</h3>
        <p className="text-muted-foreground">{ratio ? <>العائد إلى المخاطرة عند أسوأ دخول مقبول (أقرب هدف): <bdi className="font-semibold text-foreground">{ratio}</bdi>.</> : <>النسبة: <span className={marketOrder ? "font-medium text-amber-200" : "font-medium text-foreground"}>غير متاح</span> في المعاينة.</>} لا قيم منفصلة للمخاطرة والعائد في العقد.</p>
        {marketOrder ? <p className="text-muted-foreground">سعر السوق الحي: <Value value={liveExact}/> · الفرق عن المعاينة: <Value value={delta}/></p> : null}
      </div>
    </div>
    <div className="grid gap-3 border-t border-cyan-300/15 pt-3 sm:grid-cols-2">
      <div className="min-w-0 space-y-1.5">
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1"><h3 className="font-semibold">القنوات المختارة</h3><button type="button" className="text-cyan-200 underline" onClick={onEditChannels}>تغيير القنوات</button></div>
        {channels.length ? <ul className="list-inside list-disc [overflow-wrap:anywhere]">{channels.map((channel, index) => <li key={index}><Value value={channel?.title}/></li>)}</ul> : <p>{preview.publication?.eligible_channel_count === 0 ? "لا توجد قنوات مختارة" : unavailable}</p>}
      </div>
      <div className="min-w-0 space-y-1.5">
        <h3 className="font-semibold">الملاحظات</h3>
        <p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{typeof preview.notes !== "string" ? unavailable : text(preview.notes) ? preview.notes : "لا توجد ملاحظات"}</p>
      </div>
    </div>
    <div className="space-y-1 text-xs text-muted-foreground">
      {marketOrder ? <p>وقت لقطة السوق (UTC): <Utc value={preview.market_review_observed_at}/></p> : null}
      <p>انتهاء المعاينة (UTC): <Utc value={marketOrder ? preview.market_review_expires_at : preview.preview_expires_at}/></p>
      <p>{marketOrder && preview.initial_lifecycle_status === "ACTIVE" ? "الحالة المتوقعة: مفعّلة فوراً بسعر السوق الموثّق وقت التأكيد، بدون تنفيذ تداول." : preview.initial_lifecycle_status === "PENDING" ? "حالة البدء المتوقعة بعد التأكيد: معلّقة" : "حالة البدء المتوقعة بعد التأكيد غير متاحة."}</p>
    </div>
  </>;
}
