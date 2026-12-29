import { historicalIntakeItemReason } from "@shared/web-intake";
import AnalystAssignment from "@/components/AnalystAssignment";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import DashboardLayout from "@/components/DashboardLayout";
import React from "react";
import { KpiCard, PreviewNotice, SectionTitle, StatusPill } from "@/components/finance-ui";
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogTitle } from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { trpc } from "@/lib/trpc";
import { BadgeCheck, DatabaseZap, ShieldCheck, UsersRound } from "lucide-react";
import { IntakeBatchView } from "@/components/ForwardResultsInspector";
import { toast } from "sonner";

type ReviewBatch = { id: number; ref: string; status: string; source_kind: string; total_records: number; accepted_records: number; rejected_records: number; replay_ready: boolean; replay_signal_count: number; replay_block_reason: string | null };

type BatchDecision = { batch: ReviewBatch; action: "approve" | "reject" | "ingest" | "replay" };
const decisionLabels = { approve: "اعتماد الدفعة", reject: "رفض الدفعة", ingest: "إدخال الأدلة", replay: "تشغيل المحاكاة التاريخية" };
const isCount = (value: number | undefined): value is number => typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
// Arabic display labels; raw codes stay transport/proof keys only, never headings.
const severityLabel = (value: string) => value === "critical" ? "حرج" : value === "warning" ? "تحذير" : "معلومة";
const categoryLabel = (value: string) => ({ PUBLICATION: "نشر", LIFECYCLE: "دورة حياة", AUDIT: "تدقيق" } as Record<string, string>)[value] ?? "حدث تشغيلي";
const readinessReasonLabel = (value: string) => ({
  RESTORE_DRILL_DEFERRED: "تمرين الاستعادة مؤجل",
  NO_R5_OBSERVATION_WINDOW: "فترة الاستقرار لم تبدأ بعد",
  R5_OBSERVATION_WINDOW_INCOMPLETE: "فترة الاستقرار لم تكتمل بعد",
  OUTBOX_NOT_DRAINED: "صندوق الإرسال غير فارغ",
  OWNER_REVIEW_BACKLOG: "مراجعات مالك متراكمة",
  REPLAY_PENDING_BACKLOG: "محاكاة تاريخية متراكمة",
} as Record<string, string>)[value] ?? "سبب مسجل في السجل الداخلي";
const sourceKindLabel = (value: string) => ({
  FORWARD: "رسالة معاد توجيهها", TELEGRAM_FORWARD: "رسالة معاد توجيهها من تيليجرام",
  MANUAL_ADMIN_IMPORT: "إدخال يدوي من المالك", TELEGRAM_EXPORT: "تصدير تيليجرام",
  PUBLIC_CHANNEL_PREVIEW: "معاينة قناة عامة", AUTHORIZED_USER_HISTORY: "سجل مستخدم مأذون",
  TELEGRAM: "تيليجرام", WEB_UNVERIFIED: "ويب غير موثق",
} as Record<string, string>)[value] ?? "مصدر غير معروف";

export default function Admin() {
  const [decision, setDecision] = React.useState<BatchDecision | null>(null);
  const [reviewPage, setReviewPage] = React.useState(0);
  const [seen, setSeen] = React.useState<{ snapshot: string; pages: number[] } | null>(null);
  const [queueSearch, setQueueSearch] = React.useState("");
  const [queueSort, setQueueSort] = React.useState("core");
  const [replayingBatchId, setReplayingBatchId] = React.useState<number | null>(null);
  const [inspectedBatch, setInspectedBatch] = React.useState<Pick<ReviewBatch, "id" | "ref"> | null>(null);
  const inspectedBatchId = inspectedBatch?.id ?? null;
  const inspectorSectionRef = React.useRef<HTMLElement | null>(null);
  React.useEffect(() => {
    if (inspectedBatchId === null) return;
    const frame = window.requestAnimationFrame(() => {
      inspectorSectionRef.current?.scrollIntoView?.({ behavior: "smooth", block: "start" });
      inspectorSectionRef.current?.focus({ preventScroll: true });
    });
    return () => window.cancelAnimationFrame(frame);
  }, [inspectedBatchId]);
  const adminReadOptions = { refetchInterval: 30_000, staleTime: 15_000, refetchOnWindowFocus: false } as const;
  const overview = trpc.capitalguard.admin.overview.useQuery(undefined, adminReadOptions);
  const ownerControls = trpc.capitalguard.admin.ownerControls.useQuery(undefined, adminReadOptions);
  const [controlReason, setControlReason] = React.useState("");
  const setOwnerControl = trpc.capitalguard.admin.setOwnerControl.useMutation({
    onSuccess: result => { toast.success(result.state === "open" ? `فُتح: ${result.label}` : result.state === "paused" ? `أُوقف عاماً: ${result.label}` : `قُيّد: ${result.label}`); void ownerControls.refetch(); },
    onError: () => toast.error("رفض النظام تغيير القيد. التقييد أو الإيقاف العام يحتاج سبباً معلناً."),
  });
  const batches = trpc.capitalguard.admin.historicalReviewBatches.useQuery(undefined, adminReadOptions);
  const operations = trpc.capitalguard.admin.operationsFeed.useQuery(undefined, adminReadOptions);
  const operationsFeed = operations.data;
  const operationsSummary = operationsFeed?.summary;
  const verifiedOperations = !operations.isError && operations.fetchStatus !== "paused" && operationsSummary
    && [operationsSummary.critical, operationsSummary.warning, operationsSummary.total].every(value => Number.isSafeInteger(value) && value >= 0)
    && Array.isArray(operationsFeed.events) ? operationsFeed : undefined;
  const r5 = trpc.capitalguard.admin.r5Readiness.useQuery(undefined, adminReadOptions);
  const historicalQuality = trpc.capitalguard.admin.historicalTrustQuality.useQuery(undefined, adminReadOptions);
  const qualityReport = historicalQuality.data;
  const quality = qualityReport?.quality;
  const verifiedQuality = !historicalQuality.isError && historicalQuality.fetchStatus !== "paused"
    && (qualityReport?.status === "HOLD" || qualityReport?.status === "EVIDENCE_READY") && quality
    && [quality.total_signals, quality.reviewed_attributions, quality.excluded_signals, quality.verified_replay_events,
      quality.market_evidence_artifacts, quality.pending_attributions].every(value => Number.isSafeInteger(value) && value >= 0)
    && Number.isFinite(quality.replay_coverage_percent) && quality.replay_coverage_percent >= 0 && quality.replay_coverage_percent <= 100
    ? qualityReport : undefined;
  const historicalReadiness = trpc.capitalguard.admin.historicalTrustReadiness.useQuery(undefined, adminReadOptions);
  const readiness = historicalReadiness.data;
  const readinessSnapshot = readiness?.snapshot;
  const verifiedReadiness = !historicalReadiness.isError && historicalReadiness.fetchStatus !== "paused"
    && (readiness?.status === "HOLD" || readiness?.status === "READY_FOR_OWNER_RELEASE") && readinessSnapshot
    && [readinessSnapshot.sample_size, readinessSnapshot.reviewed_attributions, readinessSnapshot.pending_attributions].every(isCount)
    && (readinessSnapshot.sample_size === 0 || (Number.isFinite(readinessSnapshot.replay_coverage_percent)
      && readinessSnapshot.replay_coverage_percent >= 0 && readinessSnapshot.replay_coverage_percent <= 100))
    && Array.isArray(readiness.reasons) && readiness.reasons.every(reason => typeof reason === "string")
    ? { status: readiness.status, reasons: readiness.reasons, snapshot: readinessSnapshot } : undefined;
  const inspector = trpc.capitalguard.historicalIntakeDetail.useQuery({ batchId: inspectedBatchId ?? 1 }, { enabled: inspectedBatchId !== null, staleTime: 10_000, refetchOnWindowFocus: true });
  const inspectorReport = trpc.capitalguard.historicalIntakeReport.useQuery({ batchId: inspectedBatchId ?? 1 }, { enabled: inspectedBatchId !== null, staleTime: 10_000, refetchOnWindowFocus: true });
  const readBatch = inspector.data?.batch;
  const exactBatch = inspectedBatch && readBatch && !inspector.isError
    && readBatch.id === inspectedBatch.id && readBatch.ref === inspectedBatch.ref ? readBatch : undefined;
  const readReport = inspectorReport.data?.report;
  const exactReport = exactBatch && readReport && !inspectorReport.isError
    && readReport.batch_id === exactBatch.id && readReport.batch_ref === exactBatch.ref ? readReport : undefined;
  const batchReadPending = inspector.isLoading || (!exactBatch && inspector.isFetching);
  const reportReadPending = inspectorReport.isLoading || (!exactReport && inspectorReport.isFetching);
  const review = trpc.capitalguard.admin.reviewHistoricalBatch.useMutation({
    onSuccess: result => { toast.success(`تم تسجيل القرار: ${typeof result.status_label === "string" && result.status_label ? result.status_label : "الحالة غير متاحة"}`); void batches.refetch(); },
    onError: () => toast.error("رفض النظام الأمر أو تعذر تنفيذ المراجعة."),
  });
  const ingest = trpc.capitalguard.admin.ingestHistoricalEvidence.useMutation({
    onSuccess: result => { toast.success(`اكتمل إدخال الأدلة: ${String(result.ingested ?? 0)} سجل.`); void batches.refetch(); },
    onError: () => toast.error("لم يكتمل إدخال الأدلة. بقيت البيانات الحية دون تغيير."),
  });
  const replayBinance = trpc.capitalguard.admin.replayReviewedBatchFromBinance.useMutation({
    onSuccess: result => { setReplayingBatchId(null); toast.success(`اكتملت المحاكاة التاريخية للدفعة: ${result.event_count} حدثاً. بقيت بوابة التصنيف والتجارة موقوفة.`); void batches.refetch(); void historicalQuality.refetch(); void historicalReadiness.refetch(); },
    onError: error => {
      setReplayingBatchId(null);
      const message = String(error.message ?? "");
      if (message.includes("HISTORICAL_REPLAY_NOT_READY")) toast.warning("لا توجد إشارات مراجعة جاهزة للمحاكاة التاريخية بعد. يجب تجهيز الإشارات أولاً.");
      else if (message.includes("HISTORICAL_SOURCE_UNAVAILABLE")) toast.error("مصدر بيانات السوق غير متاح الآن. لم تتغير أي بيانات.");
      else if (message.includes("HISTORICAL_EVIDENCE_REQUIRED")) toast.warning("يجب إدخال الأدلة واعتمادها قبل تشغيل المحاكاة التاريخية.");
      else toast.error("رفض النظام تشغيل المحاكاة التاريخية. لم تتغير أي بيانات.");
    },
  });
  const overviewData = !overview.isError && overview.fetchStatus !== "paused" ? overview.data : undefined;
  const overviewLoading = overview.fetchStatus !== "paused" && overview.isLoading;
  const queueLoading = batches.fetchStatus !== "paused" && batches.isLoading;
  const pendingReviews = !batches.isError && batches.fetchStatus !== "paused" && Array.isArray(batches.data)
    ? batches.data.filter(batch => ["DRY_RUN", "REVIEW_REQUIRED"].includes(batch.status)).length : undefined;
  const liveQueue = batches.data ?? [];
  const needle = queueSearch.trim().toUpperCase();
  const queue = liveQueue.filter(batch => [batch.ref, batch.source_kind, batch.status].some(value => value.toUpperCase().includes(needle)));
  if (queueSort === "reference") queue.sort((a, b) => a.ref.localeCompare(b.ref));
  if (queueSort === "status") queue.sort((a, b) => a.status.localeCompare(b.status) || a.ref.localeCompare(b.ref));
  const hasLiveConnection = batches.isSuccess;
  const decisionDetail = trpc.capitalguard.admin.previewHistoricalBatchReview.useQuery({ batchId: decision?.batch.id ?? 1, page: reviewPage }, { enabled: decision?.action === "approve", refetchOnWindowFocus: true });
  const reviewBatch = decisionDetail.data;
  const reviewReadInFlight = decisionDetail.isFetching || decisionDetail.isLoading;
  const showPage = decision?.action === "approve" && !reviewReadInFlight && !decisionDetail.isError
    && reviewBatch?.id === decision.batch.id && reviewBatch.page === reviewPage;
  React.useEffect(() => {
    if (!showPage || !reviewBatch) return;
    setSeen(previous => {
      if (previous?.snapshot !== reviewBatch.snapshot) return { snapshot: reviewBatch.snapshot, pages: [reviewBatch.page] };
      if (previous.pages.includes(reviewBatch.page)) return previous;
      return { snapshot: previous.snapshot, pages: [...previous.pages, reviewBatch.page] };
    });
  }, [showPage, reviewBatch?.snapshot, reviewBatch?.page]);
  const approveReady = showPage && reviewBatch?.can_approve && seen?.snapshot === reviewBatch.snapshot && seen.pages.length === reviewBatch.page_count;
  const replayBlockMessage = (batch: ReviewBatch) => batch.replay_block_reason === "HISTORICAL_REPLAY_NOT_READY" ? "بانتظار تجهيز إشارات المراجعة" : "غير مؤهل للتشغيل بعد";
  const applyDecision = () => {
    if (!decision) return;
    const { batch, action } = decision;
    if (action === "approve" && !approveReady) return;
    if (action === "approve" || action === "reject") review.mutate({ batchId: batch.id, approved: action === "approve", ...(action === "approve" && reviewBatch ? { reviewedSnapshot: reviewBatch.snapshot } : {}), note: `Owner review from CapitalGuard Web (${action === "approve" ? "اعتماد" : "رفض"})` });
    if (action === "ingest") ingest.mutate({ batchId: batch.id });
    if (action === "replay") { setReplayingBatchId(batch.id); replayBinance.mutate({ batchId: batch.id }); }
    setDecision(null);
  };
  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[1380px]">
    <div className="mb-6"><p className="mb-2 text-xs font-semibold uppercase tracking-[.2em] text-amber-300">مراجعة المالك</p><h1 className="text-3xl font-semibold">العمليات</h1><p className="mt-2 max-w-2xl text-sm leading-6 text-muted-foreground">ابدأ بمراجعة الدفعات، ثم افحص الأدلة أو أعد التحليل. يُحفظ سبب كل قرار.</p></div><nav aria-label="أقسام العمليات" className="mb-6 grid grid-cols-2 gap-2 rounded-2xl border border-white/8 bg-card/60 p-2 sm:grid-cols-4"><a href="#review-queue" className="rounded-xl px-3 py-2 text-center text-xs text-amber-100 transition hover:bg-amber-300/10">المراجعة</a><a href="#readiness" className="rounded-xl px-3 py-2 text-center text-xs text-amber-100 transition hover:bg-amber-300/10">الجاهزية</a><a href="#operations-feed" className="rounded-xl px-3 py-2 text-center text-xs text-amber-100 transition hover:bg-amber-300/10">الأحداث</a><a href="#quality" className="rounded-xl px-3 py-2 text-center text-xs text-amber-100 transition hover:bg-amber-300/10">الجودة</a></nav>
    <PreviewNotice isLive={hasLiveConnection} />
    {hasLiveConnection && <AnalystAssignment />}
    <section aria-label="نظرة عامة على العمليات" className="grid gap-4 md:grid-cols-4">
      <KpiCard label="المستخدمون" value={overviewLoading ? "جارٍ التحميل" : isCount(overviewData?.users) ? String(overviewData.users) : "غير متاح"} icon={<UsersRound className="h-4 w-4"/>} tone="cyan"/>
      <KpiCard label="القنوات" value="غير متاح" change="الملخص لا يقدّم عدداً مقاساً للقنوات" icon={<DatabaseZap className="h-4 w-4"/>} tone="violet"/>
      <KpiCard label="مراجعات معلّقة" value={queueLoading ? "جارٍ التحميل" : pendingReviews === undefined ? "غير متاح" : String(pendingReviews)} change={!queueLoading && pendingReviews === 0 ? "لا دفعات بانتظار المراجعة في القراءة" : undefined} icon={<ShieldCheck className="h-4 w-4"/>} tone="amber"/>
      <KpiCard label="فحص اتصال الخدمة" value={overviewLoading ? "جارٍ التحقق" : overviewData?.connection === "ready" ? "نجح الفحص" : "تعذّر التحقق"} icon={<BadgeCheck className="h-4 w-4"/>} tone="emerald"/>
    </section>
    <section id="owner-controls" className="mt-6 scroll-mt-6 rounded-3xl border border-emerald-400/20 bg-emerald-400/[.035] p-5">
      <SectionTitle eyebrow="فتح للجميع" title="قيود الأسطح بيد المالك" />
      <p className="mb-4 text-sm leading-6 text-muted-foreground">كل سطح منفذ مفتوح للجميع افتراضياً. التقييد أو الإيقاف العام قرارك من هنا، يظهر سببه، وينعكس فوراً من السجل المحفوظ بلا إعادة نشر. التقييد يبقي الأدوار المعلنة (في القراءات الخاصة: أنت وحدك)، والإيقاف العام يمنع الجميع. الهوية والعزل باقيان: كل حساب يرى بياناته فقط.</p>
      {ownerControls.isLoading ? <p className="py-4 text-sm text-muted-foreground">جارٍ تحميل قيود الأسطح…</p>
        : ownerControls.isError ? <p className="rounded-2xl border border-rose-400/20 bg-rose-400/5 p-4 text-sm text-rose-100">تعذر جلب قيود الأسطح ؛ لا يُفترض أي قيد من هذه القراءة.</p>
        : <div className="space-y-3">
            <label className="flex items-center gap-2 text-sm">سبب التقييد أو الإيقاف المعلن <input className="min-w-64 rounded-lg border border-white/15 bg-card px-3 py-2" value={controlReason} onChange={e => setControlReason(e.target.value)} placeholder="مثال: صيانة مؤقتة" /></label>
            {(ownerControls.data ?? []).map(control => <div key={control.key} className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-white/7 bg-white/[.025] p-4">
              <div><p className="text-sm font-medium">{control.label} <span className={control.state === "open" ? "text-emerald-300" : "text-amber-300"}>{control.state === "open" ? "· مفتوح للجميع" : control.state === "paused" ? "· موقوف عاماً عن الجميع" : "· مقيد"}</span></p>
              <p className="mt-1 max-w-2xl text-xs leading-5 text-muted-foreground">{control.reason}</p></div>
              {control.toggleable
                ? <div className="flex gap-2">
                    <Button size="sm" disabled={setOwnerControl.isPending || control.state === "open"} onClick={() => setOwnerControl.mutate({ surface: control.key, state: "open", reason: "" })}>فتح للجميع</Button>
                    <Button size="sm" variant="outline" disabled={setOwnerControl.isPending || control.state === "restricted" || !controlReason.trim()} onClick={() => setOwnerControl.mutate({ surface: control.key, state: "restricted", reason: controlReason.trim() })}>تقييد بالسبب أعلاه</Button>
                    <Button size="sm" variant="outline" disabled={setOwnerControl.isPending || control.state === "paused" || !controlReason.trim()} onClick={() => setOwnerControl.mutate({ surface: control.key, state: "paused", reason: controlReason.trim() })}>إيقاف عام بالسبب أعلاه</Button>
                  </div>
                : <span className="text-xs text-muted-foreground">لا يُفتح من هنا — السبب أعلاه</span>}
            </div>)}
          </div>}
    </section>
    <section id="review-queue" className="mt-6 scroll-mt-6 rounded-3xl border border-white/8 bg-card/70 p-5"><SectionTitle eyebrow="مراجعة الدفعات" title="طابور الاعتماد"/><div className="mb-4 flex flex-wrap gap-3 text-sm"><label className="flex items-center gap-2">بحث <input className="rounded-lg border border-white/15 bg-card px-3 py-2" value={queueSearch} onChange={e => setQueueSearch(e.target.value)} placeholder="المرجع أو الحالة" /></label><label className="flex items-center gap-2">ترتيب <select className="rounded-lg border border-white/15 bg-card px-3 py-2" value={queueSort} onChange={e => setQueueSort(e.target.value)}><option value="core">الترتيب الأصلي</option><option value="reference">حسب المرجع</option><option value="status">حسب الحالة</option></select></label></div>{batches.isLoading ? <p className="py-8 text-sm text-muted-foreground">جارٍ تحميل طابور المراجعة…</p> : batches.isError ? <p className="rounded-2xl border border-rose-400/20 bg-rose-400/5 p-4 text-sm text-rose-100">تعذر جلب طابور المراجعة. لم تُعرض أي بيانات بديلة؛ راجع الاتصال وصلاحية المالك ثم أعد المحاولة.</p> : queue.length === 0 ? <p className="rounded-2xl border border-white/8 bg-white/[.025] p-4 text-sm text-muted-foreground">{needle ? "لا توجد دفعات مطابقة للبحث." : "لا توجد دفعات تاريخية مؤهلة للمراجعة حالياً."}</p> : <div className="space-y-3">{queue.map((batch, index) => <div key={batch.ref} className="grid gap-3 rounded-2xl border border-white/7 bg-white/[.025] p-4 lg:grid-cols-[1.1fr_.9fr_.9fr_1fr_auto] lg:items-center"><div><p className="font-mono text-xs text-amber-200">{index + 1}. {batch.ref}</p><p className="mt-1 text-sm font-medium">{sourceKindLabel(batch.source_kind)}</p><p className="mt-1 text-xs text-muted-foreground">مقبول {batch.accepted_records} · مرفوض {batch.rejected_records} · إجمالي {batch.total_records}</p></div><StatusPill value={batch.status}/><span className="text-xs text-muted-foreground">تاريخي فقط</span><span className="text-xs text-cyan-200">لا توصية حية ولا صفقة مستخدم</span><div className="flex flex-wrap gap-2"><Button size="sm" variant="outline" className="border-violet-400/25 text-violet-100" aria-pressed={inspectedBatchId === batch.id} onClick={() => setInspectedBatch({id:batch.id, ref:batch.ref})}>{inspectedBatchId === batch.id ? "النتائج مفتوحة أدناه" : "استعراض الاستخراج"}</Button>{["DRY_RUN", "REVIEW_REQUIRED"].includes(batch.status) ? <><Button size="sm" className="bg-emerald-400 text-slate-950 hover:bg-emerald-300" disabled={review.isPending} onClick={() => { setSeen(null); setReviewPage(0); setDecision({ batch, action: "approve" }); }}>اعتماد</Button><Button size="sm" variant="outline" className="border-rose-400/25 text-rose-200" disabled={review.isPending} onClick={() => setDecision({ batch, action: "reject" })}>رفض</Button></> : null}{batch.status === "VALIDATED" ? <Button size="sm" className="bg-cyan-400 text-slate-950 hover:bg-cyan-300" disabled={ingest.isPending} onClick={() => setDecision({ batch, action: "ingest" })}>إدخال الأدلة</Button> : null}{batch.status === "EVIDENCE_INGESTED" ? batch.replay_ready ? <Button size="sm" className="bg-cyan-400 text-slate-950 hover:bg-cyan-300" disabled={replayBinance.isPending} onClick={() => setDecision({ batch, action: "replay" })}>{replayingBatchId === batch.id ? "جارٍ تشغيل المحاكاة التاريخية…" : `تشغيل المحاكاة التاريخية (${batch.replay_signal_count})`}</Button> : <span className="rounded-lg border border-amber-400/20 bg-amber-400/5 px-3 py-2 text-xs text-amber-100">{replayBlockMessage(batch)}</span> : null}</div></div>)}</div>}</section>
    {inspectedBatch ? <section ref={inspectorSectionRef} tabIndex={-1} aria-live="polite" aria-busy={batchReadPending} className="mt-6 scroll-mt-6 rounded-3xl border border-violet-400/20 bg-violet-400/[.045] p-5 outline-none">
      <SectionTitle eyebrow="استعراض النتائج" title="ما الذي استخرجه النظام؟" action={<Button size="sm" variant="outline" onClick={() => setInspectedBatch(null)}>إغلاق الاستعراض</Button>}/>
      {batchReadPending ? <WorkspaceReadState state="loading" message="جارٍ تحميل تفاصيل المصدر والاستخراج …" /> : !exactBatch
        ? <WorkspaceReadState state="failure" message="تعذر تحميل تفاصيل هذه الدفعة. لم تُعرض بيانات بديلة." onRetry={() => { void inspector.refetch({cancelRefetch:false}); }} />
        : <>
          <IntakeBatchView batch={exactBatch} report={exactReport} onRefresh={() => { void inspector.refetch(); void inspectorReport.refetch(); }} />
          {!exactReport ? reportReadPending
            ? <WorkspaceReadState state="loading" className="mt-4" message="جارٍ تحميل نتيجة تدقيق هذه الدفعة…" />
            : <WorkspaceReadState state="failure" className="mt-4" message="تعذر تحميل نتيجة تدقيق هذه الدفعة." onRetry={() => { void inspectorReport.refetch({cancelRefetch:false}); }} />
            : null}
        </>}
    </section> : null}
    <section id="readiness" className="mt-6 scroll-mt-6 rounded-3xl border border-amber-400/20 bg-amber-400/[.045] p-5"><SectionTitle eyebrow="بوابة عدم التجارة" title="حالة الجاهزية التجارية" action={<StatusPill value={r5.data?.status ?? "HOLD"}/>}/>{r5.isLoading ? <p className="py-4 text-sm text-muted-foreground">جارٍ تقييم حواجز الجاهزية التجارية…</p> : r5.isError ? <p className="rounded-2xl border border-rose-400/20 bg-rose-400/5 p-4 text-sm text-rose-100">تعذر جلب حالة الجاهزية. لا يُفسر ذلك كموافقة تجارية.</p> : <><p className="text-sm text-amber-100">الدفع والنسخ التجاري معطلان صراحةً. تظل الحالة موقوفة حتى اكتمال أدلة الاستعادة وفترة الاستقرار.</p><div className="mt-4 grid gap-3 md:grid-cols-3"><KpiCard label="متراكم صندوق الإرسال" value={String(r5.data?.snapshot.outbox_backlog ?? 0)} icon={<DatabaseZap className="h-4 w-4"/>} tone="cyan"/><KpiCard label="متراكم مراجعة المالك" value={String(r5.data?.snapshot.owner_review_backlog ?? 0)} icon={<ShieldCheck className="h-4 w-4"/>} tone="amber"/><KpiCard label="متراكم المحاكاة التاريخية" value={String(r5.data?.snapshot.replay_backlog ?? 0)} icon={<BadgeCheck className="h-4 w-4"/>} tone="violet"/></div><div className="mt-4 flex flex-wrap gap-2 text-xs"><span className="rounded-full bg-white/5 px-2.5 py-1">{r5.data?.execution_controls.auto_trade_enabled ? "التداول الآلي مفعّل" : "التداول الآلي معطّل"}</span><span className="rounded-full bg-white/5 px-2.5 py-1">{r5.data?.execution_controls.trade_live_enabled ? "التنفيذ الحي مفعّل" : "التنفيذ الحي معطّل"}</span><span className="rounded-full bg-white/5 px-2.5 py-1">فترة الاستقرار {r5.data?.observation.elapsed_hours ?? 0} من {r5.data?.observation.required_hours ?? 0} ساعة</span>{r5.data?.reasons.map(reason => <span key={reason} className="rounded-full bg-amber-400/10 px-2.5 py-1 text-amber-100">{readinessReasonLabel(reason)}</span>)}</div></>}</section>
    <section id="operations-feed" className="mt-6 scroll-mt-6 rounded-3xl border border-white/8 bg-card/70 p-5">
      <SectionTitle eyebrow="سجل التشغيل" title="سجل الأحداث التشغيلي"/>
      {!verifiedOperations ? (
        operations.isLoading || operations.isFetching
          ? <WorkspaceReadState state="loading" message="جارٍ تحميل الأحداث التشغيلية…" />
          : <WorkspaceReadState state="failure" message="تعذر جلب سجل الأحداث . لا تُعرض بيانات بديلة."
              onRetry={operations.fetchStatus !== "paused" ? () => { void operations.refetch({cancelRefetch:false}); } : undefined} />
      ) : <>
        <div className="mb-4 grid gap-3 sm:grid-cols-3">
          <div className="rounded-xl bg-rose-400/10 p-3 text-sm text-rose-100">حرج: {verifiedOperations.summary.critical}</div>
          <div className="rounded-xl bg-amber-400/10 p-3 text-sm text-amber-100">تحذير: {verifiedOperations.summary.warning}</div>
          <div className="rounded-xl bg-cyan-400/10 p-3 text-sm text-cyan-100">آخر 100 حدث: {verifiedOperations.summary.total}</div>
        </div>
        {verifiedOperations.events.length === 0 ? <p className="rounded-2xl border border-white/8 bg-white/[.025] p-4 text-sm text-muted-foreground">لا توجد أحداث تشغيلية حديثة في القراءة.</p> : <div className="space-y-2">{verifiedOperations.events.map(event => <div key={event.id} className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-white/8 bg-white/[.025] px-3 py-2 text-xs"><div className="flex items-center gap-2"><span className={event.severity === "critical" ? "text-rose-200" : event.severity === "warning" ? "text-amber-200" : "text-cyan-200"}>{severityLabel(event.severity)}</span><span>{categoryLabel(event.category)}</span></div><div className="flex items-center gap-3 text-muted-foreground"><span>{event.record_ref?.trim() ? "مرجع مسجل في السجل الداخلي" : "بلا مرجع مسجل"}</span><span>{new Date(event.occurred_at).toLocaleString("en-GB", {timeZone: "Asia/Aden", hourCycle: "h23"})}</span></div></div>)}</div>}
      </>}
    </section>
    <section className="mt-6 grid gap-4 lg:grid-cols-3"><Rule title="دور المدير" detail="تعتمد الدفعات عبر جلسة Telegram للمالك، ثم يُعاد فحص هوية المالك ومفتاح الخدمة."/><Rule title="إدخال الأدلة" detail="يبدأ بعد مراجعة المالك؛ يستخدم مفتاح منع تكرار وسجل تدقيق ولا يحول السجل إلى توصية حية."/><Rule title="حماية السمعة" detail="عدم مطابقة النتيجة المالية وتعارض الخط الزمني لا يجعلان السجل مؤهلاً للتصنيف تلقائيًا."/></section>
    <section id="quality" className="mt-6 scroll-mt-6 rounded-3xl border border-cyan-400/20 bg-cyan-400/[.035] p-5">
      <SectionTitle eyebrow="التدقيق التاريخي" title="جودة دليل الثقة التاريخية" />
      {!verifiedQuality ? (
        historicalQuality.isLoading || historicalQuality.isFetching
          ? <WorkspaceReadState state="loading" message="جارٍ تحميل تقرير جودة الدليل التاريخي…" />
          : <WorkspaceReadState state="failure" message="تعذّر تحميل تقرير جودة الدليل التاريخي. لا يمكن معرفة حالة الدليل من هذه القراءة."
              onRetry={historicalQuality.fetchStatus === "idle" ? () => { void historicalQuality.refetch({cancelRefetch:false}); } : undefined} />
      ) : <>
        <p className="text-sm font-medium text-cyan-100">{verifiedQuality.status === "EVIDENCE_READY" ? "توجد إشارات مؤهلة في تقرير الجودة" : "لا إشارات مؤهلة في تقرير الجودة"}</p>
        <p className="mt-2 text-sm text-muted-foreground">قراءة تشغيلية غير تجارية. وجود دليل سوق لا يعني اكتمال الشموع أو السماح بالتصنيف العام.</p>
        <div className="mt-4 grid gap-3 md:grid-cols-4">
          <KpiCard label="إجمالي السجلات" value={String(verifiedQuality.quality.total_signals)} icon={<DatabaseZap className="h-4 w-4"/>} tone="cyan"/>
          <KpiCard label="نسبة الإشارات التي لها دليل سوق" value={verifiedQuality.quality.total_signals === 0 ? "لا عينة" : `${verifiedQuality.quality.replay_coverage_percent}%`} icon={<BadgeCheck className="h-4 w-4"/>} tone="violet"/>
          <KpiCard label="إسنادات مراجعَة" value={String(verifiedQuality.quality.reviewed_attributions)} icon={<ShieldCheck className="h-4 w-4"/>} tone="emerald"/>
          <KpiCard label="مستبعد من الترتيب" value={String(verifiedQuality.quality.excluded_signals)} icon={<UsersRound className="h-4 w-4"/>} tone="amber"/>
        </div>
        <dl className="mt-4 flex flex-wrap gap-3 text-sm text-muted-foreground">
          <div><dt className="inline">أحداث محاكاة موثقة: </dt><dd className="inline">{verifiedQuality.quality.verified_replay_events}</dd></div>
          <div><dt className="inline">أدلة سوق مسجّلة: </dt><dd className="inline">{verifiedQuality.quality.market_evidence_artifacts}</dd></div>
          <div><dt className="inline">إسنادات بانتظار المراجعة: </dt><dd className="inline">{verifiedQuality.quality.pending_attributions}</dd></div>
        </dl>
      </>}
    </section>
    <section aria-label="بوابة اعتماد الثقة التاريخية" className="mt-6 rounded-3xl border border-violet-400/20 bg-violet-400/[.035] p-5">
      <SectionTitle eyebrow="بوابة التصنيف العام التاريخي" title="بوابة اعتماد الثقة التاريخية" action={verifiedReadiness && !historicalReadiness.isLoading ? <span className="rounded-full bg-violet-400/10 px-2.5 py-1 text-center text-[11px] text-violet-100">{verifiedReadiness.status === "HOLD" ? "النشر موقوف" : "بانتظار قرار المالك"}</span> : undefined}/>
      {historicalReadiness.fetchStatus !== "paused" && (historicalReadiness.isLoading || (!verifiedReadiness && historicalReadiness.isFetching)) ? (
        <WorkspaceReadState state="loading" message="جارٍ فحص بوابة اعتماد التصنيف التاريخي…" />
      ) : !verifiedReadiness ? (
        <WorkspaceReadState state="failure" message="تعذّر فحص بوابة اعتماد التصنيف التاريخي. لا يمكن اعتبار ذلك موافقة على النشر."
          onRetry={historicalReadiness.fetchStatus !== "paused" ? () => { void historicalReadiness.refetch({cancelRefetch:false}); } : undefined} />
      ) : <>
        <p className="text-sm text-violet-100">هذه البوابة لا تفعّل تجارة أو Copy Trading. التصنيف العام يبقى موقوفاً حتى اكتمال العينة والتغطية ومراجعة الإسناد وقرار التشغيل الصريح.</p>
        <div className="mt-4 grid gap-3 md:grid-cols-4">
          <KpiCard label="حجم العينة" value={String(verifiedReadiness.snapshot.sample_size)} icon={<DatabaseZap className="h-4 w-4"/>} tone="violet"/>
          <KpiCard label="نسبة الإشارات التي لها دليل سوق" value={verifiedReadiness.snapshot.sample_size === 0 ? "لا عينة" : `${verifiedReadiness.snapshot.replay_coverage_percent}%`}
            change={verifiedReadiness.snapshot.sample_size > 0 ? `حجم العينة: ${verifiedReadiness.snapshot.sample_size} إشارة` : "لا إشارات في العينة لقياس التغطية"} icon={<BadgeCheck className="h-4 w-4"/>} tone="cyan"/>
          <KpiCard label="إسنادات مراجعة" value={String(verifiedReadiness.snapshot.reviewed_attributions)} icon={<ShieldCheck className="h-4 w-4"/>} tone="emerald"/>
          <KpiCard label="مراجعات معلقة" value={String(verifiedReadiness.snapshot.pending_attributions)} icon={<UsersRound className="h-4 w-4"/>} tone="amber"/>
        </div>
        <div className="mt-4 flex flex-wrap gap-2">{verifiedReadiness.reasons.map(reason => <span key={reason} className="rounded-full bg-violet-400/10 px-2.5 py-1 text-[11px] text-violet-100">{readinessReasonLabel(reason)}</span>)}</div>
      </>}
    </section>
    <AlertDialog open={decision !== null} onOpenChange={open => { if (!open) setDecision(null); }}>
      {decision && <AlertDialogContent dir="rtl" className="max-h-[85vh] overflow-y-auto text-right">
        <AlertDialogTitle>{decisionLabels[decision.action]}: {decision.batch.ref}</AlertDialogTitle>
        <AlertDialogDescription>{decision.action === "approve" ? "اعتماد تاريخي فقط. لا ينشئ توصية حية أو صفقة أو ترتيباً عاماً." : decision.action === "reject" ? "يسجل Core رفض الدفعة في سجل التدقيق." : decision.action === "ingest" ? "يدخل Core الأدلة التاريخية فقط؛ لا ينشئ توصيات أو صفقات حية." : "يجلب النظام شموع السوق خلال نافذة مشتقة من وقت المصدر. لا ينشئ توصية حية أو ترتيباً عاماً."}</AlertDialogDescription>
        {decision.action === "approve" && (showPage && reviewBatch ? <div className="space-y-2 text-sm">
          <p>المصدر: {sourceKindLabel(reviewBatch.source_kind)} · الحالة: <StatusPill value={reviewBatch.status}/></p>
          <p>الإجمالي: {reviewBatch.total_records} · مقبول: {reviewBatch.accepted_records} · مرفوض: {reviewBatch.rejected_records}</p>
          <ol className="max-h-56 space-y-2 overflow-auto rounded-lg border p-3">{reviewBatch.contents.map((item, itemIndex) => <li key={item.id} className="break-words border-b pb-2 last:border-0">
            <div>سجل {itemIndex + 1} · <StatusPill value={item.status}/>{reviewBatch.receipt_ids.includes(item.id) ? " · يشمله الاعتماد" : " · لا يشمله الاعتماد"}</div>
            {item.source_message_id != null && <div className="text-xs text-muted-foreground">الرسالة {item.source_message_id} · مراجعة {item.source_message_revision}</div>}
            {item.raw_text !== null ? <p dir="auto" className="whitespace-pre-wrap text-xs">{item.raw_text}</p> : <p className="text-xs text-muted-foreground">لا يوجد نص محفوظ لهذا السجل.</p>}
            {item.content_basis && <p className="text-xs text-muted-foreground">قيم الاستخراج محفوظة في سجل الدفعة وتُراجع من نص الرسالة أعلاه.</p>}
            {item.rejection_reason && <div className="text-xs text-muted-foreground">{historicalIntakeItemReason(item.rejection_reason)}</div>}
          </li>)}</ol>
          {reviewBatch.page_count > 1 && <div className="flex items-center justify-between gap-2"><Button type="button" size="sm" variant="outline" disabled={reviewPage === 0} onClick={() => setReviewPage(p => p - 1)}>السابقة</Button><span>صفحة {reviewPage + 1} من {reviewBatch.page_count}</span><Button type="button" size="sm" variant="outline" disabled={reviewPage + 1 >= reviewBatch.page_count} onClick={() => setReviewPage(p => p + 1)}>التالية</Button></div>}
          {!approveReady && <p role="status">{reviewBatch.can_approve ? "افتح كل صفحات هذه اللقطة قبل الاعتماد." : "لا يوجد نطاق اعتماد يمكن التحقق منه لهذه الدفعة."}</p>}
        </div> : reviewReadInFlight ? <WorkspaceReadState state="loading" message="جارٍ تحميل محتويات الدفعة …" />
          : <WorkspaceReadState state="failure" message="تعذر التحقق من محتويات دفعة قابلة للاعتماد. لم يُرسل أي قرار." onRetry={() => { void decisionDetail.refetch({cancelRefetch: false}); }} />)}
        <AlertDialogFooter><AlertDialogCancel>إلغاء</AlertDialogCancel><AlertDialogAction disabled={decision.action === "approve" && !approveReady} onClick={applyDecision}>تأكيد {decisionLabels[decision.action]}</AlertDialogAction></AlertDialogFooter>
      </AlertDialogContent>}
    </AlertDialog>
  </main></DashboardLayout>;
}

function Rule({ title, detail }: { title: string; detail: string }) { return <div className="rounded-2xl border border-white/8 bg-white/[.025] p-5"><h3 className="font-semibold">{title}</h3><p className="mt-3 text-xs leading-5 text-muted-foreground">{detail}</p></div>; }
