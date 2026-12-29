import { TradeManagement, TradeManagementFeedback, allowedTradeActions, reviewMatches, type ManagementNotice, type ManagementRecord, type ManagementReview, type TradeAction } from "@/components/TradeManagement";
import { TradeCommandReceipt } from "@/components/TradeCommandReceipt";
import { saveTradeCommandAttempt } from "@/lib/trade-command-attempt";
import { shareLiteralIsStorable } from "@/lib/financial-input";
import { useTradeCommandReceipt } from "@/lib/use-trade-command-receipt";
import { RecommendationChart } from "@/components/RecommendationChart";
import { recordedChartPlan, recordedPrice, recordedShare, recordedUtcTimestamp } from "@/lib/recommendation-chart-values";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { closedArchiveReturnHref, closedArchiveSelection, withWorkspaceQuery } from "@/lib/workspace-navigation";
import { usePrivateReadOnline } from "@/lib/private-read-online";
import { hasFreshAnalystAuthorization as hasFreshAuthorization } from "@/lib/analyst-authorization-freshness";
import { ClosedResultFacts } from "@/components/ClosedResultsArchive";
import { CoreReadStamp } from "@/components/TodayBoard";
import { analystClosedScope, closedResultMissing, personalClosedScope } from "@shared/closed-results";
import DashboardLayout from "@/components/DashboardLayout";
import { SectionTitle, StatusPill } from "@/components/finance-ui";
import { qualifiedDisplayRef } from "@/lib/qualified-display-ref";
import { trpc } from "@/lib/trpc";
import { faceMarket, faceSide, faceStatus, ADEN_TIME_LABEL_AR } from "@/lib/face";
import { BellRing, CircleGauge, X } from "lucide-react";
import React, { useEffect, useRef, useState } from "react";
import { skipToken } from "@tanstack/react-query";
import { Link, useLocation, useSearch } from "wouter";
import type { CoreTraderRecommendation } from "../../../server/core-adapter";

export default function Recommendations() {
  const identity = trpc.auth.me.useQuery(undefined, { retry: false, refetchOnWindowFocus: true });
  const search = useSearch();
  const accountId = identity.isError || identity.fetchStatus === "paused" ? undefined : identity.data?.id;
  if (new URLSearchParams(search).has("closedScope")) {
    return <ClosedResultJourney key={`${accountId ?? "unverified"}:${search}`} selection={closedArchiveSelection(search)}
      accountId={accountId} verifying={identity.isFetching} analyst={identity.data?.role === "analyst"}/>;
  }
  return <RecommendationsWorkspace key={accountId ?? "unverified"} accountId={accountId}/>;
}

const closureEventNames: Readonly<Record<string, string>> = {
  ACTIVATED: "تفعيل مسجّل", TRADE_ACTIVATED: "تفعيل مسجّل", CREATED_ACTIVE: "إنشاء في حالة مفعّلة", CREATED_PENDING: "إنشاء بانتظار التفعيل",
  FINAL_CLOSE: "إغلاق نهائي مسجّل", CLOSED: "إغلاق مسجّل", TRADE_CLOSED: "إغلاق مسجّل", MANUAL_CLOSE: "إغلاق يدوي مسجّل",
  SOURCE_CLOSED: "إغلاق مسجّل من المصدر", PARTIAL: "خروج جزئي مسجّل", PARTIAL_EXIT: "خروج جزئي مسجّل",
  MANUAL_PARTIAL_CLOSE: "خروج جزئي يدوي مسجّل", SOURCE_PARTIAL: "خروج جزئي مسجّل من المصدر",
  SL_HIT: "بلوغ الوقف حسب السجل", STOP_LOSS_HIT: "بلوغ الوقف حسب السجل", SL_UPDATED: "تحديث الوقف", TP_UPDATED: "تحديث الأهداف",
  ADMINISTRATIVELY_CLOSED: "إغلاق إداري مسجّل",
};
function closureEventLabel(kind: string) {
  const target = /^TP([1-9][0-9]?)_HIT$/.exec(kind);
  return target ? `بلوغ الهدف ${target[1]} حسب السجل` : (closureEventNames[kind] ?? "حدث مسجّل غير مصنّف هنا");
}

type ClosedJourneyProps = {
  selection:ReturnType<typeof closedArchiveSelection>; accountId?:number; verifying:boolean; analyst:boolean;
};
function ClosedResultJourney(props: ClosedJourneyProps) {
  const online = usePrivateReadOnline();
  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[850px]">
    <h1 className="text-2xl font-semibold">نتائجي المغلقة</h1>
    <p className="mt-1 text-xs text-muted-foreground">{ADEN_TIME_LABEL_AR}</p>
    {online ? <ClosedResultRead {...props}/>
      : <ClosedJourneySheet><WorkspaceReadState state="failure" message="القراءة غير متاحة دون اتصال. لم نعرض نسخة قديمة."/></ClosedJourneySheet>}
  </main></DashboardLayout>;
}

function ClosedResultRead({ selection, accountId, verifying, analyst }: ClosedJourneyProps) {
  // Remount on reconnect. A cached success must not paint before the new read starts.
  const input = !verifying && accountId && selection && (selection.scope === personalClosedScope || analyst)
    ? {...selection, accountId} : skipToken;
  const enabled = input !== skipToken;
  const read = trpc.capitalguard.closedResultEvidence.useQuery(input, {enabled, retry:false, gcTime:0,
    refetchOnMount:"always", refetchOnReconnect:"always", refetchOnWindowFocus:"always"});
  const authorization = read.data?.authorization;
  const frame = read.data?.read;
  const current = hasFreshAuthorization(enabled, read) && selection && authorization?.accountId === accountId
    && authorization && selection.scope === frame?.scope && authorization.scope === frame.scope
    && selection.ref === frame.row.public_ref && authorization.ref === selection.ref ? frame : undefined;
  const denied = read.error?.data?.code === "NOT_FOUND" || read.error?.data?.code === "FORBIDDEN";
  const title = current?.scope === analystClosedScope ? "دليل نتيجة توصية المحلل" : current ? "دليل نتيجة الصفقة الشخصية" : undefined;
  return <ClosedJourneySheet title={title} reference={current?.row.public_ref ?? undefined} selection={current ? selection : null}>
    {read.fetchStatus === "paused" ? <WorkspaceReadState state="failure" message="القراءة غير متاحة دون اتصال. لم نعرض نسخة قديمة."/>
      : verifying || (enabled && read.isFetching) ? <WorkspaceReadState state="loading" message="جارٍ التحقق من الحساب ودليل السجل…"/>
      : !enabled || denied ? <WorkspaceReadState state="failure" message={closedResultMissing}/>
      : !current ? <WorkspaceReadState state="failure" message="تعذرت قراءة دليل النتيجة. لم نعرض بيانات بديلة."
          onRetry={() => { void read.refetch({cancelRefetch:false}); }}/>
      : <>
        <CoreReadStamp source="سجل الإغلاق" time={current.as_of}/>
        <section aria-label="النتيجة المسجلة" className="space-y-2 rounded-xl border border-white/10 p-3">
          <ClosedResultFacts row={current.row}/>
          <p className="text-xs text-muted-foreground">عائد سعري، لا عائد رأس مال. هذه قراءة فقط، ولا تعني أمر تداول أو إثبات تنفيذ لدى وسيط.</p>
        </section>
        <section aria-label="أحداث السجل" className="space-y-2">
          <h3 className="font-semibold">الأحداث المسجّلة</h3>
          {current.events.length ? <ol className="space-y-1 text-sm">{current.events.map((event, index) => {
            const time = recordedUtcTimestamp(event.event_timestamp);
            return <li key={index} className="flex flex-wrap justify-between gap-1 rounded-lg bg-white/[.035] p-2">
              <span>{closureEventLabel(event.event_type)}</span>{time ? <time dateTime={event.event_timestamp ?? undefined}><bdi dir="ltr">{time}</bdi></time> : <span>وقت الحدث غير متاح</span>}
            </li>;
          })}</ol> : <p className="text-sm text-muted-foreground">لا توجد أحداث مسجّلة متاحة لهذا الصف.</p>}
          {current.has_more_events ? <p className="text-xs text-muted-foreground">تظهر أحدث 40 حدثًا فقط.</p> : null}
        </section>
      </>}
  </ClosedJourneySheet>;
}

function ClosedJourneySheet({ title = "دليل النتيجة المغلقة", reference, selection = null, children }: {
  title?:string; reference?:string; selection?:ClosedJourneyProps["selection"]; children:React.ReactNode;
}) {
  const [, navigate] = useLocation();
  const returnHref = closedArchiveReturnHref(selection);
  return <TradeDetailSheet title={title} reference={reference} onClose={() => navigate(returnHref)}>
    <div className="space-y-4 pt-4">{children}
      <Link className="inline-flex min-h-11 items-center rounded-lg border border-cyan-300/35 px-3 text-sm text-cyan-100" href={returnHref}>
        {selection ? "العودة إلى نفس الصف في الأرشيف" : "العودة إلى أرشيف نتائجي"}
      </Link>
    </div>
  </TradeDetailSheet>;
}

function RecommendationsWorkspace({ accountId }: { accountId: number | undefined }) {
  const query = trpc.capitalguard.recommendations.useQuery(undefined, { refetchOnWindowFocus: true });
  const [location, navigate] = useLocation();
  const search = useSearch();
  const refs = new URLSearchParams(search).getAll("ref");
  const selectedRef = refs.length === 1 && refs[0].trim() && refs[0].trim().length <= 80 ? refs[0].trim() : null;
  const [searchText, setSearchText] = useState("");
  const [sort, setSort] = useState("core");
  const [statusFilter, setStatusFilter] = useState("ALL");
  const [review, setReview] = useState<ManagementReview | null>(null);
  const [notice, setNotice] = useState<ManagementNotice | null>(null);
  const [partialClosePercent, setPartialClosePercent] = useState("");
  const [pendingEntryValue, setPendingEntryValue] = useState("");
  const sending = useRef<string | null>(null);
  const detailQuery = trpc.capitalguard.recommendationDetail.useQuery({ publicRef: selectedRef ?? "pending" }, { enabled: Boolean(selectedRef), refetchOnWindowFocus: true });

  const outcomeRead = trpc.capitalguard.trader.userTradeCommandOutcome.useMutation({ retry: false });
  const recovery = useTradeCommandReceipt(accountId, selectedRef, outcomeRead.mutateAsync, sending.current !== null);
  const recoveryState = recovery.state;
  const resolvedAttempt = recoveryState.phase === "attempt" && (recoveryState.result?.state === "CONFIRMED" || recoveryState.result?.state === "REFUSED");
  const managementHeld = !accountId || (recoveryState.phase !== "clear" && !resolvedAttempt);

  const reportReceipt = async (receipt: Omit<ManagementNotice, "kind">) => {
    setNotice({ ...receipt, kind: "receipt" });
    setReview(current => current?.record.public_ref === receipt.ref ? null : current);
    // A failed follow-up read must not erase a confirmed command receipt.
    try { await Promise.allSettled([query.refetch(), detailQuery.refetch()]); }
    finally { sending.current = null; recovery.recheck(); }
  };
  const reportFailure = (error: {message: string}, input: {publicRef: string; idempotencyKey: string}) => {
    const denied = error.message === "CAPITALGUARD_CORE_API_409:OWNED_TRADE_ATTEMPT_REFUSED";
    setNotice({ ref: input.publicRef, kind: denied ? "refused" : "uncertain", message: denied
      ? "سُجّل رفض الطلب دون تطبيق تغيير."
      : "لم يصل إيصال مؤكد . لا يمكن الجزم بتنفيذ الطلب؛ تحقق من إيصال المحاولة دون إعادة إرسالها." });
    setReview(current => current?.key === input.idempotencyKey ? null : current);
    sending.current = null;
    recovery.recheck();
  };
  const replayLabel = (replayed: boolean) => replayed ? " (إعادة آمنة)" : "";
  const closeMutation = trpc.capitalguard.trader.closeUserTrade.useMutation({
    onSuccess: (result, input) => result.status === "CLOSED" ? reportReceipt({ ref: result.public_ref, terminalStatus: "CLOSED",
      message: `تم إغلاق ${result.public_ref} بسعر السوق الموثق ${result.close_price}${replayLabel(result.replayed)}.` })
      : reportFailure({message: "لم يتأكد الإغلاق"}, input),
    onError: reportFailure,
  });
  const cancelMutation = trpc.capitalguard.trader.cancelPendingUserTrade.useMutation({
    onSuccess: (result) => reportReceipt({ref: result.public_ref, terminalStatus: "CANCELLED",
      message: `تم إلغاء التتبع المعلق لـ ${result.public_ref}. لم يُسجل سعر خروج أو ربح/خسارة${replayLabel(result.replayed)}.`}),
    onError: reportFailure,
  });
  const partialCloseMutation = trpc.capitalguard.trader.partialCloseUserTrade.useMutation({
    onSuccess: (result) => { setPartialClosePercent(""); return reportReceipt({ref: result.public_ref,
      message: `تم إغلاق ${result.closed_percent}% من ${result.public_ref} بسعر السوق الموثق ${result.partial_close_price}. المتبقي ${result.remaining_open_size_percent}%${replayLabel(result.replayed)}.`}); },
    onError: reportFailure,
  });
  const breakevenMutation = trpc.capitalguard.trader.moveUserTradeStopToBreakeven.useMutation({
    onSuccess: (result) => reportReceipt({ref: result.public_ref,
      message: `تم تحريك وقف ${result.public_ref} إلى التعادل عند سعر الدخول ${result.stop_loss}${replayLabel(result.replayed)}.`}),
    onError: reportFailure,
  });
  const entryUpdateMutation = trpc.capitalguard.trader.updatePendingUserTradeEntry.useMutation({
    onSuccess: (result) => { setPendingEntryValue(""); return reportReceipt({ref: result.public_ref,
      message: `تم تحديث دخول ${result.public_ref} إلى ${result.entry}${replayLabel(result.replayed)}. السجل لا يزال غير مفعّل وفق الإيصال.`}); },
    onError: reportFailure,
  });
  const managementPending = closeMutation.isPending || cancelMutation.isPending || partialCloseMutation.isPending
    || breakevenMutation.isPending || entryUpdateMutation.isPending;
  const selectRecommendation = (publicRef: string) => {
    navigate(withWorkspaceQuery(location, search, window.location.hash, { ref: publicRef || null }));
  };
  useEffect(() => {
    setPartialClosePercent(""); setPendingEntryValue("");
    setReview(null);
  }, [selectedRef]);
  const requestManagement = (action: TradeAction, item: ManagementRecord, readTime: string) => {
    if (managementHeld || sending.current || managementPending || detailQuery.isFetching || !allowedTradeActions(item.status).includes(action)) return;
    const reject = (message: string) => { setReview(null); setNotice({ref: item.public_ref, kind: "input", message}); };
    let value: number | null = null;
    const remaining = recordedShare(item.open_size_percent);
    if (item.status === "ACTIVATED" && remaining === null) { reject("الحجم المتبقي غير متاح. حدّث السجل قبل طلب الإجراء."); return; }
    if (action === "partial") {
      value = Number(partialClosePercent);
      if (!Number.isFinite(value) || value <= 0 || value >= Number(remaining)) {
        reject(`أدخل نسبة موجبة أقل من المتبقي (${remaining}%). الإغلاق الكامل له إجراء منفصل.`); return;
      }
      if (!shareLiteralIsStorable(partialClosePercent)) { reject("استخدم منزلتين عشريتين على الأكثر لنسبة الإغلاق الجزئي."); return; }
    }
    if (action === "entry") {
      value = Number(pendingEntryValue);
      if (!Number.isFinite(value) || value <= 0) { reject("أدخل سعر دخول موجباً قبل طلب التعديل."); return; }
      if (value >= 1e12 || Number(value.toFixed(8)) !== value) { reject("استخدم سعر دخول قابلًا للحفظ، بثماني منازل عشرية على الأكثر."); return; }
      if (recordedPrice(item.entry) === null) { reject("سعر الدخول المسجّل غير متاح. أعد قراءة السجل قبل طلب التعديل."); return; }
      if (value === item.entry) { reject("أدخل سعراً مختلفاً عن قيمة الدخول الحالية قبل طلب التعديل."); return; }
    }
    if (action === "breakeven" && (recordedPrice(item.entry) === null || recordedPrice(item.stop_loss) === null)) {
      reject("سعر الدخول أو الوقف المسجّل غير متاح. أعد قراءة السجل قبل طلب التعادل."); return;
    }
    setNotice(null);
    setReview({action, record: {...item}, readTime, value, ...(action === "partial" ? {literal: partialClosePercent.trim()} : {}), key: globalThis.crypto.randomUUID()});
  };
  const confirmManagement = (item: ManagementRecord) => {
    if (!review || review.record.public_ref !== item.public_ref || item.public_ref !== selectedRef || sending.current || managementPending || detailQuery.isFetching || !allowedTradeActions(item.status).includes(review.action)) return;
    if (!accountId || managementHeld || !reviewMatches(item, review)) return;
    const input = {publicRef: review.record.public_ref, idempotencyKey: review.key};
    const replaceKey = resolvedAttempt && recoveryState.phase === "attempt" ? recoveryState.attempt.idempotencyKey : null;
    try {
      if (!saveTradeCommandAttempt(window.sessionStorage, accountId, { ...input, action: review.action, ...(review.value === null ? {} : { reviewValue: review.value }) }, replaceKey)) {
        setNotice({ref: item.public_ref, kind: "input", message: "تغيّر مرجع المحاولة في هذه الصفحة. لم يُرسل الأمر؛ تحقق من الإيصال قبل طلب آخر."});
        recovery.recheck();
        return;
      }
    } catch {
      setNotice({ref: item.public_ref, kind: "input", message: "تعذر حفظ مرجع المحاولة في هذه الصفحة. لم يُرسل الأمر."});
      return;
    }
    sending.current = review.key;
    setNotice(null);
    switch (review.action) {
      case "partial": partialCloseMutation.mutate({...input, closePercent: review.literal ?? String(review.value!)}); break;
      case "breakeven": breakevenMutation.mutate(input); break;
      case "close": closeMutation.mutate(input); break;
      case "entry": entryUpdateMutation.mutate({...input, entry: review.value!}); break;
      case "cancel": cancelMutation.mutate(input); break;
    }
  };
  const managementHeading = useRef<HTMLHeadingElement>(null);
  const data = query.isError || query.fetchStatus === "paused" ? undefined : query.data;
  const rows = data?.items ?? [];
  const statusCounts = rows.reduce<Record<string, number>>((counts, row) => ({ ...counts, [row.status]: (counts[row.status] ?? 0) + 1 }), {});
  const needle = searchText.trim().toUpperCase();
  const visibleRows = rows.filter(row => (statusFilter === "ALL" || row.status === statusFilter) &&
    (!needle || [row.asset, row.public_ref, row.display_ref].some(value => typeof value === "string" && value.toUpperCase().includes(needle))));
  if (sort === "asset") visibleRows.sort((a, b) => a.asset.localeCompare(b.asset) || (a.public_ref ?? "").localeCompare(b.public_ref ?? ""));
  if (sort === "status") visibleRows.sort((a, b) => a.status.localeCompare(b.status) || (a.public_ref ?? "").localeCompare(b.public_ref ?? ""));

  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[1380px]">
    <div id="recommendations" className="mb-8 flex flex-col justify-between gap-4 lg:flex-row lg:items-end"><div><p className="mb-2 text-xs font-semibold uppercase tracking-[.2em] text-cyan-300">متابعة المراكز</p><h1 className="text-3xl font-semibold">التوصيات المتتبعة</h1><p className="mt-2 text-sm text-muted-foreground">راجع الحالة ومستويات القرار. اختر «فتح التحليل» للاطّلاع على الرسم والأحداث والحجم المتبقي وإدارة السجل.</p></div><div className="flex gap-3 text-xs text-muted-foreground"><span className="inline-flex items-center gap-1"><BellRing className="h-4 w-4 text-cyan-300" />تنبيهات مرئية آمنة</span><span className="inline-flex items-center gap-1"><CircleGauge className="h-4 w-4 text-violet-300" />لا تنفيذ تلقائي</span></div></div>
    <SectionTitle title="سجل الحساب" action={data ? <div className="flex flex-wrap items-center gap-2 text-xs text-cyan-200">
      <span>{query.isFetching ? "جارٍ تحديث القراءة. المعروض من القراءة السابقة." : "وقت القراءة:"} <bdi dir="ltr">{formatReadTime(data.as_of)}</bdi></span>
      <button type="button" disabled={query.isFetching} onClick={() => { void query.refetch({ cancelRefetch: false }); }} className="min-h-10 rounded-lg border border-cyan-300/25 px-3 hover:bg-cyan-300/10 disabled:opacity-60">تحديث القائمة</button>
    </div> : undefined} />
    {!query.isLoading && !query.isError && data ? <section className="mt-5 rounded-3xl border border-white/8 bg-card/70 p-4"><div className="grid gap-3 sm:grid-cols-4"><Summary label="السجلات المعروضة هنا" value={rows.length} tone="cyan"/><Summary label="بانتظار التفعيل" value={(statusCounts.PENDING_ACTIVATION ?? 0) + (statusCounts.WATCHLIST ?? 0)} tone="amber"/><Summary label="مفعلة" value={statusCounts.ACTIVATED ?? 0} tone="emerald"/><Summary label="مغلقة/ملغاة" value={(statusCounts.CLOSED ?? 0) + (statusCounts.CANCELLED ?? 0)} tone="violet"/></div><p className="mt-3 text-xs leading-6 text-muted-foreground">يقتصر العدّ والبحث والتصفية على أحدث السجلات المعروضة هنا. قد توجد سجلات أقدم غير معروضة.</p><div className="mt-4 flex flex-wrap gap-2" role="tablist" aria-label="تصفية التوصيات"><FilterButton active={statusFilter === "ALL"} onClick={() => setStatusFilter("ALL")}>الكل</FilterButton><FilterButton active={statusFilter === "WATCHLIST"} onClick={() => setStatusFilter("WATCHLIST")}>قيد المتابعة</FilterButton><FilterButton active={statusFilter === "PENDING_ACTIVATION"} onClick={() => setStatusFilter("PENDING_ACTIVATION")}>بانتظار التفعيل</FilterButton><FilterButton active={statusFilter === "ACTIVATED"} onClick={() => setStatusFilter("ACTIVATED")}>مفعلة</FilterButton><FilterButton active={statusFilter === "CLOSED"} onClick={() => setStatusFilter("CLOSED")}>مغلقة</FilterButton><FilterButton active={statusFilter === "CANCELLED"} onClick={() => setStatusFilter("CANCELLED")}>ملغاة</FilterButton></div></section> : null}
    <div className="mt-4 flex flex-wrap gap-3 text-sm"><label className="flex items-center gap-2">بحث <input className="rounded-lg border border-white/15 bg-card px-3 py-2" value={searchText} onChange={e => setSearchText(e.target.value)} placeholder="الرمز أو المرجع" /></label><label className="flex items-center gap-2">ترتيب <select className="rounded-lg border border-white/15 bg-card px-3 py-2" value={sort} onChange={e => setSort(e.target.value)}><option value="core">الترتيب الأصلي</option><option value="asset">حسب الرمز</option><option value="status">حسب الحالة</option></select></label></div>
    {query.isLoading ? <WorkspaceReadState state="loading" className="mt-5" message="جارٍ تحميل توصياتك…" /> : null}
    {!query.isLoading && (query.isError || !data) ? <WorkspaceReadState state="failure" className="mt-5" message="تعذر تحميل توصياتك. أعد القراءة للمحاولة مرة أخرى." onRetry={() => { void query.refetch(); }} /> : null}
    {!query.isLoading && !query.isError && data && rows.length === 0 ? <WorkspaceReadState state="empty" className="mt-5" message="لا توجد سجلات متتبعة في هذه القراءة." /> : null}
    {!query.isLoading && !query.isError && rows.length > 0 && visibleRows.length === 0 ? <WorkspaceReadState state="empty" className="mt-5" message="لا توجد سجلات معروضة هنا تطابق البحث أو التصفية." /> : null}
    {!query.isLoading && !query.isError && visibleRows.length > 0 ? <div className="mt-5 grid gap-4 md:grid-cols-2">{visibleRows.map(row => {
      const side = typeof row.side === "string" ? row.side.trim().toUpperCase() : "";
      const direction = side === "LONG" || side === "SHORT" ? faceSide(side) : "اتجاه غير معروف";
      const source = sourceDisplay(row);
      const market = row.market === "Spot" || row.market === "Futures" ? faceMarket(row.market) : "السوق غير متاح";
      const targets = recordedChartPlan({ ...row, timeline: [] }).levels.filter(level => level.kind === "target");
      return <article key={row.public_ref ?? `row-${row.id}`} className="min-w-0 rounded-3xl border border-white/8 bg-card/70 p-4 sm:p-5">
        <div className="flex flex-wrap items-start justify-between gap-2"><h2 className="min-w-0 break-all text-2xl font-semibold"><bdi>{row.asset}</bdi></h2><StatusPill value={row.status} label={faceStatus(row.status, typeof row.open_size_percent === "number" ? row.open_size_percent : null)} showTechnicalTitle={false}/></div>
        <p className={side === "LONG" ? "mt-2 text-sm text-emerald-300" : side === "SHORT" ? "mt-2 text-sm text-rose-300" : "mt-2 text-sm text-muted-foreground"}>{direction} · {source.label}</p>
        <p className="mt-1 text-xs text-muted-foreground">{market}</p>
        <div className="mt-3 grid grid-cols-2 gap-2"><Cell label="Entry" value={displayPrice(row.entry)} /><Cell label="Stop Loss" value={displayPrice(row.stop_loss)} /></div>
        <section className="mt-3 rounded-xl border border-white/10 px-3 py-2 text-sm" aria-label="أهداف التوصية وحصصها">
          <h3 className="font-medium">{targets.length ? `الأهداف المسجلة: ${targets.length}` : "لا أهداف مسجلة"}</h3>
          {targets.length ? <ol className="mt-1 grid gap-1" aria-label="الأهداف بالترتيب المسجّل">{targets.map(level =>
            <li key={level.number} className="grid grid-cols-[auto_minmax(0,1fr)_minmax(0,1.25fr)] items-baseline gap-2 border-t border-white/8 py-1 text-xs">
              <span>TP{level.number}</span><bdi dir="ltr" className="break-all font-mono text-emerald-200">{level.price ?? <span dir="rtl">السعر غير متاح</span>}</bdi>
              <span className="text-slate-300">Close {level.share_pct === null ? "غير متاحة" : <bdi dir="ltr" className="break-all">{level.share_pct}%</bdi>}</span>
            </li>)}</ol> : null}
        </section>
        {qualifiedDisplayRef(row.public_ref) ? <button type="button" onClick={() => selectRecommendation(qualifiedDisplayRef(row.public_ref)!)} className="mt-3 min-h-11 rounded-xl border border-cyan-300/35 bg-cyan-300/10 px-4 text-sm font-semibold text-cyan-100 transition hover:bg-cyan-300/20 focus-visible:outline-2 focus-visible:outline-cyan-300">فتح التحليل</button> : <p className="mt-3 text-xs text-muted-foreground">المرجع: غير متاح · فتح التحليل غير متاح دون مرجع مؤهل.</p>}
      </article>;
    })}</div> : null}
    {selectedRef ? detailSheet(selectedRef) : null}
  </main></DashboardLayout>;

  function detailSheet(ref: string) {
    const response = detailQuery.isError || detailQuery.fetchStatus === "paused" ? undefined : detailQuery.data;
    const detail = response && "item" in response && response.item.public_ref === ref ? response : null;
    const failed = detailQuery.isError || !detail;
    const onClose = () => selectRecommendation("");
    const matchingNotice = notice?.ref === ref ? notice : null;
    const liveReceipt = matchingNotice?.kind === "receipt" ? matchingNotice : null;
    const recordedPanel = recoveryState.phase === "attempt" && (!liveReceipt || recoveryState.result?.state === "CONFIRMED") ? <TradeCommandReceipt attempt={recoveryState.attempt}
      result={recoveryState.result} error={recoveryState.error} checking={!recoveryState.result && !recoveryState.error}
      onRecheck={recovery.recheck}/> : recoveryState.phase === "blocked-storage" ? <p role="alert" className="mt-3 text-amber-100">تعذر التحقق من مرجع المحاولة لهذه الصفحة. لم يُرسل أمر آخر.</p> : null;
    const previousCommandResult = recordedPanel ?? (matchingNotice && matchingNotice.kind !== "input" ? <div className="mt-3"><TradeManagementFeedback notice={matchingNotice}/></div> : null);
    if (detailQuery.isLoading || (failed && detailQuery.isFetching)) {
      return <TradeDetailSheet key={ref} reference={ref} onClose={onClose}>
        {previousCommandResult}
        <WorkspaceReadState className="mt-4" state="loading" message="جارٍ تحميل تفاصيل السجل المطلوب…" />
      </TradeDetailSheet>;
    }
    if (detailQuery.isError || !detail) {
      return <TradeDetailSheet key={ref} reference={ref} onClose={onClose}>
        {previousCommandResult}
        <WorkspaceReadState className="mt-4" state="failure" message="تعذر فتح هذه التوصية." onRetry={() => { void detailQuery.refetch({ cancelRefetch: false }); }} />
      </TradeDetailSheet>;
    }
    const item = detail.item;
    const matchingReview = review?.record.public_ref === ref ? review : null;
    const changed = matchingReview !== null && !reviewMatches({...item, public_ref: ref}, matchingReview);
    const timeline = Array.isArray(item.timeline) ? item.timeline.filter(event => typeof event?.event_type === "string" && event.event_type.trim().length > 0) : null;
    const chart = item.chart && Array.isArray(item.chart.levels) && Array.isArray(item.chart.events) ? item.chart : null;
    return <TradeDetailSheet key={ref} reference={ref} onClose={onClose}>
      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        <p>{detailQuery.isFetching ? "جارٍ تحديث السجل. المعروض من القراءة السابقة." : "وقت قراءة السجل :"} <bdi dir="ltr">{formatReadTime(detail.as_of)}</bdi></p>
        <div className="flex flex-wrap gap-2"><button type="button" disabled={detailQuery.isFetching || managementPending} onClick={() => { void detailQuery.refetch({ cancelRefetch: false }); }} className="min-h-10 rounded-lg border border-white/15 px-3 text-cyan-100 hover:bg-cyan-300/10 disabled:opacity-60">تحديث السجل</button>
          <button type="button" onClick={() => { managementHeading.current?.focus({preventScroll:true}); managementHeading.current?.scrollIntoView?.({block:"start"}); }} className="min-h-10 rounded-lg border border-cyan-300/30 px-3 text-cyan-100 hover:bg-cyan-300/10">انتقل إلى إدارة التوصية</button></div>
      </div>
      <RecommendationChart key={ref} asset={item.asset} market={item.market}
        plan={chart ?? recordedChartPlan({ ...item, timeline: timeline ?? [] })} allowMarket={chart !== null}
        trade={{ stateLabel: faceStatus(item.status, typeof item.open_size_percent === "number" ? item.open_size_percent : null), remainingLabel: tradeRemainingLabel(item),
          protectionLabel: protectionLabel(item.protection), source: sourceDisplay(item), timeline, recordedResult: item.recorded_result }} />
      <TradeManagement item={{...item, public_ref: ref}} stateLabel={faceStatus(item.status, typeof item.open_size_percent === "number" ? item.open_size_percent : null)} readTime={formatReadTime(detail.as_of)} pending={managementPending}
        refreshing={detailQuery.isFetching} review={matchingReview} reviewStateLabel={matchingReview ? faceStatus(matchingReview.record.status) : ""}
        headingRef={managementHeading} notice={matchingNotice?.kind === "input" || !recordedPanel ? matchingNotice : null} receipt={recordedPanel} held={managementHeld} changed={changed} partialPercent={partialClosePercent} entry={pendingEntryValue}
        setPartialPercent={value => { setPartialClosePercent(value); if (matchingReview?.action === "partial") setReview(null); }}
        setEntry={value => { setPendingEntryValue(value); if (matchingReview?.action === "entry") setReview(null); }}
        onRequest={action => requestManagement(action, {...item, public_ref: ref}, formatReadTime(detail.as_of))} onConfirm={() => confirmManagement({...item, public_ref: ref})} onBack={() => setReview(null)}/>
    </TradeDetailSheet>;
  }
}

function TradeDetailSheet({ reference, title = "تفاصيل الصفقة والمتابعة", onClose, children }: { reference?: string; title?:string; onClose: () => void; children: React.ReactNode }) {
  return <section className="fixed inset-x-4 bottom-4 z-50 mx-auto max-h-[calc(100dvh-2rem)] max-w-3xl overflow-y-auto overscroll-contain scroll-pt-20 rounded-3xl border border-cyan-300/20 bg-slate-950/95 shadow-2xl backdrop-blur" aria-labelledby="trade-details-title" aria-live="polite">
    <header className="sticky top-0 z-10 flex items-start justify-between gap-2 border-b border-white/10 bg-slate-950 px-4 py-3 sm:px-5">
      <div className="min-w-0">{reference ? <bdi className="block break-all font-mono text-xs text-cyan-300">{reference}</bdi> : null}<h2 id="trade-details-title" className="mt-1 text-lg font-semibold">{title}</h2></div>
      <button type="button" onClick={onClose} aria-label="إغلاق التفاصيل" className="grid size-11 shrink-0 place-items-center rounded-lg text-muted-foreground hover:bg-white/10 focus-visible:outline-2 focus-visible:outline-cyan-300"><X className="size-4" aria-hidden="true" /></button>
    </header>
    <div className="px-4 pb-4 sm:px-5 sm:pb-5">{children}</div>
  </section>;
}

function Summary({ label, value, tone }: { label: string; value: number; tone: "cyan" | "amber" | "emerald" | "violet" }) { const colors = { cyan: "text-cyan-200", amber: "text-amber-200", emerald: "text-emerald-200", violet: "text-violet-200" }; return <div className="rounded-2xl border border-white/8 bg-white/[.025] p-3"><p className="text-xs text-muted-foreground">{label}</p><p className={`mt-1 text-2xl font-semibold ${colors[tone]}`}>{value}</p></div>; }
function FilterButton({ active, onClick, children }: { active: boolean; onClick: () => void; children: React.ReactNode }) { return <button type="button" role="tab" aria-selected={active} onClick={onClick} className={`rounded-xl border px-3 py-2 text-xs transition ${active ? "border-cyan-300/40 bg-cyan-300/10 text-cyan-100" : "border-white/10 text-muted-foreground hover:border-white/20"}`}>{children}</button>; }
function Cell({ label, value }: { label: string; value: string }) { return <div className="rounded-xl bg-white/[.04] p-3"><p className="text-[10px] text-muted-foreground">{label}</p><p className="mt-1 break-all text-sm font-medium tabular-nums"><bdi>{value}</bdi></p></div>; }

function sourceDisplay(row: Pick<CoreTraderRecommendation, "source_type" | "source">) {
  const ref = qualifiedDisplayRef(row.source?.public_ref) ?? "";
  switch (row.source_type) {
    case "TRACKED_RECOMMENDATION": return { label: "توصية متتبعة", ref };
    case "DIRECT_INPUT":
    case "TRADER_LOG": return { label: "سجل متداول مباشر", ref };
    case "FORWARD": return { label: "من رسالة معاد توجيهها", ref };
    case "CONTINUUM_HANDOFF": return { label: "من متابعة تاريخية", ref };
    default: return { label: row.source?.entity_type === "RECOMMENDATION" ? "توصية متتبعة" : "المصدر غير معروف", ref };
  }
}

function displayPrice(value: number) {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? String(value) : "غير متاح";
}

function tradeRemainingLabel(row: Pick<CoreTraderRecommendation, "open_size_percent" | "status">) {
  if (["WATCHLIST", "PENDING_ACTIVATION", "CANCELLED"].includes(row.status)) return "لا مركز مفتوح";
  if (row.status !== "ACTIVATED" && row.status !== "CLOSED") return "غير متاح";
  const remaining = recordedShare(row.open_size_percent);
  return remaining === null ? "غير متاح" : `${remaining}%`;
}

function protectionLabel(protection: { mode: string; active: boolean } | undefined) {
  if (!protection || typeof protection.active !== "boolean") return "غير متاحة";
  if (!protection.active) return "غير مفعّلة";
  switch (protection.mode) {
    case "FIXED": return "وقف حماية ثابت";
    case "TRAILING": return "وقف متحرك";
    case "BREAK_EVEN": return "حماية بالتعادل";
    case "TIME_BASED": return "حماية بمهلة زمنية";
    default: return "نوع الحماية غير متاح";
  }
}

function formatReadTime(value: string | null | undefined) {
  return recordedUtcTimestamp(value) ?? "غير متاح";
}
