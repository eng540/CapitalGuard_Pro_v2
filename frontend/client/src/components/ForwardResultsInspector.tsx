import type { HistoricalCorrectionEntry } from "@shared/web-intake";
import React from "react";
import { useEffect, useRef, useState } from "react";
import { SectionTitle, StatusPill } from "@/components/finance-ui";
import { Button } from "@/components/ui/button";
import { ReplayCoverageNotice, ReplayCoverageReading } from "./ReplayCoverageNotice";
import { ReplayEventTimeline, replayEventLabel, replayEventProofLabel, type TimelinePoint } from "./ReplayEventTimeline";
import { RefreshCw, ExternalLink, Pencil, Save, X } from "lucide-react";
import { trpc } from "@/lib/trpc";
import { historicalSessionPath } from "@/lib/historical-session";
import { toast } from "sonner";
const toastSuccess = (message: string) => toast.success(message);
const toastError = (message: string) => toast.error(message);

type ExtractedItem = {
  id: number;
  order: number | null;
  item_key: string | null;
  status: string;
  semantic_status: string;
  parse_status: string | null;
  source_verification: string;
  source_timestamp: string | null;
  raw_text: string | null;
  missing_fields: string[];
  conflicting_fields: string[];
  canonical: Record<string, unknown>;
  correction_history?: HistoricalCorrectionEntry[];
  correction_history_partial?: boolean;
  rejection_reason: string | null;
  metadata?: { input_mode?: string | null; source_uri?: string | null; media?: Record<string, unknown> | null; related_item_key?: string | null };
};

type IntakeReport = {
  counts: Record<string, number | string>;
  readiness: Record<string, boolean>;
  next_action: string;
  signals?: Array<Record<string, unknown>>;
};

type IntakeBatch = { id: number; ref: string; status: string; source_kind: string; total_records: number; accepted_records: number; rejected_records: number; processed_count: number; changed_count: number; result_status: string; created_at: string | null; items: ExtractedItem[] };

function recordedCount(value: unknown): number | null {
  const parsed = typeof value === "string" && /^\d+$/.test(value) ? Number(value) : value;
  return typeof parsed === "number" && Number.isSafeInteger(parsed) && parsed >= 0 ? parsed : null;
}

function displayCount(value: unknown) {
  return recordedCount(value) ?? "غير متاح";
}

export function IntakeBatchView({ batch, report, onRefresh }: { batch: IntakeBatch; report?: IntakeReport; onRefresh: () => void }) {
  const resultSection = useRef<HTMLElement>(null);
  const retryReplay = trpc.capitalguard.retryHistoricalReplay.useMutation({ onSuccess: () => { toastSuccess("تمت إعادة المحاكاة؛ يتم تحديث النتيجة الآن."); onRefresh(); }, onError: () => toastError("تعذرت إعادة المحاكاة من Core؛ لم تتغير النتيجة السابقة.") });
  const total = recordedCount(batch.total_records);
  const single = total === 1 || (total === null && batch.items.length === 1);
  const processed = displayCount(batch.processed_count);
  const changed = displayCount(batch.changed_count);
  const needsReview = batch.items.length || total === 0
    ? batch.items.filter(item => item.semantic_status === "INCOMPLETE" || item.semantic_status === "CONFLICT").length
    : "غير متاح";
  return <div className="mt-5 rounded-2xl border border-white/10 bg-slate-950/40 p-2 sm:p-4">
    <div className="flex flex-wrap items-center justify-between gap-3"><div><p className="font-mono text-xs text-cyan-200">{batch.ref}</p><p className="mt-1 text-sm text-muted-foreground">{single ? "رسالة واحدة" : total === null ? "عدد رسائل الدفعة غير متاح" : `دفعة من ${total} رسائل`} · عولج {processed} · تغيّر {changed} · يحتاج إكمال {needsReview}</p></div><div className="flex max-w-full flex-wrap items-center gap-2"><StatusPill value={humanStatus(batch.status)}/><StatusPill value={humanResult(batch.result_status)}/><Button type="button" variant="outline" size="sm" onClick={onRefresh}><RefreshCw className="ml-2 h-3.5 w-3.5"/>تحديث النتائج</Button><a href={historicalSessionPath(batch.id)} className="inline-flex items-center rounded-md border border-white/10 px-2.5 py-1.5 text-xs text-cyan-100 transition hover:border-cyan-300/40 hover:bg-cyan-300/10"><ExternalLink className="ml-1.5 h-3.5 w-3.5"/>فتح الجلسة</a></div></div>
    {report ? <Button type="button" size="sm" variant="outline" className="mt-3 border-violet-400/25 text-violet-100" onClick={() => {
      resultSection.current?.focus({ preventScroll: true });
      resultSection.current?.scrollIntoView?.({ block: "start" });
    }}>اذهب إلى نتيجة التدقيق</Button> : null}
    <div className="mt-4 rounded-xl border border-cyan-400/15 bg-cyan-400/[.035] p-4"><p className="text-sm font-medium text-cyan-100">ماذا عمل النظام؟</p><p className="mt-2 text-xs leading-6 text-cyan-50/80">استلم النظام {single ? "الرسالة" : "الرسائل"}، حفظ زمن المصدر والهوية، استخرج القيم، ثم أوضح ما اكتمل وما يحتاج استكمالًا بسيطًا. لا يتم إنشاء توصية أو صفقة حية من هذه الشاشة.</p><div className="mt-3 grid gap-2 text-xs text-muted-foreground sm:grid-cols-5"><span>المستلم: {displayCount(batch.total_records)}</span><span>عولج: {processed}</span><span>تغيّر: {changed}</span><span>يحتاج إكمال: {needsReview}</span><span>مكرر/مرفوض: {displayCount(batch.rejected_records)}</span></div></div>
    <div className="mt-4 space-y-3">{batch.items.map(item => <ExtractedItemCard key={item.id} batchId={batch.id} item={item} correctionsOpen={["DRY_RUN", "REVIEW_REQUIRED"].includes(batch.status)} onSaved={onRefresh}/>)}</div>
    {report ? <section ref={resultSection} tabIndex={-1} className="mt-4 scroll-mt-40 rounded-xl border border-violet-400/15 bg-violet-400/[.035] p-2 sm:p-4" aria-label="نتيجة التدقيق التاريخي">
      <div className="flex flex-wrap items-center justify-between gap-2"><h3 className="text-sm font-medium text-violet-100">نتيجة التدقيق التاريخي</h3><span className="rounded-lg bg-violet-400/10 px-2 py-1 text-[11px] text-violet-100">{humanNextAction(report.next_action)}</span></div>
      <div className="mt-3 grid gap-2 text-xs text-muted-foreground sm:grid-cols-4"><span>سجلات الأدلة: {displayCount(report.counts?.evidence_records)}</span><span>إشارات مستخرجة: {displayCount(report.counts?.historical_signals)}</span><span>أحداث المحاكاة: {displayCount(report.counts?.replay_events)}</span><span>أحداث موثقة: {displayCount(report.counts?.verified_replay_events)}</span></div>
      {report.signals?.length ? <div className="mt-4 space-y-2">{report.signals.map(signal => {
        const view = normalizeSignal(signal);
        const canRetry = view.replay_status === "REPLAY_PARTIAL" && Number.isSafeInteger(view.receipt_id) && view.receipt_id != null && view.receipt_id > 0;
        return <ReplayResult key={view.public_ref} view={view} singleSignal={report.signals?.length === 1} retryPending={retryReplay.isPending}
          retry={canRetry ? () => retryReplay.mutate({ receiptId: view.receipt_id! }) : undefined} />;
      })}</div> : null}
    </section> : null}
  </div>;
}

function ReplayResult({ view, singleSignal, retryPending, retry }: {
  view: ReturnType<typeof normalizeSignal>;
  singleSignal: boolean;
  retryPending: boolean;
  retry?: () => void;
}) {
  const nonFinalCoverage = view.replay_status === "REPLAY_PARTIAL" || ["PARTIAL_WINDOW", "GAPPED", "UNAVAILABLE"].includes(view.coverage_status ?? "");
  const ambiguous = view.replay_status === "COMPLETED_UNVERIFIABLE" || view.lifecycle_status === "AMBIGUOUS" || view.timeline.some(point => point?.replay_status === "AMBIGUOUS");
  const completedWithFullCoverage = view.replay_status === "COMPLETED" && view.coverage_status === "FULL";
  const replayLabel = ambiguous ? "تعذر حسم نتيجة المحاكاة" : completedWithFullCoverage ? "اكتملت جولة المحاكاة" : view.replay_status === "RUNNING" ? "المحاكاة قيد المعالجة" : view.replay_status === "FAILED" ? "تعذرت المحاكاة" : "نتيجة المحاكاة غير متاحة بعد";
  const coverageRatio = view.replay_status === "FAILED" || view.replay_status === "RUNNING" || !["FULL", "PARTIAL_WINDOW", "GAPPED"].includes(view.coverage_status ?? "")
    ? null : view.coverage_ratio;
  const latest = view.timeline.length ? view.timeline[view.timeline.length - 1] : null;
  return <article className="rounded-lg border border-white/10 bg-white/[.025] p-2 text-xs sm:p-3" aria-label={`محاكاة ${view.asset ?? "التوصية"}`}>
    <div className="flex flex-wrap items-center justify-between gap-2"><h4 className="text-sm font-semibold"><bdi>{view.asset ?? "أصل غير محدد"}</bdi>{view.side === "LONG" ? " · شراء" : view.side === "SHORT" ? " · بيع" : ""}</h4><bdi className="font-mono text-violet-200">{view.public_ref}</bdi></div>
    {nonFinalCoverage ? <ReplayCoverageNotice status={view.coverage_status} ratio={coverageRatio} retryPending={retryPending} retry={retry} />
      : <div className="mt-3 rounded-lg border border-white/10 p-3"><p className={`font-semibold ${ambiguous ? "text-amber-100" : "text-foreground"}`}>{replayLabel}</p>
        <ReplayCoverageReading status={view.coverage_status} ratio={coverageRatio} />
      </div>}
    {ambiguous ? <p className="mt-2 text-amber-100">نتيجة غامضة: بيانات الأسعار لا تكفي لحسم ما حدث بالترتيب.</p> : null}
    <p className="mt-2 text-muted-foreground">تُقاس التغطية مقابل عدد الشموع المتوقعة في الفترة المطلوبة للجولة الأحدث. لا تحسم النسبة ترتيب الأحداث داخل شمعة ولا تُحسب منها عوائد رأس المال.</p>
    <p className="mt-2 text-muted-foreground">أحداث مسجّلة: {displayCount(view.events)} · موثقة: {displayCount(view.verified_events)}</p>
    <ReplayEventTimeline points={view.timeline} defaultOpen={singleSignal && view.timeline.length <= 3}
      recordsNote="قد تشمل الأحداث جولات سابقة؛ حالة الشموع تخص الجولة الأحدث." />
    <details className="mt-2 rounded-lg border border-white/10 p-3">
      <summary className="cursor-pointer font-medium">تفاصيل السجل</summary>
      <p className="mt-2 text-muted-foreground">حالة السجل: {humanStatus(view.status) === view.status ? view.status === "IMPORTED" ? "مستورَد" : "غير متاحة" : humanStatus(view.status)} · المسار التاريخي: {completedWithFullCoverage && !ambiguous ? humanLifecycle(view.lifecycle_status) : "غير محسوم"} · آخر حدث في السجل: {latest ? latest.replay_status === "VERIFIED" ? replayEventLabel(latest.event_type) : replayEventProofLabel(latest.replay_status) : view.events === 0 ? "لا أحداث مسجّلة" : "غير متاح"} · درجة الثقة المسجّلة: <bdi>{view.confidence_score ?? "غير متاحة"}</bdi></p>
    </details>
  </article>;
}

function ExtractedItemCard({ batchId, item, correctionsOpen, onSaved }: { batchId: number; item: ExtractedItem; correctionsOpen: boolean; onSaved: () => void }) {
  const canonical = item.canonical ?? {};
  const attempt = useRef<{ fingerprint: string; key: string } | null>(null);
  const inFlight = useRef(false);
  const [editing, setEditing] = useState(false);
  const [note, setNote] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [draft, setDraft] = useState(() => ({
    asset: String(canonical.asset ?? ""),
    side: String(canonical.side ?? canonical.direction ?? "LONG").toUpperCase(),
    entry: String(canonical.entry ?? ""),
    stopLoss: String(canonical.stop_loss ?? ""),
    targets: formatTargets(canonical.targets),
  }));
  useEffect(() => {
    setDraft({ asset: String(canonical.asset ?? ""), side: String(canonical.side ?? canonical.direction ?? "LONG").toUpperCase(), entry: String(canonical.entry ?? ""), stopLoss: String(canonical.stop_loss ?? ""), targets: formatTargets(canonical.targets) });
  }, [item.id, JSON.stringify(canonical)]);
  const canCorrect = correctionsOpen && !["DUPLICATE", "REJECTED"].includes(item.status.toUpperCase());
  const correction = trpc.capitalguard.historicalCorrectItem.useMutation({
    onSuccess: () => { attempt.current = null; setNote(""); setEditing(false); setError(null); onSaved(); },
    onSettled: () => { inFlight.current = false; },
    onError: () => setError("لم نتأكد من حفظ التعديل في Core. أعد المحاولة بالبيانات نفسها للتحقق."),
  });
  const update = (key: keyof typeof draft, value: string) => setDraft(current => ({ ...current, [key]: value }));
  const save = () => {
    if (!canCorrect || inFlight.current) return;
    const targets = parseTargets(draft.targets);
    if (!targets) {
      setError("تحقّق من جميع الأهداف: أدخل سعرًا موجبًا لكل هدف، ونسبة بين 0 و100 عند إضافتها بعد @. لم يُرسل التعديل.");
      return;
    }
    if (!draft.asset.trim() || !draft.entry.trim() || !draft.stopLoss.trim() || !targets.length) {
      setError("أكمل الأصل والدخول والوقف وهدفًا واحدًا على الأقل.");
      return;
    }
    const payload = { batchId, itemId: item.id, asset: draft.asset.trim().toUpperCase(), side: draft.side as "LONG" | "SHORT", entry: Number(draft.entry), stopLoss: Number(draft.stopLoss), targets, note: note.trim() || undefined };
    const fingerprint = JSON.stringify(payload);
    if (attempt.current?.fingerprint !== fingerprint) attempt.current = { fingerprint, key: crypto.randomUUID() };
    inFlight.current = true;
    correction.mutate({ ...payload, idempotencyKey: attempt.current.key });
  };
  return <div className="rounded-xl border border-white/8 bg-white/[.025] p-3"><div className="flex flex-wrap items-center justify-between gap-2"><span className="font-mono text-xs text-violet-200">#{item.order ?? "—"} · {item.item_key ?? `item-${item.id}`}</span><div className="flex flex-wrap items-center gap-2"><StatusPill value={humanStatus(item.semantic_status)}/><StatusPill value={humanSource(item.source_verification)}/>{canCorrect ? <Button type="button" variant="outline" size="sm" onClick={() => { setEditing(value => !value); setError(null); }}><Pencil className="ml-1.5 h-3.5 w-3.5"/>{editing ? "إخفاء التعديل" : "تعديل سريع"}</Button> : null}</div></div><p className="mt-2 line-clamp-2 text-xs text-muted-foreground">{item.raw_text || "بدون نص؛ راجع بيانات الوسائط والمصدر."}</p><p className="mt-2 text-xs text-muted-foreground">زمن المصدر: {item.source_timestamp ? new Date(item.source_timestamp).toLocaleString("ar-SA") : "غير متوفر"}</p>{item.missing_fields.length > 0 ? <p className="mt-2 text-xs text-amber-200">حقول ناقصة: {item.missing_fields.join("، ")}</p> : null}{item.conflicting_fields.length > 0 ? <p className="mt-2 text-xs text-rose-200">تعارض يحتاج قرارًا: {item.conflicting_fields.join("، ")}</p> : null}{item.rejection_reason ? <p className="mt-2 text-xs text-rose-200">سبب الاستبعاد: {item.rejection_reason}</p> : null}{editing ? <div className="mt-3 rounded-lg border border-cyan-300/15 bg-cyan-300/[.03] p-3"><p className="text-xs font-medium text-cyan-100">عدّل القيم ثم احفظها</p><div className="mt-3 grid gap-2 sm:grid-cols-2"><label className="text-xs text-muted-foreground">الأصل<input value={draft.asset} onChange={event => update("asset", event.target.value)} className="mt-1 w-full rounded-lg border border-white/10 bg-slate-950/70 px-2.5 py-2 text-sm text-foreground outline-none"/></label><label className="text-xs text-muted-foreground">الاتجاه<select value={draft.side} onChange={event => update("side", event.target.value)} className="mt-1 w-full rounded-lg border border-white/10 bg-slate-950/70 px-2.5 py-2 text-sm text-foreground outline-none"><option value="LONG">LONG</option><option value="SHORT">SHORT</option></select></label><label className="text-xs text-muted-foreground">الدخول<input inputMode="decimal" value={draft.entry} onChange={event => update("entry", event.target.value)} className="mt-1 w-full rounded-lg border border-white/10 bg-slate-950/70 px-2.5 py-2 text-sm text-foreground outline-none"/></label><label className="text-xs text-muted-foreground">وقف الخسارة<input inputMode="decimal" value={draft.stopLoss} onChange={event => update("stopLoss", event.target.value)} className="mt-1 w-full rounded-lg border border-white/10 bg-slate-950/70 px-2.5 py-2 text-sm text-foreground outline-none"/></label><label className="text-xs text-muted-foreground sm:col-span-2">الأهداف <span className="text-[11px]">(مثال: <bdi dir="ltr">89000@20, 90000@80</bdi>)</span><input dir="ltr" inputMode="decimal" value={draft.targets} onChange={event => update("targets", event.target.value)} className="mt-1 w-full rounded-lg border border-white/10 bg-slate-950/70 px-2.5 py-2 text-sm text-foreground outline-none"/></label></div><label className="mt-2 block text-xs">سبب التصحيح أو ملاحظة (اختياري)<input className="mt-1 w-full rounded-md border border-white/15 bg-background px-2 py-1" value={note} maxLength={240} onChange={event => setNote(event.target.value)}/></label>{error ? <p role="alert" className="mt-2 text-xs text-rose-200">{error}</p> : null}<div className="mt-3 flex gap-2"><Button type="button" size="sm" onClick={save} disabled={correction.isPending}><Save className="ml-1.5 h-3.5 w-3.5"/>{correction.isPending ? "جارٍ الحفظ…" : "حفظ التعديل"}</Button><Button type="button" variant="ghost" size="sm" onClick={() => setEditing(false)}><X className="ml-1.5 h-3.5 w-3.5"/>إلغاء</Button></div></div> : null}<details className="mt-3 rounded-lg border border-cyan-400/10 bg-cyan-400/[.02] p-3"><summary className="cursor-pointer text-xs font-medium text-cyan-100">عرض البيانات المستخرجة</summary><ExtractedFields canonical={canonical}/></details>{item.correction_history_partial ? <p className="mt-3 text-xs text-amber-200">السجل جزئي؛ قد لا تظهر التصحيحات السابقة لتشغيل السجل الإلحاقي.</p> : null}{item.correction_history?.length ? <CorrectionHistory history={item.correction_history}/> : null}</div>;
}

const correctionLabels: Record<string, string> = {
  asset: "الأصل", side: "الاتجاه", market: "السوق", order_type: "نوع الأمر",
  entry: "الدخول", stop_loss: "الوقف", targets: "الأهداف",
};
function correctionValue(field: string, value: unknown) {
  if (value == null || value === "") return "لم يكن متاحًا";
  if (field === "targets") return formatTargets(value) || "لا أهداف";
  return typeof value === "string" || typeof value === "number" ? String(value) : "قيمة غير متاحة";
}
function CorrectionHistory({ history }: { history: HistoricalCorrectionEntry[] }) {
  return <details className="mt-3 rounded-lg border border-violet-400/20 p-3 text-xs">
    <summary className="cursor-pointer font-medium text-violet-100">سجل التصحيحات ({history.length}) · الأصل محفوظ</summary>
    <ol className="mt-2 space-y-3">{history.map(entry => <li key={entry.id}>
      <p><time dateTime={entry.at}>{new Date(entry.at).toLocaleString("ar-SA")}</time> · المنهج: <bdi>{entry.method_version}</bdi></p>
      {entry.note ? <p dir="auto" className="break-words">{entry.note}</p> : null}
      {Object.entries(entry.changes).length ? <ul>{Object.entries(entry.changes).map(([field, change]) => <li key={field}>
        {correctionLabels[field] ?? "حقل مصحح"}: قبل <bdi>{correctionValue(field, change.before)}</bdi>، بعد <bdi>{correctionValue(field, change.after)}</bdi>
      </li>)}</ul> : <p>لا تغيير في الحقول المرسلة.</p>}
    </li>)}</ol>
  </details>;
}

function formatTargets(value: unknown): string { return Array.isArray(value) ? value.map(target => { const row: Record<string, unknown> = target && typeof target === "object" ? target as Record<string, unknown> : { price: target }; const price = row.price ?? row.value ?? ""; const percentage = row.percentage ?? row.close_percent; return percentage == null || percentage === "" ? String(price) : `${price}@${percentage}`; }).join(", ") : ""; }
function parseTargets(value: string): Array<{ price: number; percentage?: number }> | null {
  const targets: Array<{ price: number; percentage?: number }> = [];
  for (const token of value.split(/[,\s]+/).filter(Boolean)) {
    const parts = token.split("@");
    const [priceText, shareText] = parts;
    const price = Number(priceText);
    if (parts.length > 2 || !Number.isFinite(price) || price <= 0) return null;
    if (shareText === undefined) {
      targets.push({ price });
    } else {
      const percentage = Number(shareText);
      if (!shareText || !Number.isFinite(percentage) || percentage < 0 || percentage > 100) return null;
      targets.push({ price, percentage });
    }
  }
  return targets;
}

function ExtractedFields({ canonical }: { canonical: Record<string, unknown> }) {
  const labels: Array<[string, string]> = [["asset", "الأصل"], ["symbol", "الرمز"], ["side", "الاتجاه"], ["market", "السوق"], ["order_type", "نوع الأمر"], ["entry", "الدخول"], ["stop_loss", "الوقف"], ["take_profit", "الهدف"], ["confidence", "الثقة"]];
  const fields = labels.map(([key, label]) => ({ key, label, value: canonical[key] })).filter(field => field.value !== undefined && field.value !== null && field.value !== "");
  const targets = Array.isArray(canonical.targets) ? canonical.targets : [];
  return <div className="mt-3 grid gap-2 sm:grid-cols-2">{fields.map(field => <div key={field.key} className="rounded-lg border border-white/8 bg-white/[.025] px-3 py-2 text-xs"><span className="text-muted-foreground">{field.label}</span><p className="mt-1 font-medium text-foreground">{formatExtractedValue(field.value)}</p></div>)}{targets.length > 0 ? <div className="rounded-lg border border-white/8 bg-white/[.025] px-3 py-2 text-xs sm:col-span-2"><span className="text-muted-foreground">الأهداف</span><p className="mt-1 font-medium text-foreground">{targets.map((target, index) => `${index + 1}: ${formatExtractedValue(target)}`).join(" · ")}</p></div> : null}{fields.length === 0 && targets.length === 0 ? <p className="text-xs text-muted-foreground">لم تُستخرج قيم منظمة بعد؛ راجع النص أو الوسائط.</p> : null}</div>;
}

function normalizeSignal(signal: Record<string, unknown>) { return { receipt_id: typeof signal.receipt_id === "number" ? signal.receipt_id : typeof signal.receipt_id === "string" && /^[1-9]\d*$/.test(signal.receipt_id) ? Number(signal.receipt_id) : null, replay_status: signal.replay_status == null ? null : String(signal.replay_status), coverage_status: signal.coverage_status == null ? null : String(signal.coverage_status), coverage_ratio: signal.coverage_ratio, public_ref: String(signal.public_ref ?? "signal"), asset: signal.asset == null ? null : String(signal.asset), side: signal.side == null ? null : String(signal.side), status: String(signal.status ?? "UNKNOWN"), confidence_score: signal.confidence_score == null ? null : String(signal.confidence_score), events: recordedCount(signal.events), verified_events: recordedCount(signal.verified_events), lifecycle_status: String(signal.lifecycle_status ?? ""), timeline: Array.isArray(signal.timeline) ? signal.timeline as TimelinePoint[] : [] }; }
function formatExtractedValue(value: unknown): string { if (Array.isArray(value)) return value.map(formatExtractedValue).join("، "); if (value && typeof value === "object") return Object.entries(value as Record<string, unknown>).map(([key, item]) => `${key}: ${formatExtractedValue(item)}`).join(" · "); return String(value); }
function humanStatus(value: string): string { return ({ SUCCESS: "استخراج مكتمل", INCOMPLETE: "يحتاج بيانات بسيطة", CONFLICT: "تعارض يحتاج اختيارك", STAGED: "تم الاستلام", DUPLICATE: "مكرر — لا تغيير", REJECTED: "لم يُسجل", REVIEW_REQUIRED: "تم التحليل — أكمل القيم الناقصة", EVIDENCE_INGESTED: "تم ربط الدليل", VALIDATED: "تم التحقق", REPLAYED: "اكتملت المحاكاة" } as Record<string, string>)[value] ?? value; }
function humanResult(value: string): string { return ({ CHANGED: "نتيجة: تغييرات مسجلة", PARTIAL_CHANGE: "نتيجة: تغييرات جزئية", NO_CHANGE: "نتيجة: لا تغيير" } as Record<string, string>)[value] ?? `نتيجة: ${value}`; }
function humanLifecycle(value: string): string { return ({ NOT_ACTIVATED: "لم يتفعّل تاريخيًا", ACTIVE: "مستمر تاريخيًا", AMBIGUOUS: "نتيجة غامضة", CLOSED_SL: "أُغلق عند الوقف", CLOSED_SOURCE: "أُغلق وفق المصدر", CLOSED_TARGETS: "اكتملت الأهداف" } as Record<string, string>)[value] ?? "غير متاح"; }
function humanSource(value: string): string { return value === "VERIFIED_PROVENANCE" ? "مصدر موثق" : value === "UNVERIFIED" ? "مصدر غير موثق" : value; }
function humanNextAction(value: string): string { return ({ OWNER_REVIEW: "أكمل القيم الناقصة إن وجدت", EVIDENCE_INGESTION: "جارٍ تجهيز التتبع التاريخي", G5_DRAFT_REVIEW: "جارٍ ربط القيم بالتتبع", REPLAY_REVIEW: "المحاكاة جاهزة للعرض", REPORT_READY: "التقرير جاهز" } as Record<string, string>)[value] ?? "الحالة محدثة"; }
