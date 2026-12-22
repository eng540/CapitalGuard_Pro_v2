import React from "react";
import { useAuth } from "@/_core/hooks/useAuth";
import { CoreReadStamp, TodayAnalyst, TodayDrafts, TodayTracked } from "@/components/TodayBoard";
import { canOpenWorkspace, workspacePaths } from "@shared/workspace-access";
import DashboardLayout from "@/components/DashboardLayout";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import CoreConnectionStatus from "@/components/CoreConnectionStatus";
import OwnedPositionRisk, {type RiskPosition} from "@/components/OwnedPositionRisk";
import { usePrivateReadOnline } from "@/lib/private-read-online";
import { POSITION_SNAPSHOT_REFRESH_MS, usePositionSnapshotAge } from "@/lib/position-snapshot";
import type { CoreTraderReadModel } from "../../../server/core-adapter";
import ClosedResultsArchive from "@/components/ClosedResultsArchive";
import MyAlerts from "@/components/MyAlerts";
import MyChannelFollowing from "@/components/MyChannelFollowing";
import LiveSignalStatus from "@/components/LiveSignalStatus";
import { KpiCard, SectionTitle, StatusPill } from "@/components/finance-ui";
import { qualifiedDisplayRef } from "@/lib/qualified-display-ref";
import { Button } from "@/components/ui/button";
import { recordedUtcTimestamp } from "@/lib/recommendation-chart-values";
import { trpc } from "@/lib/trpc";
import { Activity, ArrowUpRight, CircleDollarSign, WalletCards } from "lucide-react";
import { Link, useSearch } from "wouter";
import { closedArchiveSelection } from "@/lib/workspace-navigation";
import { publicLedgerCopy, traderPositionSnapshotCopy } from "@shared/arabic-user-copy.generated";

function displayMetric(value: unknown, suffix = "") {
  if (typeof value !== "number" && typeof value !== "string") return "غير متاح";
  return `${value}${suffix}`;
}

function percentText(value: unknown) {
  return (typeof value === "string" && /^-?\d+(?:\.\d+)?$/.test(value) && Number.isFinite(Number(value)))
    || (typeof value === "number" && Number.isFinite(value)) ? `${value}%` : null;
}

function readCount(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : null;
}

function showCount(value: unknown) {
  return readCount(value) ?? "غير متاح";
}

function FunnelLifecycle({ value, loading, time, refreshing }: { value: Record<string, unknown> | undefined; loading: boolean; time: unknown; refreshing: boolean }) {
  const logged = readCount(value?.total_logged);
  const activated = readCount(value?.activated);
  const closed = readCount(value?.closed_activated);
  const rate = (reported: unknown, numerator: number | null, denominator: number | null, from: string, to: string) =>
    typeof reported === "number" && Number.isFinite(reported) && reported >= 0 && reported <= 100 &&
    numerator !== null && denominator !== null && denominator > 0 && numerator <= denominator
      ? `${reported}% · ${numerator} ${to} من ${denominator} ${from}` : "غير متاح";
  return <section aria-label="مراحل دورة حياة السجلات" className="mt-6 rounded-3xl border border-white/8 bg-card/70 p-5">
    <SectionTitle title="مراحل دورة حياة السجلات"/>
    <CoreReadStamp source="دورة حياة سجل الحساب" time={value ? time : undefined} refreshing={refreshing && Boolean(value)}/>
    {loading ? <p className="mt-3 text-sm">جارٍ تحميل دورة الحياة…</p>
      : logged === null && activated === null && closed === null ? <p className="mt-3 text-sm">قراءة دورة الحياة غير متاحة.</p>
      : <><dl className="mt-3 grid grid-cols-1 gap-3 text-sm sm:grid-cols-3">
        <div><dt>السجلات المسجّلة</dt><dd>{logged ?? "غير متاح"}</dd></div>
        <div><dt>سجلات تفعّلت</dt><dd>{activated ?? "غير متاح"}</dd></div>
        <div><dt>سجلات أغلقت بعد التفعيل</dt><dd>{closed ?? "غير متاح"}</dd></div>
      </dl>{logged === 0 && activated === 0 && closed === 0 ? <p className="mt-3 text-sm">لا سجلات في قراءة دورة الحياة الحالية.</p>
        : <dl className="mt-3 space-y-2 text-sm"><div><dt>نسبة التفعيل</dt><dd>{rate(value?.watchlist_to_activated_rate_pct, activated, logged, "سجلات مسجّلة", "مفعّلة")}</dd></div>
          <div><dt>نسبة الإغلاق بعد التفعيل</dt><dd>{rate(value?.activated_to_closed_rate_pct, closed, activated, "سجلات مفعّلة", "أُغلقت")}</dd></div></dl>}
      </>}
  </section>;
}

function ExclusionReasons({ value }: { value: unknown }) {
  const rows = value !== null && typeof value === "object" && !Array.isArray(value) ? Object.entries(value) : null;
  if (!rows || rows.some(([, number]) => readCount(number) === null)) return <p className="mt-3 text-xs text-muted-foreground">أسباب الاستبعاد غير متاحة في هذه القراءة.</p>;
  const present = rows.filter(([, number]) => (readCount(number) ?? 0) > 0);
  if (!present.length) return <p className="mt-3 text-xs text-muted-foreground">لا استبعادات مسجلة في هذه القراءة.</p>;
  return <div className="mt-3 text-xs text-muted-foreground"><p>أسباب الاستبعاد كما وردت من Core؛ لا تدخل المقام.</p>
    <ul className="mt-2 list-inside list-disc">{present.map(([reason, number]) => {
      const label = Object.hasOwn(publicLedgerCopy.reason, reason)
        ? publicLedgerCopy.reason[reason as keyof typeof publicLedgerCopy.reason] : "سبب غير معروف";
      return <li key={reason}>{label}: {readCount(number)}</li>;
    })}</ul>
  </div>;
}

function recordedPositionPrice(value: unknown) {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? String(value) : "غير متاح";
}

function positionRefLabel(position: { display_ref?: string | null; public_ref?: string | null }) {
  // Qualified stored reference only; absence is explicit, never UT-<row id>.
  return qualifiedDisplayRef(position.display_ref) ?? qualifiedDisplayRef(position.public_ref) ?? "غير متاح";
}

function positionDirection(side: unknown) {
  const key = typeof side === "string" ? side.toUpperCase() : "";
  if (key === "LONG") return { label: "شراء", tone: "text-emerald-300" };
  if (key === "SHORT") return { label: "بيع", tone: "text-rose-300" };
  return { label: "اتجاه غير معروف", tone: "text-muted-foreground" };
}

function positionSourceLabel(source: unknown) {
  if (source === "ANALYST_RECOMMENDATION") return "توصية محلل";
  if (source === "TRADER_LOG") return "سجل متداول مباشر";
  return "مصدر غير معروف";
}

function positionProtectionLabel(protection: { active: boolean; mode: string } | null | undefined) {
  if (typeof protection?.active !== "boolean") return "غير متاحة";
  if (!protection.active) return "غير مفعّلة";
  switch (protection.mode) {
    case "FIXED": return "وقف حماية ثابت";
    case "TRAILING": return "وقف متحرك";
    case "BREAK_EVEN": return "حماية بالتعادل";
    case "TIME_BASED": return "حماية بمهلة زمنية";
    default: return "نوع الحماية غير متاح";
  }
}

function positionMarketCells({ price, pnl }: { price: number | null | undefined; pnl: number }) {
  const hasPrice = typeof price === "number" && Number.isFinite(price) && price > 0;
  // Core's legacy numeric zero is a placeholder when no price was available.
  const measuredPnl = hasPrice && Number.isFinite(pnl) ? pnl : null;
  const tone = measuredPnl == null || measuredPnl === 0 ? "text-muted-foreground" : measuredPnl > 0 ? "text-emerald-300" : "text-rose-300";
  return {
    priceCell: displayMetric(hasPrice ? price : null),
    pnlCell: <td className={`py-4 text-left font-medium ${tone}`}>
      {measuredPnl == null ? displayMetric(null) : <bdi>{measuredPnl > 0 ? "+" : ""}{measuredPnl.toFixed(2)}%</bdi>}
    </td>,
  };
}

function PrivateLedgerSummary() {
  const view = trpc.capitalguard.privateLedgerSummary.useQuery(undefined, { refetchOnWindowFocus: false, retry: false });
  const data = view.data;
  const validScope = (data?.scope?.kind === "ANALYST_SCALAR_RECOMMENDATIONS" || data?.scope?.kind === "PERSONAL_SCALAR_TRADES")
    && data.scope.period === "ALL" && data.scope.market === "ALL" && data.outcome?.unit === "PRICE_RETURN_PCT";
  const summary = view.isError || view.fetchStatus === "paused" || !validScope || recordedUtcTimestamp(data?.as_of_utc) === null ? undefined : data;
  if (view.isLoading || (!summary && view.isFetching)) {
    return <WorkspaceReadState state="loading" className="mt-3" message="جارٍ قراءة ملخص التصدير من Core…" />;
  }
  if (!summary) {
    return <WorkspaceReadState state="failure" className="mt-3" message="تعذر قراءة التصدير الكامل من Core؛ لم تُعرض أرقام جزئية."
      onRetry={() => { void view.refetch({ cancelRefetch: false }); }} />;
  }
  const { scope, outcome, row_count } = summary;
  const denominator = readCount(outcome.denominator);
  const wins = readCount(outcome.wins);
  const rate = percentText(outcome.win_rate_pct);
  const winRate = denominator !== null && denominator > 0 && wins !== null && wins <= denominator ? rate : null;
  const analyst = scope.kind === "ANALYST_SCALAR_RECOMMENDATIONS";
  const method = (analyst && outcome.method === "summary_c_v1") ? "نتائج التوصيات المغلقة المقاسة" : (!analyst && outcome.method === "PERSONAL_CLOSED_ACTIVATED") ? "نتائج الصفقات المفعّلة المغلقة المقاسة" : "غير متاح";
  return <div className="mt-3 space-y-2 text-sm">
    <CoreReadStamp source="ملخص تصدير السجل الخاص" time={summary.as_of_utc} refreshing={view.isFetching}/>
    <p>{scope.kind === "ANALYST_SCALAR_RECOMMENDATIONS" ? "توصياتي الفردية" : "صفقاتي الشخصية الفردية"} · كامل الفترة · جميع الأسواق</p>
    <p>صفوف النطاق: {showCount(row_count)} · المقام: {denominator ?? "غير متاح"} مغلقة مقاسة</p>
    <p>نسبة الفوز: {winRate ? <><bdi>{winRate}</bdi> · رابحة {wins} من {denominator}</> : denominator === 0 ? "لا نتيجة مقاسة" : "غير متاح"} · خاسرة {showCount(outcome.losses)} · متعادلة {showCount(outcome.breakeven)}</p>
    <p className="text-muted-foreground">السجل الكامل يشمل مختلف الحالات ضمن نطاقه، لكن النتيجة من {analyst ? "التوصيات المغلقة المقاسة" : "الصفقات المفعّلة المغلقة المقاسة"} فقط. لا يدخل عائد المركز المفتوح في المقام.</p>
    <p className="text-muted-foreground">المنهج: {method} · أساس النتيجة: عائد سعري، لا عائد رأس مال. لا تدخل الخطط المركبة والورقي والسجلات الظلية{scope.kind === "PERSONAL_SCALAR_TRADES" ? " والمراقبة خارج سجل الصفقات" : ""} في هذا النطاق.</p>
    {Object.keys(outcome.basis_mix).length ? <p>مزيج الأسس: {Object.entries(outcome.basis_mix).map(([basis, n]) => <span key={basis} className="me-3 inline-block"><bdi>{({ WEIGHTED_EXITS: "خروجات موزونة", LEGACY_LAST_EXIT: "آخر خروج قديم", EXITS_INCOMPLETE: "خروجات ناقصة" } as Record<string, string>)[basis] ?? basis}</bdi>: {n}</span>)}</p> : null}
    <p className="text-muted-foreground">لملف CSV الكامل لهذا النطاق، أرسل <bdi>/export</bdi> في محادثتك الخاصة مع البوت فقط.</p>
  </div>;
}

function riskPosition(row:CoreTraderReadModel["portfolio"]["positions"][number]):RiskPosition | null {
  if (!row || !Number.isSafeInteger(row.id) || row.id <= 0 || typeof row.asset !== "string" || !row.asset.trim()
    || row.source_type !== "TRADER_LOG" || row.status !== "ACTIVE" || (row.side !== "LONG" && row.side !== "SHORT")
    || (row.market !== "Spot" && row.market !== "Futures")
    || ![row.entry,row.stop_loss].every(value => typeof value === "number" && Number.isFinite(value) && value > 0)) return null;
  return {id:row.id,public_ref:row.public_ref ?? null,display_ref:row.display_ref ?? null,asset:row.asset,side:row.side === "LONG" ? "long" : "short",market:row.market,entry:row.entry,stop:row.stop_loss};
}

export default function Workspace() {
  const auth = useAuth();
  return <WorkspaceReads key={auth.user ? `${auth.user.id}:${auth.user.openId}` : "unverified"} auth={auth}/>;
}

function WorkspaceReads({auth}: {auth:ReturnType<typeof useAuth>}) {
  const {user,loading:authLoading,error:authError} = auth;
  const [ownedRisk,setOwnedRisk] = React.useState<RiskPosition|null>(null);
  const [returnPosition,setReturnPosition] = React.useState<number|null>(null);
  const positionHeading = React.useRef<HTMLElement>(null);
  const workspaceHeading = React.useRef<HTMLHeadingElement>(null);
  const online = usePrivateReadOnline();
  const accountId = !authLoading && !authError && user?.role !== "user" && user?.id ? user.id : undefined;
  const canCreate = canOpenWorkspace(user?.role,"create", user?.canCreateRecommendation);
  const analystMode = user?.role === "analyst";
  const [managingChannels, setManagingChannels] = React.useState(() => typeof window !== "undefined" && window.location.hash === "#my-channels");
  React.useEffect(() => {
    const openFollowingFromAnchor = () => { if (window.location.hash === "#my-channels") setManagingChannels(true); };
    window.addEventListener("hashchange", openFollowingFromAnchor);
    return () => window.removeEventListener("hashchange", openFollowingFromAnchor);
  }, []);
  const [showExportScope, setShowExportScope] = React.useState(false);
  const archiveReturn = closedArchiveSelection(useSearch());
  const archiveReturnKey = archiveReturn ? `${archiveReturn.scope}:${archiveReturn.ref}` : null;
  const [showArchive, setShowArchive] = React.useState(() => archiveReturnKey !== null);
  React.useEffect(() => {
    if (archiveReturnKey !== null) setShowArchive(true);
  }, [archiveReturnKey]);
  const snapshot = trpc.capitalguard.core.traderSnapshot.useQuery(accountId ? {accountId} : undefined, {
    enabled:Boolean(accountId), gcTime:0,
    refetchInterval: ownedRisk ? POSITION_SNAPSHOT_REFRESH_MS : 20_000,
    staleTime: 10_000, refetchOnMount: "always", refetchOnReconnect:"always",
    refetchOnWindowFocus: false,
  });
  const [offlineRead,setOfflineRead] = React.useState<number|null>(null);
  React.useLayoutEffect(() => {
    if (!online) setOfflineRead(snapshot.dataUpdatedAt);
  }, [online,snapshot.dataUpdatedAt]);
  const renewedAfterOffline = offlineRead === null || snapshot.dataUpdatedAt > offlineRead;
  const recommendations = trpc.capitalguard.recommendations.useQuery(undefined, {
    refetchInterval: 20_000,
    staleTime: 10_000,
    refetchOnWindowFocus: false,
  });
  const analyst = trpc.capitalguard.analyst.dashboard.useQuery(undefined, {
    enabled: analystMode, refetchOnWindowFocus: false, retry: false,
  });
  const analystData = analystMode && !analyst.isError && analyst.fetchStatus !== "paused" ? analyst.data : undefined;
  const signedActor = typeof user?.openId === "string" && /^telegram:\d+$/.test(user.openId) ? Number(user.openId.slice(9)) : null;
  const matchingAccount = Boolean(accountId && signedActor && snapshot.data?.authorization?.accountId === accountId
    && snapshot.data.user?.telegram_id === signedActor);
  const model = matchingAccount && !snapshot.isError && snapshot.fetchStatus !== "paused" && snapshot.data?.ok === true && Array.isArray(snapshot.data.portfolio?.positions) && snapshot.data.portfolio.positions.every(position => position && Number.isSafeInteger(position.id) && position.id > 0) && recordedUtcTimestamp(snapshot.data.as_of) !== null ? snapshot.data : null;
  const positions = model?.portfolio.positions ?? [];
  const performance = model?.performance as Record<string, unknown> | undefined;
  const snapshotPaused = snapshot.fetchStatus === "paused";
  const snapshotUnavailable = snapshot.isError || snapshotPaused;
  // A message the server marked as an owner decision (data.ownerDecision)
  // is Core's declared reason and reaches this screen verbatim: the server
  // is the trust source, so no client-side content filter may drop it for
  // containing a code-like word the owner legitimately wrote (e.g.
  // "صيانة بسبب API_LIMIT"). Only the length bound still applies. The
  // Arabic/raw-code guard applies solely to unmarked messages, where a
  // policy-read failure keeps the generic failure heading.
  const rawSnapshotErrorMessage = snapshot.isError && typeof snapshot.error?.message === "string"
    && snapshot.error.message.length > 0
    && snapshot.error.message.length <= 600 ? snapshot.error.message : null;
  const ownerDecisionReason = rawSnapshotErrorMessage
    && (snapshot.error?.data as {ownerDecision?: unknown} | undefined)?.ownerDecision === true
    ? rawSnapshotErrorMessage : null;
  const snapshotFailureReason = !ownerDecisionReason && rawSnapshotErrorMessage
    && /[\u0600-\u06ff]/.test(rawSnapshotErrorMessage)
    && !/[A-Z]{3,}_[A-Z_]+/.test(rawSnapshotErrorMessage)
    ? rawSnapshotErrorMessage : null;
  const funnel = snapshotUnavailable || model?.funnel?.error ? undefined : model?.funnel;
  // Stage B: the Web reads the same A1 Core result contract the bot/channel cards render.
  // The headline number keeps its explicit denominator, win-rate numerator, basis mix,
  // excluded rows and the not-a-capital-return assumption — never a bare percentage.
  const result = (performance?.result_contract ?? null) as {
    contract_version?: string;
    scope?: string;
    unit?: string;
    value?: string | null;
    availability?: string;
    denominator?: number;
    not_capital_return?: boolean;
    basis_mix?: Record<string, number>;
    excluded?: Record<string, number>;
    counts?: { winning?: number; losing?: number; breakeven?: number };
    win_rate_pct?: { value?: string | null; numerator?: number; denominator?: number };
    costs?: { label_ar?: string };
  } | null;
  const contract = result?.contract_version === "A1" && result.scope === "PERSONAL_CLOSED_ACTIVATED"
    && result.unit === "PRICE_RETURN_PCT" && result.not_capital_return === true ? result : null;
  const denominator = readCount(contract?.denominator);
  const measured = contract?.availability === "MEASURED" && denominator !== null && denominator > 0;
  const noSample = contract?.availability === "NO_RESULT" && denominator === 0;
  const priceReturn = measured ? percentText(contract?.value) : null;
  const wins = contract?.win_rate_pct;
  const winRate = measured && denominator !== null && wins?.denominator === denominator && typeof wins.numerator === "number"
    && Number.isSafeInteger(wins.numerator) && wins.numerator >= 0 && wins.numerator <= denominator
    ? percentText(wins.value) : null;
  // The snapshot and tracked recommendations are independent Core reads.
  const trackedItems = !recommendations.isError && recommendations.fetchStatus !== "paused" &&
    Array.isArray(recommendations.data?.items) ? recommendations.data.items : undefined;
  const stale = model != null && (snapshotUnavailable || snapshot.isFetching);
  const snapshotAge = usePositionSnapshotAge(model?.as_of);
  const completePortfolio = model !== null && model.portfolio.open_position_count === positions.length;
  const safeToReadPosition = matchingAccount && completePortfolio && online && renewedAfterOffline && snapshotAge === "fresh" && snapshot.isFetchedAfterMount
    && !snapshot.isError && snapshot.fetchStatus === "idle";
  const occurrences = new Map<number,number>();
  if (safeToReadPosition) for (const row of positions) if (row) occurrences.set(row.id,(occurrences.get(row.id) ?? 0)+1);
  const eligible = safeToReadPosition ? positions.flatMap(row => {
    const projected = riskPosition(row);
    return projected && occurrences.get(projected.id) === 1 ? [projected] : [];
  }) : [];
  const selectedPosition = ownedRisk && eligible.find(item => item.id === ownedRisk.id);
  const unchangedPosition = Boolean(ownedRisk && selectedPosition && selectedPosition.asset === ownedRisk.asset
    && selectedPosition.side === ownedRisk.side && selectedPosition.market === ownedRisk.market
    && selectedPosition.entry === ownedRisk.entry && selectedPosition.stop === ownedRisk.stop);
  React.useEffect(() => {
    if (ownedRisk || returnPosition === null) return;
    const target = document.getElementById(`owned-risk-${returnPosition}`);
    (target ?? positionHeading.current ?? workspaceHeading.current)?.focus();
    if (target || (snapshot.fetchStatus === "idle" && !snapshot.isLoading)) setReturnPosition(null);
  }, [ownedRisk,returnPosition,snapshot.fetchStatus,snapshot.isLoading,eligible.length]);
  const trackedPaused = recommendations.fetchStatus === "paused";
  const trackedRefreshing = trackedItems !== undefined && recommendations.isFetching;
  const recsNote = trackedPaused ? "قراءة التوصيات المتتبعة متوقفة مؤقتاً. ستستأنف عند عودة الاتصال."
    : recommendations.isLoading || (!trackedItems && recommendations.isFetching) ? "جارٍ تحميل حالات المتداول…"
    : !trackedItems ? "تعذر تحميل حالات المتداول الآن." : null;

  if (ownedRisk) {
    const waiting = online && (snapshot.isLoading || snapshot.isFetching);
    const message = waiting ? "جارٍ التحقق من لقطة المركز المأذونة…"
      : !online ? "لا اتصال لإعادة التحقق من المركز. لم نعرض بيانات سابقة."
      : ownerDecisionReason ? ownerDecisionReason
      : !matchingAccount || snapshot.isError ? "لا تتوفر قراءة مركز مأذونة من هذا الحساب. لم نعرض بيانات سابقة."
      : !completePortfolio || !renewedAfterOffline || snapshotAge !== "fresh" ? "لقطة المركز ناقصة أو قديمة. لم نعرض المركز أو نفترض أي رقم."
      : !unchangedPosition ? "لا يتطابق المركز مع القراءة الحالية. عُد إلى مراكزي للاختيار من جديد."
      : undefined;
    return <DashboardLayout><main dir="rtl"><OwnedPositionRisk position={ownedRisk} asOf={model?.as_of} waiting={waiting} message={message}
      onRetry={() => {if (online && accountId) void snapshot.refetch({cancelRefetch:false});}}
      onReturn={() => {setReturnPosition(ownedRisk.id);setOwnedRisk(null);}}/></main></DashboardLayout>;
  }

  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[1500px]">
    <header className="mb-4 grid gap-3 rounded-2xl border border-cyan-300/20 bg-cyan-300/[.045] p-4 sm:p-5 lg:grid-cols-[minmax(0,1fr)_auto] lg:items-start">
      <div><p className="mb-1 text-xs font-semibold text-cyan-300">مراكزي وتوصياتي</p>
        <h1 ref={workspaceHeading} tabIndex={-1} className="text-2xl font-semibold tracking-tight sm:text-3xl">لوحة اليوم</h1>
        <p className="mt-1 max-w-2xl text-xs leading-5 text-slate-300 sm:text-sm">ابدأ من آخر قراءة مسجّلة وانتقل إلى العمل الذي تريده. «اليوم» اسم نقطة البداية، لا نطاق زمني لنتائج السجل.</p>
      </div>
      <nav aria-label="وجهات لوحة اليوم" className="flex flex-wrap gap-2">
        {canCreate ? <Button asChild size="sm" className="bg-cyan-300 text-slate-950 hover:bg-cyan-200"><Link href={workspacePaths.create}>ابدأ إنشاء توصية</Link></Button> : null}
        <Button asChild size="sm" variant="outline"><Link href="/recommendations">التوصيات المتتبعة</Link></Button>
        <Button asChild size="sm" variant="outline"><a href="#my-alerts">تنبيهاتي</a></Button>
        <Button asChild size="sm" variant="outline"><a href="#my-channels" onClick={() => setManagingChannels(true)}>قنواتي ومتابعاتي</a></Button>
        <Button asChild size="sm" variant="outline"><a href="#account-record">تقارير الأداء</a></Button>
        <Button asChild size="sm" variant="outline"><a href="#closed-results" onClick={() => setShowArchive(true)}>أرشيف نتائجي المغلقة</a></Button>
        <Button asChild size="sm" variant="ghost"><Link href="/signal-discovery">اكتشاف الإشارات المنشورة</Link></Button>
      </nav>
    </header>
    <MyAlerts/>
    <TodayTracked items={trackedItems} asOf={trackedItems ? recommendations.data?.as_of : undefined} refreshing={Boolean(trackedRefreshing)} readNote={recsNote}/>
    <MyChannelFollowing open={managingChannels} onToggle={() => setManagingChannels(open => !open)}/>
    <div className="mt-3"><TodayDrafts canCreate={canCreate}/></div>
    <section id="account-record" tabIndex={-1} aria-labelledby="performance-reports-heading" className="mt-6 min-w-0 space-y-3 scroll-mt-6 rounded-2xl border border-cyan-300/20 bg-card/70 p-3 outline-none focus-visible:outline-2 focus-visible:outline-cyan-300 sm:p-5">
      <header>
        <h2 id="performance-reports-heading" className="text-xl font-semibold text-cyan-100">تقارير الأداء الموحدة</h2>
        <p className="mt-1 text-xs leading-relaxed text-slate-300">نتيجة سجل الحساب، تقرير المحلل المأذون، ونطاق التصدير في مكان واحد. لكل قراءة نطاق ومقام منفصلان؛ لا نجمع نتائجها.</p>
      </header>
      <section aria-labelledby="account-record-heading" className="space-y-2 rounded-xl border border-white/10 bg-slate-950/30 p-3">
        <h3 id="account-record-heading" className="font-semibold">ملخص سجل الحساب</h3>
        <p className="text-xs leading-relaxed text-slate-300">كل الفترة · جميع الأسواق · صفقات الحساب الشخصية الفردية. النتيجة السعريّة للصفقات المفعّلة المغلقة ذات القيمة المسجّلة؛ لا تدخل المراكز المفتوحة.</p>
        <div id="account-record-provenance" className="flex flex-wrap items-center justify-between gap-2">
          <CoreReadStamp source="قراءة المحفظة ونتيجة سجل الصفقات" time={model?.as_of} refreshing={stale}/>
          {model ? <StatusPill value={stale ? "CORE_STALE" : "CORE_LIVE"} /> : null}
        </div>
        {snapshotPaused ? <section role="status" className="mt-3 rounded-xl border border-amber-300/20 bg-amber-300/[.05] p-6 text-sm text-amber-100">قراءة المراكز متوقفة مؤقتاً. ستستأنف عند عودة الاتصال.</section> : null}
        {!snapshotPaused && snapshot.isLoading ? <section className="mt-3 rounded-xl border border-white/10 bg-card/70 p-6 text-sm text-muted-foreground">جارٍ تحميل مراكزك وتوصياتك…</section> : null}
        {!snapshotPaused && (snapshot.isError || (!snapshot.isLoading && !model)) ? <section className="mt-3 rounded-xl border border-amber-300/20 bg-amber-300/[.05] p-6"><h2 className="font-semibold text-amber-100">{ownerDecisionReason ? "عرض بيانات الحساب مقيد بقرار المالك" : "تعذر تحميل القراءة الحية"}</h2>{ownerDecisionReason ? <p className="mt-2 text-sm leading-6 text-amber-50">{ownerDecisionReason}</p> : snapshotFailureReason ? <p className="mt-2 text-sm leading-6 text-amber-50">{snapshotFailureReason}</p> : null}<p className="mt-2 text-sm leading-6 text-muted-foreground">{model ? "تعذر تحديث المراكز الآن. أرقام المراكز من آخر قراءة ناجحة وقد تكون قديمة." : "لم تُعرض أي بيانات بديلة للمراكز. يمكنك مراجعة سجلات التتبع إذا نجحت قراءتها."}</p></section> : null}
        {model ? <>
          <div className="mt-3 grid grid-cols-2 gap-2 xl:grid-cols-4 [&>div]:min-w-0 [&>div]:p-3 sm:[&>div]:p-5" aria-labelledby="account-record-heading" aria-describedby="account-record-provenance">
            <KpiCard label="مجموع نسب العائد السعري للصفقات المغلقة" value={priceReturn ?? (noSample ? "لا نتيجة مقاسة" : "غير متاح")} change={priceReturn ? `${denominator} صفقة مفعّلة مغلقة مقاسة · ليس عائد رأس المال · ${contract?.costs?.label_ar ?? "قبل الرسوم والتمويل والانزلاق — لم تُحتسب"}` : noSample ? "لا صفقات مغلقة بنتيجة مقاسة" : "النتيجة ونطاقها غير متاحين في هذه القراءة"} icon={<ArrowUpRight className="h-4 w-4" />} tone="emerald" />
            <KpiCard label="نسبة الفوز" value={winRate ?? (noSample ? "لا نتيجة مقاسة" : "غير متاح")} change={winRate ? `${wins?.numerator} من ${denominator} صفقة مفعّلة مغلقة مقاسة` : noSample ? "لا صفقات مغلقة بنتيجة مقاسة" : "النسبة أو مقامها غير متاح في هذه القراءة"} icon={<Activity className="h-4 w-4" />} tone="cyan" />
            <KpiCard label="مراكز مفتوحة" value={String(showCount(model.portfolio.open_position_count))} change={stale ? "من آخر قراءة ناجحة" : "حسب آخر تحديث"} icon={<WalletCards className="h-4 w-4" />} />
            <KpiCard label="صفقات مفعلة" value={String(showCount(funnel?.activated))} change="دورة حياة السجلات" icon={<CircleDollarSign className="h-4 w-4" />} tone="violet" />
          </div>
          <p className="text-xs leading-relaxed text-slate-300">عداد المراكز من لقطة المتابعة، ويشمل السجلات المعلّقة، وللمحلل قد يشمل توصياته غير المغلقة. ليس مقام نتيجة الحساب.</p>
          {contract ? <section className="mt-3 rounded-xl border border-white/8 bg-card/70 p-5"><SectionTitle eyebrow="نتيجة الأداء" title="أساس نتيجة الأداء" />{measured ? <div className="mt-4 grid gap-3 text-sm sm:grid-cols-2"><p className="rounded-2xl border border-white/8 bg-white/[.025] p-4">المقام: <span className="font-semibold">{denominator}</span> صفقة مفعلة مغلقة · رابحة {showCount(contract.counts?.winning)} / خاسرة {showCount(contract.counts?.losing)} / تعادل {showCount(contract.counts?.breakeven)}</p><p className="rounded-2xl border border-white/8 bg-white/[.025] p-4">الأساس: موزونة الخروجات {showCount(contract.basis_mix?.WEIGHTED_EXITS)} · آخر خروج قديم {showCount(contract.basis_mix?.LEGACY_LAST_EXIT)} · خروجات غير مكتملة {showCount(contract.basis_mix?.EXITS_INCOMPLETE)}</p></div> : <p className="mt-4 rounded-2xl border border-dashed border-white/10 p-4 text-sm text-muted-foreground">{noSample ? "لا نتيجة مقاسة بعد؛ المقام صفر صفقة مفعلة مغلقة." : "أساس النتيجة غير متاح في هذه القراءة."}</p>}<ExclusionReasons value={snapshotUnavailable ? undefined : contract.excluded}/><p className="mt-3 text-xs text-muted-foreground">مجموع نسب عائد سعري بلا رافعة؛ ليس عائد رأس مال أو محفظة؛ {contract.costs?.label_ar ?? "قبل الرسوم والتمويل والانزلاق — لم تُحتسب"}.</p></section> : null}
        </> : null}
        {(!model || !contract) && !snapshot.isLoading ? <p className="text-sm text-slate-300">أسباب الاستبعاد غير متاحة. أساس النتيجة: غير متاح.</p> : null}
        <div className="rounded-lg border border-white/10 bg-slate-950/35 p-3 text-xs leading-relaxed text-slate-300">
          <p><strong className="text-slate-100">عائد جزئي محقّق للمراكز المفتوحة: غير متاح.</strong> متابعة المراكز تعرض قراءة سعرية حية، لا نتيجة جزئية محققة أو عائداً كلياً مغلقاً.</p>
          <p className="mt-1">إذا ورد أساس «خروجات غير مكتملة» فهو وصف لقيمة مخزّنة في العينة المغلقة، لا إثبات اكتمال الخروجات.</p>
          {model ? <a href="#open-positions" className="mt-2 inline-block text-cyan-200 underline underline-offset-2">انتقل إلى لقطة المراكز</a> : null}
        </div>
      </section>
      <div className="grid items-start gap-2 lg:grid-cols-2">
        {analystMode ? <TodayAnalyst data={analystData} refreshing={analyst.isFetching} loading={analyst.isLoading || (!analystData && analyst.isFetching)}/> : <section aria-labelledby="reports-analyst-limited" className="rounded-xl border border-white/10 bg-slate-950/30 p-3"><h3 id="reports-analyst-limited" className="font-semibold">تقرير المحلل الخاص</h3><p className="mt-1 text-xs text-slate-300">غير متاح لهذا الدور من قراءة لوحة المحلل. لا يُستبدل بنتيجة سجل الحساب.</p></section>}
        <section aria-labelledby="reports-channel" className="rounded-xl border border-white/10 bg-slate-950/30 p-3">
          <h3 id="reports-channel" className="font-semibold">أداء قناة بعينها</h3>
          <p className="mt-1 text-xs leading-relaxed text-slate-300"><strong className="text-slate-100">غير متاح من قراءات Web الحالية.</strong> المتابعة وحالة النشر لا تعيدان مقام أداء قناة. لا تُنسب نتائج المحلل أو الحساب إلى قناة.</p>
        </section>
      </div>
      <section id="private-ledger" aria-labelledby="performance-export-heading" className="scroll-mt-6 rounded-xl border border-white/10 bg-slate-950/30 p-3">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div><h3 id="performance-export-heading" className="font-semibold">نطاق تصدير سجل الأداء</h3><p className="mt-1 text-xs text-slate-300">قراءة خاصة عند الطلب، بمقامها ووقت قراءتها. ليست قراءة المحفظة الحية.</p></div>
          <Button aria-expanded={showExportScope} type="button" variant="outline" onClick={() => setShowExportScope(open => !open)}>{showExportScope ? "إخفاء ملخص التصدير" : "عرض ملخص التصدير"}</Button>
        </div>
        {showExportScope ? <PrivateLedgerSummary/> : null}
      </section>
    </section>
    <ClosedResultsArchive open={showArchive} onToggle={() => setShowArchive(open => !open)}
      accountId={!authLoading && !authError ? user?.id : undefined}/>
    <FunnelLifecycle value={funnel} loading={snapshot.isLoading} time={model?.as_of} refreshing={stale}/>
    <div className="mt-6 grid gap-2"><CoreConnectionStatus/><LiveSignalStatus/></div>
    {model ? <>
      <section id="open-positions" ref={positionHeading} tabIndex={-1} className="mt-6 scroll-mt-6 rounded-3xl border border-white/8 bg-card/70 p-5"><SectionTitle eyebrow="المراكز" title={stale ? traderPositionSnapshotCopy.previousHeading : traderPositionSnapshotCopy.currentHeading} /><CoreReadStamp source="قراءة المراكز الشخصية" time={model.as_of} refreshing={stale}/>
      {eligible.length ? <div className="mt-4 grid gap-2 sm:grid-cols-2 lg:grid-cols-3">{eligible.map(position =>
        <Button key={position.id} id={`owned-risk-${position.id}`} type="button" variant="outline" className="min-h-11 justify-start whitespace-normal"
          onClick={() => {setReturnPosition(null);setOwnedRisk(position);}}>افتراضا مخاطر <bdi>{position.asset}</bdi><span className="text-xs text-muted-foreground"><bdi>{positionRefLabel(position)}</bdi></span></Button>)}</div>
        : positions.length ? <p className="mt-3 text-xs text-muted-foreground">افتراضا المخاطر غير متاحين دون لقطة حديثة ومكتملة لمركز مأذون.</p> : null}
      {positions.length === 0 ? <p className="mt-5 rounded-2xl border border-dashed border-white/10 p-5 text-sm text-muted-foreground">{stale ? "لا توجد مراكز مفتوحة في آخر قراءة ناجحة." : "لا توجد مراكز مفتوحة في القراءة الحالية."}</p> : <><p id="trader-position-measurement" className="mt-3 text-xs leading-relaxed text-muted-foreground">{traderPositionSnapshotCopy.measurementNote}</p><div className="mt-4 overflow-x-auto"><table aria-describedby="trader-position-measurement" className="w-full min-w-[760px] text-right"><thead className="text-[11px] uppercase tracking-[.12em] text-muted-foreground"><tr><th className="pb-3 font-medium">المرجع</th><th className="pb-3 font-medium">الأصل</th><th className="pb-3 font-medium">سعر الدخول</th><th className="pb-3 font-medium">{stale ? traderPositionSnapshotCopy.previousPrice : traderPositionSnapshotCopy.currentPrice}</th><th className="pb-3 font-medium">المصدر</th><th className="pb-3 font-medium">الحالة</th><th className="pb-3 font-medium">الحماية</th><th className="pb-3 text-left font-medium">{stale ? traderPositionSnapshotCopy.previousReturn : traderPositionSnapshotCopy.currentReturn}</th></tr></thead><tbody>{positions.map(position => { const direction = positionDirection(position.side); const { priceCell, pnlCell } = positionMarketCells({ price: position.live_price, pnl: position.pnl_live_pct }); return <tr key={position.id} className="border-t border-white/6 text-sm"><td className="py-4 font-mono text-xs text-slate-300"><bdi>{positionRefLabel(position)}</bdi></td><td className="py-4"><span className="font-medium">{position.asset}</span><span className={`mr-2 text-xs ${direction.tone}`}>{direction.label}</span></td><td className="py-4 text-muted-foreground">{recordedPositionPrice(position.entry)}</td><td className="py-4 text-muted-foreground">{priceCell}</td><td className="py-4 text-xs text-muted-foreground">{positionSourceLabel(position.source_type)}</td><td className="py-4"><StatusPill value={position.status}/></td><td className="py-4 text-xs text-muted-foreground">{positionProtectionLabel(position.protection)}</td>{pnlCell}</tr>; })}</tbody></table></div></>}</section>
      <section className="mt-6"><SectionTitle eyebrow={stale ? "آخر قراءة ناجحة" : "نتائج التوصيات الحالية"} title={stale ? "التوصيات المتصلة بمراكزك · آخر قراءة ناجحة" : "التوصيات المتصلة بمراكزك"} /><CoreReadStamp source="قراءة المراكز الشخصية" time={model.as_of} refreshing={stale}/>{positions.length === 0 ? <p className="mt-4 text-sm text-muted-foreground">{stale ? "لا توجد توصيات مفعلة في آخر قراءة ناجحة." : "لا توجد توصيات مفعلة لعرضها حالياً."}</p> : <div className="mt-4 grid gap-4 lg:grid-cols-3">{positions.slice(0, 3).map(position => <article key={position.id} className="rounded-3xl border border-white/8 bg-card/70 p-5"><div className="flex items-start justify-between"><div><p className="font-mono text-[11px] text-cyan-300"><bdi>{positionRefLabel(position)}</bdi></p><h3 className="mt-2 text-xl font-semibold">{position.asset}</h3></div><StatusPill value={position.status}/></div><p className={`mt-4 text-sm ${positionDirection(position.side).tone}`}>{positionDirection(position.side).label} · {positionSourceLabel(position.source_type)}</p><div className="mt-5 grid grid-cols-2 gap-3 text-xs"><div className="rounded-xl bg-white/[.04] p-3"><p className="text-muted-foreground">سعر الدخول</p><p className="mt-1 font-medium">{recordedPositionPrice(position.entry)}</p></div><div className="rounded-xl bg-white/[.04] p-3"><p className="text-muted-foreground">وقف الخسارة</p><p className="mt-1 font-medium">{recordedPositionPrice(position.stop_loss)}</p></div></div><p className="mt-4 text-xs text-muted-foreground">الأهداف: {Array.isArray(position.targets) && position.targets.length ? position.targets.map(target => recordedPositionPrice(target?.price)).join(" · ") : "غير متاح"}</p><p className="mt-2 text-xs text-muted-foreground">الحماية: {positionProtectionLabel(position.protection)}</p></article>)}</div>}</section>
    </> : null}
  </main></DashboardLayout>;
}
