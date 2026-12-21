import React, { useEffect, useRef, type ReactNode, type Ref } from "react";
import { recordedPrice, recordedShare } from "@/lib/recommendation-chart-values";
import type { TradeCommandAction } from "@shared/trade-command-outcome";
import type { CoreTraderRecommendation } from "../../../server/core-adapter";

export type TradeAction = TradeCommandAction;
// Management acts only on a qualified stored reference (detail matched by that ref).
export type ManagementRecord = Omit<Pick<CoreTraderRecommendation, "public_ref" | "status" | "open_size_percent" | "entry" | "stop_loss">, "public_ref"> & { public_ref: string };
export type ManagementReview = {
  action: TradeAction; record: ManagementRecord; readTime: string; key: string; value: number | null;
};
export type ManagementNotice = {
  ref: string; kind: "receipt" | "refused" | "uncertain" | "input"; message: string;
  terminalStatus?: "CLOSED" | "CANCELLED";
};

const actions = {
  partial: { title: "إغلاق جزئي", request: "طلب إغلاق جزئي", confirm: "تأكيد الإغلاق الجزئي", irreversible: "الجزء المغلق لا يُعاد فتحه من هذا السجل." },
  breakeven: { title: "نقل الوقف إلى التعادل", request: "طلب تحريك الوقف إلى التعادل", confirm: "تأكيد التحريك إلى التعادل", irreversible: "لا يوجد زر تراجع يعيد الوقف السابق. Core يرفض إضعاف وقف محمي." },
  close: { title: "إغلاق يدوي كامل", request: "طلب إغلاق يدوي كامل", confirm: "تأكيد الإغلاق الكامل", irreversible: "الإغلاق نهائي لهذا السجل؛ لا يمكن إعادة فتحه من هنا." },
  entry: { title: "تعديل دخول معلّق", request: "طلب تعديل الدخول", confirm: "تأكيد تعديل الدخول", irreversible: "يستبدل سعر الدخول المحفوظ ولا يوجد تراجع بضغطة. يمكن طلب تعديل آخر فقط ما دام السجل غير مفعّل." },
  cancel: { title: "إلغاء التتبع المعلق", request: "طلب إلغاء التتبع", confirm: "تأكيد الإلغاء", irreversible: "يتوقف التتبع نهائياً لهذا السجل؛ لا يوجد استئناف من هنا." },
} as const;
export function tradeActionLabel(action: TradeAction) { return actions[action].title; }

const activeActions: TradeAction[] = ["partial", "breakeven", "close"];
const pendingActions: TradeAction[] = ["entry", "cancel"];
const pendingStatus = (status: string) => status === "WATCHLIST" || status === "PENDING_ACTIVATION";
export function allowedTradeActions(status: string): TradeAction[] {
  return status === "ACTIVATED" ? activeActions : pendingStatus(status) ? pendingActions : [];
}

export function reviewMatches(item: ManagementRecord, { action, record }: ManagementReview) {
  return item.public_ref === record.public_ref && item.status === record.status &&
    (item.status !== "ACTIVATED" || Object.is(item.open_size_percent, record.open_size_percent)) &&
    (!(action === "entry" || action === "breakeven") || Object.is(item.entry, record.entry)) &&
    (action !== "breakeven" || Object.is(item.stop_loss, record.stop_loss));
}

function itemPrice(value: unknown) { return recordedPrice(value) ?? "غير متاح"; }
function itemSize(item: ManagementRecord) {
  if (pendingStatus(item.status) || item.status === "CANCELLED") return "لا مركز مفتوح";
  const share = recordedShare(item.open_size_percent);
  return share === null ? "غير متاح" : `${share}%`;
}

function reviewDescription(review: ManagementReview) {
  const item = review.record;
  switch (review.action) {
    case "partial": return <>سيغلق Core <bdi>{review.value}%</bdi> من الحجم الأصلي، لا من المتبقي. يختار Core سعر الإغلاق عند التنفيذ؛ لا سعر أو حجم جديد محسوب هنا.</>;
    case "breakeven": return <>سيطلب نقل الوقف من <bdi>{itemPrice(item.stop_loss)}</bdi> إلى سعر الدخول المحفوظ <bdi>{itemPrice(item.entry)}</bdi> بعد تحقق Core. لا يغلق الطلب أي جزء من الحجم.</>;
    case "close": return <>سيغلق Core كامل الحجم المتبقي لهذه الصفقة فقط، مرة واحدة، بسعر موثوق يتحقق منه عند التنفيذ.</>;
    case "entry": return <>سيُستبدل الدخول المحفوظ <bdi>{itemPrice(item.entry)}</bdi> بسعر <bdi>{review.value}</bdi> بعد تحقق Core من الوقف والأهداف. لا ينفّذ الطلب دخولاً في السوق.</>;
    case "cancel": return <>سيُلغي Core التتبع المعلق فقط. لا مركز مفتوح ليُغلق ولا سعر خروج أو ربح/خسارة يُسجّل.</>;
  }
}

function Fact({ label, value }: { label: string; value: string }) {
  return <div className="min-w-0 rounded-lg bg-slate-950/60 px-2.5 py-2"><dt className="text-[11px] text-slate-300">{label}</dt><dd className="mt-0.5 break-words font-semibold tabular-nums"><bdi>{value}</bdi></dd></div>;
}

const actionButton = "min-h-10 rounded-lg border border-cyan-300/30 px-2.5 text-xs font-medium text-cyan-100 hover:bg-cyan-300/10";

export function TradeManagementFeedback({ notice }: {notice: ManagementNotice}) {
  const feedback = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (notice.kind === "input") return;
    feedback.current?.focus({preventScroll: true});
    feedback.current?.scrollIntoView?.({block:"center"});
  }, [notice.kind, notice.ref, notice.message]);
  return <div ref={feedback} tabIndex={-1} role={notice.kind === "receipt" ? "status" : "alert"} className={`scroll-mt-20 rounded-lg border p-2.5 text-xs leading-relaxed [overflow-wrap:anywhere] ${notice.kind === "receipt" ? "border-emerald-300/30 bg-emerald-300/10 text-emerald-100" : "border-amber-300/30 bg-amber-300/10 text-amber-100"}`}>
    <p className="font-semibold">{notice.kind === "receipt" ? "إيصال Core" : notice.kind === "refused" ? "رفض الطلب" : notice.kind === "uncertain" ? "النتيجة غير مؤكدة" : "راجع المدخلات"}</p>
    <p className="mt-0.5">{notice.message}</p>
    {notice.kind === "uncertain" ? <p>حدّث السجل وراجعه قبل اتخاذ أي إجراء؛ لا يمكنك إعادة المحاولة من هذه الحالة.</p> : null}
  </div>;
}

export function TradeManagement({ item, stateLabel, readTime, pending, refreshing, review, reviewStateLabel, notice, receipt, held, headingRef,
  changed, partialPercent, entry, setPartialPercent, setEntry, onRequest, onConfirm, onBack }: {
  item: ManagementRecord; stateLabel: string; readTime: string; pending: boolean; refreshing: boolean;
  review: ManagementReview | null; reviewStateLabel: string; notice: ManagementNotice | null; receipt: ReactNode; held: boolean;
  headingRef: Ref<HTMLHeadingElement>; changed: boolean; partialPercent: string; entry: string;
  setPartialPercent: (value: string) => void; setEntry: (value: string) => void;
  onRequest: (action: TradeAction) => void; onConfirm: () => void; onBack: () => void;
}) {
  const allowed = allowedTradeActions(item.status);
  const reviewHeading = useRef<HTMLHeadingElement>(null);
  const reviewKey = review?.key;
  useEffect(() => {
    if (!reviewKey) return;
    reviewHeading.current?.focus({ preventScroll: true });
    reviewHeading.current?.scrollIntoView?.({ block: "nearest" });
  }, [reviewKey]);
  const sizeKnown = itemSize(item) !== "غير متاح";
  const visibleReceipt = notice?.kind !== "receipt" || !notice.terminalStatus || notice.terminalStatus === item.status || allowed.length > 0;
  const inputClass = "min-h-10 min-w-0 w-full rounded-lg border border-white/15 bg-slate-950 px-2.5 text-sm outline-none focus:ring-2 focus:ring-cyan-300/50";
  return <section className="mt-4 space-y-3 rounded-2xl border border-cyan-300/25 bg-slate-900/80 p-3 text-sm sm:p-4" aria-labelledby="trade-management-title">
    <header><h3 id="trade-management-title" ref={headingRef} tabIndex={-1} className="scroll-mt-20 font-semibold text-cyan-100">إدارة التوصية</h3><p className="mt-1 text-xs text-slate-300">هذه الإجراءات تغيّر سجل التتبع في Core فقط. لا تُرسل أوامر تداول إلى المنصة.</p></header>
    <dl className="grid grid-cols-2 gap-2 text-xs" aria-label="آخر حالة وحجم من Core">
      <Fact label="الحالة من Core" value={stateLabel}/><Fact label="المتبقي من الحجم الأصلي" value={itemSize(item)}/>
    </dl>
    {refreshing ? <p role="status" className="text-xs text-amber-200">جارٍ تحديث الحالة والحجم. انتظر القراءة قبل تأكيد طلب جديد.</p> : <p className="text-xs text-slate-300">وقت قراءة الحالة والحجم: <bdi dir="ltr" className="inline-block whitespace-nowrap">{readTime}</bdi></p>}
    {pending ? <p role="status" className="text-xs text-cyan-200">{notice?.kind === "receipt" ? "وصل إيصال Core. جارٍ تحديث القراءة؛ الإجراءات الأخرى موقوفة." : "أُرسل الطلب إلى Core. جارٍ انتظار الرد وتحديث القراءة؛ لا ترسل طلباً آخر."}</p> : null}
    {notice && visibleReceipt ? <TradeManagementFeedback notice={notice}/> : null}
    {receipt}
    {allowed.length ? <fieldset aria-label="إدارة السجل" disabled={pending || refreshing} className="grid min-w-0 items-start gap-3 border-0 p-0 [&_button:disabled]:opacity-50 [&_input:disabled]:opacity-50 lg:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
      <div className="space-y-2">
        {allowed.map(action => <div key={action} className="space-y-1.5 rounded-lg border border-white/10 bg-slate-950/45 p-2.5">
          <p className="text-xs font-semibold text-slate-100">{actions[action].title}</p>
          {action === "partial" ? <>
            <label htmlFor="partial-close-percent" className="block text-xs text-slate-300">نسبة الإغلاق الجزئي</label>
            <div className="flex flex-wrap gap-2"><input id="partial-close-percent" inputMode="decimal" type="number" className={`${inputClass} flex-1 basis-24`} value={partialPercent} onChange={e => setPartialPercent(e.target.value)} disabled={held || !sizeKnown} min="0.01" step="0.01" placeholder="مثال: 25"/>
              <button type="button" className={actionButton} disabled={held || !sizeKnown} onClick={() => onRequest(action)}>{actions[action].request}</button></div>
            <p className="text-xs text-slate-300">من الحجم الأصلي، ويجب أن تكون أقل من المتبقي.</p>
          </> : action === "entry" ? <>
            <label htmlFor="pending-entry-price" className="block text-xs text-slate-300">سعر الدخول الجديد</label>
            <div className="flex flex-wrap gap-2"><input id="pending-entry-price" inputMode="decimal" type="number" className={`${inputClass} flex-1 basis-24`} value={entry} onChange={e => setEntry(e.target.value)} disabled={held} min="0.00000001" step="0.00000001" placeholder={`الحالي: ${itemPrice(item.entry)}`}/>
              <button type="button" className={actionButton} disabled={held} onClick={() => onRequest(action)}>{actions[action].request}</button></div>
          </> : <button type="button" className={actionButton} disabled={held || !sizeKnown} onClick={() => onRequest(action)}>{actions[action].request}</button>}
        </div>)}
        {!sizeKnown ? <p role="status" className="text-xs text-amber-200">الحجم المتبقي من Core غير متاح؛ حدّث السجل قبل طلب إجراء جديد.</p> : null}
      </div>
      {review ? <section className="space-y-2 rounded-xl border border-amber-300/30 bg-amber-300/[.06] p-3 text-xs leading-relaxed" aria-label="مراجعة إجراء الإدارة">
        <h4 ref={reviewHeading} tabIndex={-1} className="font-semibold text-amber-100">مراجعة الإجراء: {actions[review.action].title}</h4>
        <dl className="grid grid-cols-2 gap-1.5">
          <Fact label="الحالة عند المراجعة" value={reviewStateLabel}/><Fact label="المتبقي عند المراجعة" value={itemSize(review.record)}/>
        </dl>
        <p className="text-slate-300">السجل: <bdi>{review.record.public_ref}</bdi> · قراءة Core: <bdi dir="ltr" className="inline-block whitespace-nowrap">{review.readTime}</bdi></p>
        {changed ? <p role="alert" className="text-amber-100">{review.action === "entry" ? "تغيّر سعر الدخول المسجّل أو حالة السجل. راجع القراءة واطلب مراجعة جديدة." : review.action === "partial" ? "تغيّر الحجم المتبقي. راجع النسبة واطلب تأكيداً جديداً." : "تغيّرت شروط السجل المعروضة. راجع القراءة واطلب تأكيداً جديداً."}</p> : <p>{reviewDescription(review)}</p>}
        <p className="text-amber-100">{actions[review.action].irreversible}</p>
        <div className="flex flex-wrap gap-2">
          <button type="button" className="min-h-11 rounded-lg bg-amber-200 px-3 font-semibold text-slate-950" disabled={changed || !allowed.includes(review.action) || held} onClick={onConfirm}>{actions[review.action].confirm}</button>
          {!held ? <button type="button" className="min-h-11 rounded-lg border border-white/15 px-3 text-slate-200" onClick={onBack}>رجوع دون تأكيد</button> : null}
        </div>
      </section> : <p className="rounded-lg border border-dashed border-white/15 p-3 text-xs text-slate-300">اختر إجراءً لمراجعة أثره والحجم والحالة قبل التأكيد. الاختيار وحده لا يرسل طلباً.</p>}
    </fieldset> : <p className="text-xs text-slate-300">{item.status === "CLOSED" || item.status === "CANCELLED" ? "هذا السجل طرفي بالفعل؛ لا يظهر أمر إغلاق أو إلغاء مكرر." : "لا يمكن إدارة سجل حالته غير متاحة."}</p>}
  </section>;
}
