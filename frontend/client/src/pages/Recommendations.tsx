import { TradeManagement, TradeManagementFeedback, allowedTradeActions, reviewMatches, type ManagementNotice, type ManagementRecord, type ManagementReview, type TradeAction } from "@/components/TradeManagement";
import { RecommendationChart, TradeResultLimit } from "@/components/RecommendationChart";
import { recordedChartPlan, recordedPrice, recordedShare, recordedUtcTimestamp } from "@/lib/recommendation-chart-values";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { withWorkspaceQuery } from "@/lib/workspace-navigation";
import DashboardLayout from "@/components/DashboardLayout";
import { SectionTitle, StatusPill } from "@/components/finance-ui";
import { trpc } from "@/lib/trpc";
import { localizedUserTradeEventLabel } from "@/lib/user-trade-event-copy";
import { BellRing, CircleGauge, ListTree, X } from "lucide-react";
import React, { useEffect, useRef, useState } from "react";
import { useLocation, useSearch } from "wouter";
import type { CoreTraderRecommendation } from "../../../server/core-adapter";

export default function Recommendations() {
  const query = trpc.capitalguard.recommendations.useQuery();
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
  const detailQuery = trpc.capitalguard.recommendationDetail.useQuery({ publicRef: selectedRef ?? "pending" }, { enabled: Boolean(selectedRef) });

  const reportReceipt = async (receipt: Omit<ManagementNotice, "kind">) => {
    setNotice({ ...receipt, kind: "receipt" });
    setReview(current => current?.record.public_ref === receipt.ref ? null : current);
    // A failed follow-up read must not erase a confirmed command receipt.
    try { await Promise.allSettled([query.refetch(), detailQuery.refetch()]); }
    finally { sending.current = null; }
  };
  const reportFailure = (error: {message: string}, input: {publicRef: string; idempotencyKey: string}) => {
    const denied = /^CAPITALGUARD_CORE_API_(?:400|401|403|404|409|422)(?::|$)/.test(error.message);
    const previouslyUncertain = notice?.ref === input.publicRef && notice.kind === "uncertain";
    const refused = denied && !previouslyUncertain;
    setNotice({ ref: input.publicRef, kind: refused ? "refused" : "uncertain", message: refused
      ? "رفض Core الطلب. حدّث السجل وراجع الحالة والحجم والصلاحيات قبل طلب مراجعة جديدة."
      : denied ? "رفض Core إعادة إرسال الطلب؛ نتيجة المحاولة السابقة غير مؤكدة. حدّث السجل ولا ترسل طلباً بديلاً."
      : "لم يصل إيصال مؤكد من Core. لا يمكن الجزم بتنفيذ الطلب؛ حدّث السجل أو أعد المحاولة بنفس الطلب، ولا تنشئ طلباً بديلاً." });
    if (refused) setReview(current => current?.key === input.idempotencyKey ? null : current);
    sending.current = null;
  };
  const replayLabel = (replayed: boolean) => replayed ? " (إعادة آمنة)" : "";
  const closeMutation = trpc.capitalguard.trader.closeUserTrade.useMutation({
    onSuccess: (result, input) => result.status === "CLOSED" ? reportReceipt({ ref: result.public_ref, terminalStatus: "CLOSED",
      message: `تم إغلاق ${result.public_ref} بسعر Core ${result.close_price}${replayLabel(result.replayed)}.` })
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
      message: `تم إغلاق ${result.closed_percent}% من ${result.public_ref} بسعر Core ${result.partial_close_price}. المتبقي ${result.remaining_open_size_percent}%${replayLabel(result.replayed)}.`}); },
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
    // Retain an uncertain request if the same detail is closed and reopened.
    setReview(current => current && (sending.current === current.key || (notice?.ref === current.record.public_ref && notice.kind === "uncertain")) ? current : null);
  }, [selectedRef]);
  const requestManagement = (action: TradeAction, item: ManagementRecord, readTime: string) => {
    if (sending.current || managementPending || detailQuery.isFetching || !allowedTradeActions(item.status).includes(action)) return;
    if (notice?.ref === item.public_ref && notice.kind === "uncertain") return;
    const reject = (message: string) => { setReview(null); setNotice({ref: item.public_ref, kind: "input", message}); };
    let value: number | null = null;
    const remaining = recordedShare(item.open_size_percent);
    if (item.status === "ACTIVATED" && remaining === null) { reject("الحجم المتبقي غير متاح. حدّث السجل قبل طلب الإجراء."); return; }
    if (action === "partial") {
      value = Number(partialClosePercent);
      if (!Number.isFinite(value) || value <= 0 || value >= Number(remaining)) {
        reject(`أدخل نسبة موجبة أقل من المتبقي (${remaining}%). الإغلاق الكامل له إجراء منفصل.`); return;
      }
    }
    if (action === "entry") {
      value = Number(pendingEntryValue);
      if (!Number.isFinite(value) || value <= 0) { reject("أدخل سعر دخول موجباً قبل طلب التعديل."); return; }
      if (recordedPrice(item.entry) === null) { reject("سعر الدخول المسجّل غير متاح. أعد قراءة السجل قبل طلب التعديل."); return; }
      if (value === item.entry) { reject("أدخل سعراً مختلفاً عن قيمة الدخول الحالية قبل طلب التعديل."); return; }
    }
    if (action === "breakeven" && (recordedPrice(item.entry) === null || recordedPrice(item.stop_loss) === null)) {
      reject("سعر الدخول أو الوقف المسجّل غير متاح. أعد قراءة السجل قبل طلب التعادل."); return;
    }
    setNotice(null);
    setReview({action, record: {...item}, readTime, value, key: globalThis.crypto.randomUUID()});
  };
  const confirmManagement = (item: ManagementRecord) => {
    if (!review || review.record.public_ref !== item.public_ref || item.public_ref !== selectedRef || sending.current || managementPending || detailQuery.isFetching || !allowedTradeActions(item.status).includes(review.action)) return;
    const retry = notice?.ref === item.public_ref && notice.kind === "uncertain";
    if (!retry && !reviewMatches(item, review)) return;
    const input = {publicRef: review.record.public_ref, idempotencyKey: review.key};
    sending.current = review.key;
    switch (review.action) {
      case "partial": partialCloseMutation.mutate({...input, closePercent: review.value!}); break;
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
    (!needle || [row.asset, row.public_ref, row.display_ref].some(value => value.toUpperCase().includes(needle))));
  if (sort === "asset") visibleRows.sort((a, b) => a.asset.localeCompare(b.asset) || a.public_ref.localeCompare(b.public_ref));
  if (sort === "status") visibleRows.sort((a, b) => a.status.localeCompare(b.status) || a.public_ref.localeCompare(b.public_ref));

  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[1380px]">
    <div id="recommendations" className="mb-8 flex flex-col justify-between gap-4 lg:flex-row lg:items-end"><div><p className="mb-2 text-xs font-semibold uppercase tracking-[.2em] text-cyan-300">متابعة المراكز</p><h1 className="text-3xl font-semibold">التوصيات المتتبعة</h1><p className="mt-2 text-sm text-muted-foreground">راجع الحالة والمرحلة وآخر حجم مسجّل لكل توصية. افتح التفاصيل لمتابعة الرسم والأحداث وإدارة السجل.</p></div><div className="flex gap-3 text-xs text-muted-foreground"><span className="inline-flex items-center gap-1"><BellRing className="h-4 w-4 text-cyan-300" />تنبيهات مرئية آمنة</span><span className="inline-flex items-center gap-1"><CircleGauge className="h-4 w-4 text-violet-300" />لا تنفيذ تلقائي</span></div></div>
    <SectionTitle title="سجل الحساب" action={data ? <div className="flex flex-wrap items-center gap-2 text-xs text-cyan-200">
      <span>{query.isFetching ? "جارٍ تحديث القراءة. المعروض من القراءة السابقة." : "وقت قراءة Core:"} <bdi dir="ltr">{formatReadTime(data.as_of)}</bdi></span>
      <button type="button" disabled={query.isFetching} onClick={() => { void query.refetch({ cancelRefetch: false }); }} className="min-h-10 rounded-lg border border-cyan-300/25 px-3 hover:bg-cyan-300/10 disabled:opacity-60">تحديث القائمة</button>
    </div> : undefined} />
    {!query.isLoading && !query.isError && data ? <section className="mt-5 rounded-3xl border border-white/8 bg-card/70 p-4"><div className="grid gap-3 sm:grid-cols-4"><Summary label="السجلات المعروضة هنا" value={rows.length} tone="cyan"/><Summary label="بانتظار التفعيل" value={(statusCounts.PENDING_ACTIVATION ?? 0) + (statusCounts.WATCHLIST ?? 0)} tone="amber"/><Summary label="مفعلة" value={statusCounts.ACTIVATED ?? 0} tone="emerald"/><Summary label="مغلقة/ملغاة" value={(statusCounts.CLOSED ?? 0) + (statusCounts.CANCELLED ?? 0)} tone="violet"/></div><p className="mt-3 text-xs leading-6 text-muted-foreground">يقتصر العدّ والبحث والتصفية على أحدث السجلات المعروضة هنا. قد توجد سجلات أقدم غير معروضة.</p><div className="mt-4 flex flex-wrap gap-2" role="tablist" aria-label="تصفية التوصيات"><FilterButton active={statusFilter === "ALL"} onClick={() => setStatusFilter("ALL")}>الكل</FilterButton><FilterButton active={statusFilter === "WATCHLIST"} onClick={() => setStatusFilter("WATCHLIST")}>قيد المتابعة</FilterButton><FilterButton active={statusFilter === "PENDING_ACTIVATION"} onClick={() => setStatusFilter("PENDING_ACTIVATION")}>بانتظار التفعيل</FilterButton><FilterButton active={statusFilter === "ACTIVATED"} onClick={() => setStatusFilter("ACTIVATED")}>مفعلة</FilterButton><FilterButton active={statusFilter === "CLOSED"} onClick={() => setStatusFilter("CLOSED")}>مغلقة</FilterButton><FilterButton active={statusFilter === "CANCELLED"} onClick={() => setStatusFilter("CANCELLED")}>ملغاة</FilterButton></div></section> : null}
    <div className="mt-4 flex flex-wrap gap-3 text-sm"><label className="flex items-center gap-2">بحث <input className="rounded-lg border border-white/15 bg-card px-3 py-2" value={searchText} onChange={e => setSearchText(e.target.value)} placeholder="الرمز أو المرجع" /></label><label className="flex items-center gap-2">ترتيب <select className="rounded-lg border border-white/15 bg-card px-3 py-2" value={sort} onChange={e => setSort(e.target.value)}><option value="core">الترتيب الأصلي</option><option value="asset">حسب الرمز</option><option value="status">حسب الحالة</option></select></label></div>
    {query.isLoading ? <WorkspaceReadState state="loading" className="mt-5" message="جارٍ تحميل توصياتك…" /> : null}
    {!query.isLoading && (query.isError || !data) ? <WorkspaceReadState state="failure" className="mt-5" message="تعذر تحميل توصياتك. أعد القراءة للمحاولة مرة أخرى." onRetry={() => { void query.refetch(); }} /> : null}
    {!query.isLoading && !query.isError && data && rows.length === 0 ? <WorkspaceReadState state="empty" className="mt-5" message="لا توجد سجلات متتبعة في هذه القراءة." /> : null}
    {!query.isLoading && !query.isError && rows.length > 0 && visibleRows.length === 0 ? <WorkspaceReadState state="empty" className="mt-5" message="لا توجد سجلات معروضة هنا تطابق البحث أو التصفية." /> : null}
    {!query.isLoading && !query.isError && visibleRows.length > 0 ? <div className="mt-5 grid gap-4 md:grid-cols-2">{visibleRows.map((row, index) => {
      const side = typeof row.side === "string" ? row.side.trim().toUpperCase() : "";
      const direction = side === "LONG" ? "شراء" : side === "SHORT" ? "بيع" : "اتجاه غير معروف";
      const source = sourceDisplay(row);
      const events = Array.isArray(row.timeline) ? row.timeline : [];
      const last = events[0];
      const targets = recordedChartPlan({ ...row, timeline: events }).levels.filter(level => level.kind === "target");
      return <article key={row.public_ref} className="min-w-0 rounded-3xl border border-white/8 bg-card/70 p-4 sm:p-5">
        <div className="flex flex-wrap items-start justify-between gap-2"><div className="min-w-0"><p className="break-all font-mono text-[11px] text-cyan-300"><span className="ml-2 text-muted-foreground">{index + 1}.</span><bdi>{row.display_ref}</bdi></p><h2 className="mt-2 break-all text-2xl font-semibold"><bdi>{row.asset}</bdi></h2></div><StatusPill value={row.status} label={traderStatusLabel(row.status)} /></div>
        <p className={side === "LONG" ? "mt-3 text-sm text-emerald-300" : side === "SHORT" ? "mt-3 text-sm text-rose-300" : "mt-3 text-sm text-muted-foreground"}>{direction} · {source.label}</p>
        {source.ref ? <p className="mt-2 text-xs text-muted-foreground">المصدر: <bdi className="font-mono text-cyan-200">{source.ref}</bdi></p> : null}
        <div className="mt-3 rounded-xl border border-white/10 px-3 py-2 text-xs">
          <p className="text-muted-foreground">مرحلة المتابعة المسجّلة</p>
          {last ? <p className="mt-1 flex flex-wrap justify-between gap-x-2"><span><span className="sr-only">آخر حدث مسجّل: </span>{localizedUserTradeEventLabel(last.event_type)}</span><bdi dir="ltr" className="text-cyan-200">{formatReadTime(last.event_timestamp)}</bdi></p> : <p className="mt-1">لا توجد أحداث مسجلة بعد.</p>}
        </div>
        <div className="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-3"><Cell label="سعر الدخول" value={displayPrice(row.entry)} /><Cell label="وقف الخسارة" value={displayPrice(row.stop_loss)} /><Cell label="المتبقي من الحجم الأصلي" value={tradeRemainingLabel(row)} /></div>
        <section className="mt-3 rounded-xl border border-white/10 px-3 py-2 text-sm" aria-label="أهداف التوصية وحصصها">
          <h3 className="font-medium">{targets.length ? `الأهداف المسجلة: ${targets.length}` : "لا أهداف مسجلة"}</h3>
          {targets.length ? <ol className="mt-1 grid gap-1" aria-label="الأهداف بالترتيب المسجّل">{targets.map(level =>
            <li key={level.number} className="grid grid-cols-[auto_minmax(0,1fr)_minmax(0,1.25fr)] items-baseline gap-2 border-t border-white/8 py-1 text-xs">
              <span>الهدف {level.number}</span><bdi dir="ltr" className="break-all font-mono text-emerald-200">{level.price ?? <span dir="rtl">السعر غير متاح</span>}</bdi>
              <span className="text-slate-300">الحصة: {level.share_pct === null ? "غير متاحة" : <bdi dir="ltr" className="break-all">{level.share_pct}%</bdi>}</span>
            </li>)}</ol> : null}
        </section>
        <div className="mt-3"><TradeResultLimit compact/></div>
        <button type="button" onClick={() => selectRecommendation(row.public_ref)} className="mt-3 min-h-11 rounded-xl border border-cyan-300/25 px-3 text-xs font-medium text-cyan-100 transition hover:bg-cyan-300/10">عرض التفاصيل</button>
        {events.length > 1 ? <details className="mt-3 border-t border-white/10 pt-3">
          <summary className="cursor-pointer text-xs font-medium"><ListTree className="me-1 inline size-4 text-violet-300" aria-hidden="true"/>سجل الأحداث</summary>
          <ul className="mt-2 space-y-2 text-xs text-muted-foreground">{events.slice(1).map((event, eventIndex) => <li key={`${event.event_type}-${event.event_timestamp}-${eventIndex}`} className="flex flex-wrap justify-between gap-x-2"><span>{localizedUserTradeEventLabel(event.event_type)}</span><bdi dir="ltr" className="text-cyan-200">{formatReadTime(event.event_timestamp)}</bdi></li>)}</ul>
        </details> : null}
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
    const previousCommandResult = matchingNotice && matchingNotice.kind !== "input" ? <div className="mt-3"><TradeManagementFeedback notice={matchingNotice}/></div> : null;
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
    const changed = matchingReview !== null && !reviewMatches(item, matchingReview);
    const canRetry = matchingNotice?.kind === "uncertain" && matchingReview !== null && allowedTradeActions(item.status).includes(matchingReview.action);
    const timeline = Array.isArray(item.timeline) ? item.timeline.filter(event => typeof event?.event_type === "string" && event.event_type.trim().length > 0) : null;
    const chart = item.chart && Array.isArray(item.chart.levels) && Array.isArray(item.chart.events) ? item.chart : null;
    return <TradeDetailSheet key={ref} reference={ref} onClose={onClose}>
      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        <p>{detailQuery.isFetching ? "جارٍ تحديث السجل. المعروض من القراءة السابقة." : "وقت قراءة السجل من Core:"} <bdi dir="ltr">{formatReadTime(detail.as_of)}</bdi></p>
        <div className="flex flex-wrap gap-2"><button type="button" disabled={detailQuery.isFetching || managementPending} onClick={() => { void detailQuery.refetch({ cancelRefetch: false }); }} className="min-h-10 rounded-lg border border-white/15 px-3 text-cyan-100 hover:bg-cyan-300/10 disabled:opacity-60">تحديث السجل</button>
          <button type="button" onClick={() => { managementHeading.current?.focus({preventScroll:true}); managementHeading.current?.scrollIntoView?.({block:"start"}); }} className="min-h-10 rounded-lg border border-cyan-300/30 px-3 text-cyan-100 hover:bg-cyan-300/10">انتقل إلى إدارة التوصية</button></div>
      </div>
      <RecommendationChart key={item.public_ref} asset={item.asset} market={item.market}
        plan={chart ?? recordedChartPlan({ ...item, timeline: timeline ?? [] })} allowMarket={chart !== null}
        trade={{ stateLabel: traderStatusLabel(item.status), remainingLabel: tradeRemainingLabel(item),
          protectionLabel: protectionLabel(item.protection), source: sourceDisplay(item), timeline }} />
      <TradeManagement item={item} stateLabel={traderStatusLabel(item.status)} readTime={formatReadTime(detail.as_of)} pending={managementPending}
        refreshing={detailQuery.isFetching} review={matchingReview} reviewStateLabel={matchingReview ? traderStatusLabel(matchingReview.record.status) : ""}
        headingRef={managementHeading} notice={matchingNotice} changed={changed} retry={canRetry} partialPercent={partialClosePercent} entry={pendingEntryValue}
        setPartialPercent={value => { setPartialClosePercent(value); if (matchingReview?.action === "partial") setReview(null); }}
        setEntry={value => { setPendingEntryValue(value); if (matchingReview?.action === "entry") setReview(null); }}
        onRequest={action => requestManagement(action, item, formatReadTime(detail.as_of))} onConfirm={() => confirmManagement(item)} onBack={() => setReview(null)}/>
    </TradeDetailSheet>;
  }
}

function TradeDetailSheet({ reference, onClose, children }: { reference: string; onClose: () => void; children: React.ReactNode }) {
  return <section className="fixed inset-x-4 bottom-4 z-50 mx-auto max-h-[calc(100dvh-2rem)] max-w-3xl overflow-y-auto overscroll-contain scroll-pt-20 rounded-3xl border border-cyan-300/20 bg-slate-950/95 shadow-2xl backdrop-blur" aria-labelledby="trade-details-title" aria-live="polite">
    <header className="sticky top-0 z-10 flex items-start justify-between gap-2 border-b border-white/10 bg-slate-950 px-4 py-3 sm:px-5">
      <div className="min-w-0"><bdi className="block break-all font-mono text-xs text-cyan-300">{reference}</bdi><h2 id="trade-details-title" className="mt-1 text-lg font-semibold">تفاصيل الصفقة والمتابعة</h2></div>
      <button type="button" onClick={onClose} aria-label="إغلاق التفاصيل" className="grid size-11 shrink-0 place-items-center rounded-lg text-muted-foreground hover:bg-white/10 focus-visible:outline-2 focus-visible:outline-cyan-300"><X className="size-4" aria-hidden="true" /></button>
    </header>
    <div className="px-4 pb-4 sm:px-5 sm:pb-5">{children}</div>
  </section>;
}

function Summary({ label, value, tone }: { label: string; value: number; tone: "cyan" | "amber" | "emerald" | "violet" }) { const colors = { cyan: "text-cyan-200", amber: "text-amber-200", emerald: "text-emerald-200", violet: "text-violet-200" }; return <div className="rounded-2xl border border-white/8 bg-white/[.025] p-3"><p className="text-xs text-muted-foreground">{label}</p><p className={`mt-1 text-2xl font-semibold ${colors[tone]}`}>{value}</p></div>; }
function FilterButton({ active, onClick, children }: { active: boolean; onClick: () => void; children: React.ReactNode }) { return <button type="button" role="tab" aria-selected={active} onClick={onClick} className={`rounded-xl border px-3 py-2 text-xs transition ${active ? "border-cyan-300/40 bg-cyan-300/10 text-cyan-100" : "border-white/10 text-muted-foreground hover:border-white/20"}`}>{children}</button>; }
function Cell({ label, value }: { label: string; value: string }) { return <div className="rounded-xl bg-white/[.04] p-3"><p className="text-[10px] text-muted-foreground">{label}</p><p className="mt-1 break-all text-sm font-medium tabular-nums"><bdi>{value}</bdi></p></div>; }

function sourceDisplay(row: Pick<CoreTraderRecommendation, "source_type" | "source">) {
  const ref = typeof row.source?.public_ref === "string" ? row.source.public_ref.trim() : "";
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

function traderStatusLabel(status: string) {
  switch (status) {
    case "WATCHLIST": return "قيد المتابعة";
    case "PENDING_ACTIVATION": return "بانتظار التفعيل";
    case "ACTIVATED": return "صفقة مفعّلة";
    case "CLOSED": return "صفقة مغلقة";
    case "CANCELLED": return "أُلغي التتبع";
    default: return "الحالة غير متاحة";
  }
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
