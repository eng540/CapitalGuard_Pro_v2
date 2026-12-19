import { RecommendationChart, TradeResultLimit } from "@/components/RecommendationChart";
import { recordedChartPlan, recordedShare, recordedUtcTimestamp } from "@/lib/recommendation-chart-values";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { withWorkspaceQuery } from "@/lib/workspace-navigation";
import DashboardLayout from "@/components/DashboardLayout";
import { SectionTitle, StatusPill } from "@/components/finance-ui";
import { trpc } from "@/lib/trpc";
import { localizedUserTradeEventLabel } from "@/lib/user-trade-event-copy";
import { BellRing, CircleGauge, ListTree, LoaderCircle, X } from "lucide-react";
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
  const [closeIdempotencyKey, setCloseIdempotencyKey] = useState<string | null>(null);
  const [partialCloseIdempotencyKey, setPartialCloseIdempotencyKey] = useState<string | null>(null);
  const submittedPartialCloseKey = useRef<string | null>(null);
  const [breakevenIdempotencyKey, setBreakevenIdempotencyKey] = useState<string | null>(null);
  const [entryUpdateReview, setEntryUpdateReview] = useState<{
    publicRef: string; previousEntry: number; entry: number; idempotencyKey: string;
  } | null>(null);
  const submittedEntryReview = useRef<string | null>(null);
  const [cancelIdempotencyKey, setCancelIdempotencyKey] = useState<string | null>(null);
  const [terminalReceipt, setTerminalReceipt] = useState<{publicRef: string; status: "CLOSED" | "CANCELLED"; message: string} | null>(null);
  const [closeNotice, setCloseNotice] = useState<string | null>(null);
  const [partialClosePercent, setPartialClosePercent] = useState("");
  const [pendingEntryValue, setPendingEntryValue] = useState("");
  const detailQuery = trpc.capitalguard.recommendationDetail.useQuery({ publicRef: selectedRef ?? "pending" }, { enabled: Boolean(selectedRef) });

  const refreshCoreReads = async () => Promise.all([query.refetch(), detailQuery.refetch()]);
  const closeMutation = trpc.capitalguard.trader.closeUserTrade.useMutation({
    onSuccess: async (result) => {
      setCloseNotice(null);
      if (result.status === "CLOSED") setTerminalReceipt({publicRef: result.public_ref, status: result.status,
        message: `تم إغلاق ${result.public_ref} بسعر Core ${result.close_price}${result.replayed ? " (إعادة آمنة)" : ""}.`});
      await refreshCoreReads();
    },
    onError: () => setCloseNotice("تعذر الإغلاق. لم يُنفذ أي بديل محلي؛ تحقق من حالة التوصية أو أعد المحاولة."),
  });
  const cancelMutation = trpc.capitalguard.trader.cancelPendingUserTrade.useMutation({
    onSuccess: async (result) => {
      setCloseNotice(null);
      setTerminalReceipt({publicRef: result.public_ref, status: result.status,
        message: `تم إلغاء التتبع المعلق لـ ${result.public_ref}. لم يُسجل سعر خروج أو PnL${result.replayed ? " (إعادة آمنة)" : ""}.`});
      await refreshCoreReads();
    },
    onError: () => setCloseNotice("تعذر إلغاء التتبع المعلق. لم يُنفذ إغلاق سعري؛ تحقق من حالة السجل أو أعد المحاولة."),
  });
  const partialCloseMutation = trpc.capitalguard.trader.partialCloseUserTrade.useMutation({
    onSuccess: async (result) => { setCloseNotice(`تم إغلاق ${result.closed_percent}% من ${result.public_ref} بسعر Core ${result.partial_close_price}. المتبقي ${result.remaining_open_size_percent}%${result.replayed ? " (إعادة آمنة)" : ""}.`); setPartialCloseIdempotencyKey(null); setPartialClosePercent(""); await refreshCoreReads(); },
    onError: () => setCloseNotice("تعذر الإغلاق الجزئي. لم يُرسل المتصفح سعراً ولم يُنفذ أي بديل محلي؛ تحقق من النسبة والحالة ثم أعد المحاولة."),
  });
  const breakevenMutation = trpc.capitalguard.trader.moveUserTradeStopToBreakeven.useMutation({
    onSuccess: async (result) => { setCloseNotice(`تم تحريك وقف ${result.public_ref} إلى التعادل عند سعر الدخول ${result.stop_loss}${result.replayed ? " (إعادة آمنة)" : ""}.`); setBreakevenIdempotencyKey(null); await refreshCoreReads(); },
    onError: () => setCloseNotice("تعذر تحريك الوقف إلى التعادل. لم يرسل المتصفح سعراً أو وقفاً؛ تحقق من حالة السجل ثم أعد المحاولة."),
  });
  const entryUpdateMutation = trpc.capitalguard.trader.updatePendingUserTradeEntry.useMutation({
    onSuccess: async (result) => {
      setCloseNotice(`تم تحديث دخول ${result.public_ref} إلى ${result.entry}${result.replayed ? " (إعادة آمنة)" : ""}. لا يزال السجل غير مفعّل حتى يتحقق شرط السوق.`);
      setEntryUpdateReview(null);
      await refreshCoreReads();
    },
    onError: () => setCloseNotice("تعذر تعديل الدخول. لم يُعدّل Core أي سجل مفعّل أو طرفي؛ تحقق من السعر والحالة ثم أعد المحاولة."),
  });

  // A single record can expose several writes; keep them locked through the
  // active mutation and its awaited read refresh so stale controls cannot queue another write.
  const managementPending = closeMutation.isPending || cancelMutation.isPending || partialCloseMutation.isPending
    || breakevenMutation.isPending || entryUpdateMutation.isPending;

  const selectRecommendation = (publicRef: string) => {
    navigate(withWorkspaceQuery(location, search, window.location.hash, { ref: publicRef || null }));
  };
  useEffect(() => {
    submittedPartialCloseKey.current = null;
    setTerminalReceipt(null);
    setCloseIdempotencyKey(null); setPartialCloseIdempotencyKey(null); setBreakevenIdempotencyKey(null); setEntryUpdateReview(null); setCancelIdempotencyKey(null); setPartialClosePercent(""); setPendingEntryValue(""); setCloseNotice(null);
  }, [selectedRef]);
  const requestClose = () => {
    if (!selectedRef) return;
    setCloseIdempotencyKey(closeIdempotencyKey ?? globalThis.crypto.randomUUID());
    setPartialCloseIdempotencyKey(null); setBreakevenIdempotencyKey(null);
    setCloseNotice("تأكيد مطلوب: سيطلب النظام سعراً موثوقاً من Core ثم يغلق صفقتك المتتبعة فقط.");
  };
  const confirmClose = () => { if (selectedRef && closeIdempotencyKey) closeMutation.mutate({ publicRef: selectedRef, idempotencyKey: closeIdempotencyKey }); };
  const requestPartialClose = (remainingOpenSizePercent: number) => {
    const requestedPercent = Number(partialClosePercent);
    if (!Number.isFinite(requestedPercent) || requestedPercent <= 0 || requestedPercent >= remainingOpenSizePercent) { setCloseNotice(`أدخل نسبة موجبة أقل من المتبقي (${remainingOpenSizePercent}%). الإغلاق الكامل له إجراء منفصل.`); return; }
    if (!partialCloseIdempotencyKey) submittedPartialCloseKey.current = null;
    setPartialCloseIdempotencyKey(partialCloseIdempotencyKey ?? globalThis.crypto.randomUUID());
    setCloseIdempotencyKey(null); setBreakevenIdempotencyKey(null);
    setCloseNotice(`تأكيد مطلوب: سيغلق Core نسبة ${requestedPercent}% فقط من الكمية الأصلية، باستخدام سعره الموثوق.`);
  };
  const partialCloseFits = (remaining: number) => Number(partialClosePercent) > 0 && Number(partialClosePercent) < remaining;
  const confirmPartialClose = (remaining: number) => {
    if (!selectedRef || !partialCloseIdempotencyKey) return;
    // An already issued command may need a same-key replay of its exact request.
    if (submittedPartialCloseKey.current !== partialCloseIdempotencyKey && !partialCloseFits(remaining)) return;
    submittedPartialCloseKey.current = partialCloseIdempotencyKey;
    partialCloseMutation.mutate({ publicRef: selectedRef, closePercent: Number(partialClosePercent), idempotencyKey: partialCloseIdempotencyKey });
  };
  const requestBreakeven = () => {
    if (!selectedRef) return;
    setBreakevenIdempotencyKey(breakevenIdempotencyKey ?? globalThis.crypto.randomUUID());
    setCloseIdempotencyKey(null); setPartialCloseIdempotencyKey(null);
    setCloseNotice("تأكيد مطلوب: سيستعمل Core سعر الدخول المحفوظ فقط لتحريك وقف هذه الصفقة المفعّلة إلى التعادل.");
  };
  const confirmBreakeven = () => { if (selectedRef && breakevenIdempotencyKey) breakevenMutation.mutate({ publicRef: selectedRef, idempotencyKey: breakevenIdempotencyKey }); };
  const requestPendingEntryUpdate = (currentEntry: number) => {
    setEntryUpdateReview(null);
    const nextEntry = Number(pendingEntryValue);
    if (!Number.isFinite(nextEntry) || nextEntry <= 0) {
      setCloseNotice("أدخل سعر دخول موجباً قبل طلب التعديل.");
      return;
    }
    if (!selectedRef || !Number.isFinite(currentEntry) || currentEntry <= 0) {
      setCloseNotice("سعر الدخول المسجّل غير متاح. أعد قراءة السجل قبل طلب التعديل.");
      return;
    }
    if (nextEntry === currentEntry) {
      setCloseNotice("أدخل سعراً مختلفاً عن قيمة الدخول الحالية قبل طلب التعديل.");
      return;
    }
    submittedEntryReview.current = null;
    setEntryUpdateReview({publicRef: selectedRef, previousEntry: currentEntry, entry: nextEntry, idempotencyKey: globalThis.crypto.randomUUID()});
    setCancelIdempotencyKey(null);
    setCloseNotice(`تأكيد مطلوب: سيعدّل Core دخول السجل غير المفعّل من ${currentEntry} إلى ${nextEntry} بعد التحقق من الوقف والأهداف.`);
  };
  const entryReviewChanged = (currentEntry: number) => entryUpdateReview !== null && (
    entryUpdateReview.publicRef !== selectedRef ||
    (submittedEntryReview.current !== entryUpdateReview.idempotencyKey && entryUpdateReview.previousEntry !== currentEntry)
  );
  const confirmPendingEntryUpdate = (currentEntry: number) => {
    if (!entryUpdateReview || entryReviewChanged(currentEntry) || managementPending) return;
    const {publicRef, entry, idempotencyKey} = entryUpdateReview;
    submittedEntryReview.current = idempotencyKey;
    entryUpdateMutation.mutate({publicRef, entry, idempotencyKey});
  };
  const requestCancelPending = () => {
    if (!selectedRef) return;
    setCancelIdempotencyKey(cancelIdempotencyKey ?? globalThis.crypto.randomUUID());
    setEntryUpdateReview(null);
    setCloseNotice("تأكيد مطلوب: سيُلغي Core التتبع المعلق فقط من دون سعر خروج أو PnL.");
  };
  const confirmCancelPending = () => { if (selectedRef && cancelIdempotencyKey) cancelMutation.mutate({ publicRef: selectedRef, idempotencyKey: cancelIdempotencyKey }); };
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
    if (detailQuery.isLoading || (failed && detailQuery.isFetching)) {
      return <TradeDetailSheet reference={ref} onClose={onClose}>
        <WorkspaceReadState className="mt-4" state="loading" message="جارٍ تحميل تفاصيل السجل المطلوب…" />
      </TradeDetailSheet>;
    }
    if (detailQuery.isError || !detail) {
      return <TradeDetailSheet reference={ref} onClose={onClose}>
        <WorkspaceReadState className="mt-4" state="failure" message="تعذر فتح هذه التوصية." onRetry={() => { void detailQuery.refetch({ cancelRefetch: false }); }} />
      </TradeDetailSheet>;
    }
    const item = detail.item;
    const entryNeedsNewReview = entryReviewChanged(item.entry);
    const remainingOpenSizePercent = typeof item.open_size_percent === "number" ? item.open_size_percent : NaN;
    const partialAvailable = Number.isFinite(remainingOpenSizePercent) && remainingOpenSizePercent > 0 && remainingOpenSizePercent <= 100;
    const firstPartialNoLongerFits = partialCloseIdempotencyKey !== null &&
      submittedPartialCloseKey.current !== partialCloseIdempotencyKey && !partialCloseFits(remainingOpenSizePercent);
    const timeline = Array.isArray(item.timeline) ? item.timeline : [];
    const latest = timeline[0];
    const source = sourceDisplay(item);
    const chart = item.chart && Array.isArray(item.chart.levels) && Array.isArray(item.chart.events) ? item.chart : null;
    return <TradeDetailSheet reference={ref} onClose={onClose}>
      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        <p>{detailQuery.isFetching ? "جارٍ تحديث السجل. المعروض من القراءة السابقة." : "وقت قراءة السجل من Core:"} <bdi dir="ltr">{formatReadTime(detail.as_of)}</bdi></p>
        <button type="button" disabled={detailQuery.isFetching || managementPending} onClick={() => { void detailQuery.refetch({ cancelRefetch: false }); }} className="min-h-10 rounded-lg border border-white/15 px-3 text-cyan-100 hover:bg-cyan-300/10 disabled:opacity-60">تحديث السجل</button>
      </div>
      <RecommendationChart key={item.public_ref} asset={item.asset} market={item.market}
        plan={chart ?? recordedChartPlan({ ...item, timeline })} allowMarket={chart !== null}
        trade={{ stateLabel: traderStatusLabel(item.status), remainingLabel: tradeRemainingLabel(item),
          latestEvent: latest ? { label: localizedUserTradeEventLabel(latest.event_type), timestamp: latest.event_timestamp } : undefined }} />
      <dl className="mt-3"><DetailMetric label="الحماية الآلية" value={protectionLabel(item.protection)} /></dl>
      <details className="mt-3 rounded-lg border border-white/10 p-3 text-sm">
        <summary className="cursor-pointer font-medium">سجل الأحداث ومصدر القراءة</summary>
        <p className="mt-2 text-xs text-muted-foreground"><bdi>{source.label}</bdi>{source.ref ? <> · مرجع المصدر: <bdi>{source.ref}</bdi></> : null}</p>
        {latest ? <>
          <p className="mt-2 text-xs text-muted-foreground">حتى ثمانية أحداث. هذه أوقات تسجيل الأحداث، وليست أوقات تنفيذ أوامر في البورصة.</p>
          <ol className="mt-2 space-y-2">{timeline.map((event, index) => <li key={`${event.event_timestamp}-${event.event_type}-${index}`} className="flex flex-wrap justify-between gap-x-2 border-t border-white/10 pt-2"><span>{localizedUserTradeEventLabel(event.event_type)}</span><bdi dir="ltr" className="text-xs text-muted-foreground">{formatReadTime(event.event_timestamp)}</bdi></li>)}</ol>
        </> : null}
      </details>
      {managementPending ? <p role="status" className="mt-4 text-sm text-cyan-100">جارٍ تنفيذ الطلب وتحديث السجل…</p> : null}
      {terminalReceipt?.publicRef === item.public_ref && terminalReceipt.status === item.status
        ? <p role="status" className="mt-4 rounded-xl border border-emerald-300/25 bg-emerald-300/5 p-3 text-sm text-emerald-100">{terminalReceipt.message}</p> : null}
      <fieldset aria-label="إدارة السجل" disabled={managementPending} className="min-w-0 border-0 p-0 [&_button:disabled]:cursor-not-allowed [&_button:disabled]:opacity-55 [&_input:disabled]:opacity-60">
      {["WATCHLIST", "PENDING_ACTIVATION"].includes(item.status) ? <div className="mt-4 space-y-3 rounded-2xl border border-amber-300/20 bg-amber-300/5 p-4"><div><p className="text-sm font-medium text-amber-100">إدارة سجل غير مفعّل بأمان</p><p className="mt-1 text-xs text-muted-foreground">يمكن تعديل الدخول أو إلغاء التتبع فقط. لا يرسل المتصفح سعراً للإغلاق ولا يلمس Core أي سجل مفعّل أو طرفي.</p></div>{entryNeedsNewReview ? <p role="status" className="text-xs text-amber-100">تغيّر سعر الدخول المسجّل أو لم يعد متاحاً. راجع السعر واطلب التعديل من جديد.</p> : closeNotice ? <p className="text-xs text-cyan-100">{closeNotice}</p> : null}<div className="rounded-xl border border-cyan-300/20 bg-cyan-300/5 p-3"><p className="text-xs font-medium text-cyan-100">تعديل سعر الدخول</p><p className="mt-1 text-[11px] text-muted-foreground">أدخل قيمة جديدة موجبة. التحقق النهائي من الوقف والأهداف والاتجاه يتم داخل Core.</p><label className="mt-3 block text-xs text-muted-foreground" htmlFor="pending-entry-price">سعر الدخول الجديد</label><input id="pending-entry-price" aria-label="سعر الدخول الجديد" inputMode="decimal" type="number" min="0.00000001" step="0.00000001" value={pendingEntryValue} onChange={(event) => { setPendingEntryValue(event.target.value); if (entryUpdateReview) setCloseNotice(null); setEntryUpdateReview(null); }} className="mt-1 w-full rounded-xl border border-white/15 bg-slate-950 px-3 py-2 text-sm outline-none ring-cyan-300/50 focus:ring-2" placeholder={`الحالي: ${item.entry}`} />{!entryUpdateReview || entryNeedsNewReview ? <button type="button" onClick={() => requestPendingEntryUpdate(item.entry)} className="mt-3 rounded-xl border border-cyan-300/35 px-3 py-2 text-xs font-medium text-cyan-100 hover:bg-cyan-300/10">طلب تعديل الدخول</button> : <div className="mt-3 flex flex-wrap gap-2"><button type="button" disabled={entryUpdateMutation.isPending} onClick={() => confirmPendingEntryUpdate(item.entry)} className="inline-flex items-center gap-2 rounded-xl bg-cyan-300 px-3 py-2 text-xs font-semibold text-slate-950 disabled:opacity-60">{entryUpdateMutation.isPending ? <LoaderCircle className="h-3.5 w-3.5 animate-spin" /> : null}تأكيد تعديل الدخول</button><button type="button" disabled={entryUpdateMutation.isPending} onClick={() => { setEntryUpdateReview(null); setCloseNotice(null); }} className="rounded-xl border border-white/15 px-3 py-2 text-xs text-muted-foreground">إلغاء</button></div>}</div><div><p className="text-sm font-medium text-amber-100">إلغاء تتبع معلق آمن</p><p className="mt-1 text-xs text-muted-foreground">لم تدخل هذه الصفقة السوق بعد. لن يرسل المتصفح سعراً، ولن يسجل Core سعر خروج أو PnL.</p>{!cancelIdempotencyKey ? <button type="button" onClick={requestCancelPending} className="mt-3 rounded-xl border border-amber-300/35 px-3 py-2 text-xs font-medium text-amber-100 hover:bg-amber-300/10">طلب إلغاء التتبع</button> : <div className="mt-3 flex flex-wrap gap-2"><button type="button" disabled={cancelMutation.isPending} onClick={confirmCancelPending} className="inline-flex items-center gap-2 rounded-xl bg-amber-300 px-3 py-2 text-xs font-semibold text-slate-950 disabled:opacity-60">{cancelMutation.isPending ? <LoaderCircle className="h-3.5 w-3.5 animate-spin" /> : null}تأكيد الإلغاء</button><button type="button" disabled={cancelMutation.isPending} onClick={() => { setCancelIdempotencyKey(null); setCloseNotice(null); }} className="rounded-xl border border-white/15 px-3 py-2 text-xs text-muted-foreground">رجوع</button></div>}</div></div> : null}
      {item.status === "ACTIVATED" ? <div className="mt-4 space-y-3 rounded-2xl border border-amber-300/20 bg-amber-300/5 p-4"><div><p className="text-sm font-medium text-amber-100">إدارة صفقة مفعّلة بأمان</p><p className="mt-1 text-xs text-muted-foreground">لا يرسل المتصفح سعراً أو وقفاً. Core يفرض الملكية والحالة وسعر الدخول للتعادل.</p></div>{closeNotice && !firstPartialNoLongerFits ? <p className="text-xs text-cyan-100">{closeNotice}</p> : null}<div className="rounded-xl border border-emerald-300/20 bg-emerald-300/5 p-3"><p className="text-xs font-medium text-emerald-100">تحريك الوقف إلى التعادل</p><p className="mt-1 text-[11px] text-muted-foreground">سيستعمل Core سعر الدخول المحفوظ فقط، ويرفض أي تغيير يضعف وقفاً محمياً بالفعل.</p>{!breakevenIdempotencyKey ? <button type="button" onClick={requestBreakeven} className="mt-3 rounded-xl border border-emerald-300/35 px-3 py-2 text-xs font-medium text-emerald-100 hover:bg-emerald-300/10">طلب تحريك الوقف إلى التعادل</button> : <div className="mt-3 flex flex-wrap gap-2"><button type="button" disabled={breakevenMutation.isPending} onClick={confirmBreakeven} className="inline-flex items-center gap-2 rounded-xl bg-emerald-300 px-3 py-2 text-xs font-semibold text-slate-950 disabled:opacity-60">{breakevenMutation.isPending ? <LoaderCircle className="h-3.5 w-3.5 animate-spin" /> : null}تأكيد التحريك إلى التعادل</button><button type="button" disabled={breakevenMutation.isPending} onClick={() => { setBreakevenIdempotencyKey(null); setCloseNotice(null); }} className="rounded-xl border border-white/15 px-3 py-2 text-xs text-muted-foreground">إلغاء</button></div>}</div>{partialAvailable ? <div className="rounded-xl border border-white/10 bg-black/10 p-3"><p className="text-xs font-medium text-cyan-100">إغلاق جزئي</p><p className="mt-1 text-[11px] text-muted-foreground">أدخل نسبة من الكمية الأصلية، موجبة وأقل من المتبقي ({item.open_size_percent}%). الإغلاق الكامل له إجراء مستقل.</p><label className="mt-3 block text-xs text-muted-foreground" htmlFor="partial-close-percent">نسبة الإغلاق الجزئي</label><input id="partial-close-percent" aria-label="نسبة الإغلاق الجزئي" inputMode="decimal" type="number" min="0.01" max={Math.max(0, remainingOpenSizePercent - 0.01)} step="0.01" value={partialClosePercent} onChange={(event) => { setPartialClosePercent(event.target.value); setPartialCloseIdempotencyKey(null); }} className="mt-1 w-full rounded-xl border border-white/15 bg-slate-950 px-3 py-2 text-sm outline-none ring-cyan-300/50 focus:ring-2" placeholder="مثال: 25" />{!partialCloseIdempotencyKey ? <button type="button" onClick={() => requestPartialClose(remainingOpenSizePercent)} className="mt-3 rounded-xl border border-cyan-300/35 px-3 py-2 text-xs font-medium text-cyan-100 hover:bg-cyan-300/10">طلب إغلاق جزئي</button> : <div className="mt-3 flex flex-wrap gap-2"><button type="button" disabled={partialCloseMutation.isPending || firstPartialNoLongerFits} onClick={() => confirmPartialClose(remainingOpenSizePercent)} className="inline-flex items-center gap-2 rounded-xl bg-cyan-300 px-3 py-2 text-xs font-semibold text-slate-950 disabled:opacity-60">{partialCloseMutation.isPending ? <LoaderCircle className="h-3.5 w-3.5 animate-spin" /> : null}تأكيد الإغلاق الجزئي</button><button type="button" disabled={partialCloseMutation.isPending} onClick={() => { setPartialCloseIdempotencyKey(null); setCloseNotice(null); }} className="rounded-xl border border-white/15 px-3 py-2 text-xs text-muted-foreground">إلغاء</button></div>}{firstPartialNoLongerFits ? <p role="status" className="mt-2 text-xs text-amber-100">تغيّر الحجم المتبقي. راجع النسبة واطلب تأكيداً جديداً.</p> : null}</div> : <p className="rounded-xl border border-amber-300/20 p-3 text-xs text-amber-100">لا تتوفر قيمة الحجم المتبقي من Core حالياً؛ أعد تحديث القراءة قبل طلب إغلاق جزئي.</p>}{!closeIdempotencyKey ? <button type="button" onClick={requestClose} className="rounded-xl border border-amber-300/35 px-3 py-2 text-xs font-medium text-amber-100 hover:bg-amber-300/10">طلب إغلاق يدوي كامل</button> : <div className="flex flex-wrap gap-2"><button type="button" disabled={closeMutation.isPending} onClick={confirmClose} className="inline-flex items-center gap-2 rounded-xl bg-amber-300 px-3 py-2 text-xs font-semibold text-slate-950 disabled:opacity-60">{closeMutation.isPending ? <LoaderCircle className="h-3.5 w-3.5 animate-spin" /> : null}تأكيد الإغلاق الكامل</button><button type="button" disabled={closeMutation.isPending} onClick={() => { setCloseIdempotencyKey(null); setCloseNotice(null); }} className="rounded-xl border border-white/15 px-3 py-2 text-xs text-muted-foreground">إلغاء</button></div>}</div> : null}
      </fieldset>
      {!['WATCHLIST', 'PENDING_ACTIVATION', 'ACTIVATED'].includes(item.status) ? <p className="mt-4 text-xs text-emerald-200">هذا السجل طرفي بالفعل؛ لا يظهر أمر إغلاق أو إلغاء مكرر.</p> : null}<p className="mt-4 text-xs text-muted-foreground">الواجهة تفرّق بين إلغاء سجل لم يدخل السوق وإجراءات السجل المفعّل؛ لا يوجد تنفيذ سوقي أو تعديل تلقائي.</p></TradeDetailSheet>;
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

function DetailMetric({ label, value }: { label: string; value: string }) {
  return <div className="rounded-lg bg-white/[.045] px-2.5 py-2">
    <dt className="text-xs text-muted-foreground">{label}</dt><dd className="text-sm font-semibold"><bdi>{value}</bdi></dd>
  </div>;
}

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
