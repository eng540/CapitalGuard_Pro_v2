import React from "react";
import { useAuth } from "@/_core/hooks/useAuth";
import { CoreReadStamp, TodayAnalyst, TodayDrafts, TodayTracked } from "@/components/TodayBoard";
import { canOpenWorkspace, workspacePaths } from "@shared/workspace-access";
import DashboardLayout from "@/components/DashboardLayout";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import CoreConnectionStatus from "@/components/CoreConnectionStatus";
import MyAlerts from "@/components/MyAlerts";
import LiveSignalStatus from "@/components/LiveSignalStatus";
import { KpiCard, SectionTitle, StatusPill } from "@/components/finance-ui";
import { Button } from "@/components/ui/button";
import { recordedUtcTimestamp } from "@/lib/recommendation-chart-values";
import { trpc } from "@/lib/trpc";
import { Activity, ArrowUpRight, CircleDollarSign, WalletCards } from "lucide-react";
import { Link } from "wouter";
import { publicLedgerCopy } from "@shared/arabic-user-copy.generated";

function displayMetric(value: unknown, suffix = "") {
  if (typeof value !== "number" && typeof value !== "string") return "غير متاح";
  return `${value}${suffix}`;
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

function ChannelFollowingControls() {
  const [cursors, setCursors] = React.useState([0]);
  const afterId = cursors[cursors.length - 1];
  const channels = trpc.capitalguard.channelFollowing.useQuery({ afterId });
  const change = trpc.capitalguard.setChannelFollowing.useMutation({
    onSettled: () => { void channels.refetch(); },
  });
  const page = channels.isError || channels.fetchStatus === "paused" ? undefined : channels.data;
  const next = page?.next_after_id;
  const loading = channels.isLoading || (!page && channels.isFetching);
  return <div className="mt-3 space-y-3">
    <p className="text-sm text-muted-foreground">الإيقاف يمنع متابعة الإشارات الجديدة من هذه القناة. سجلاتك ومراكزها الحالية وتنبيهاتها تبقى حتى الإغلاق.</p>
    {change.isError ? <p role="alert" className="text-sm">لم يتأكد تغيير المتابعة. تحقق من الحالة الحالية قبل إعادة المحاولة.</p> : null}
    {loading ? <WorkspaceReadState state="loading" message="جارٍ تحميل صفحة متابعة القنوات…" /> : !page ?
      <WorkspaceReadState state="failure" message="تعذر تحميل صفحة متابعة القنوات. لم تُعرض بيانات من قراءة سابقة."
        onRetry={channels.fetchStatus === "idle" ? () => { void channels.refetch({ cancelRefetch: false }); } : undefined} /> :
      page.items.length === 0 ? <WorkspaceReadState state="empty" message="لا قنوات متابعة في هذه الصفحة." /> :
      page.items.map(row => <div key={row.id} className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-white/10 p-3 text-sm">
        <span>{row.title || "قناة بلا اسم"} · {row.following ? "المتابعة مستمرة" : "المتابعة الجديدة متوقفة"}</span>
        <Button type="button" size="sm" variant="outline" disabled={change.isPending || channels.isFetching} onClick={() => change.mutate({ watchId: row.id, following: !row.following, expectedVersion: row.version })}>
          {row.following ? "إيقاف متابعة الإشارات الجديدة" : "استئناف المتابعة"}
        </Button>
      </div>)}
    <div className="flex flex-wrap gap-2">
      {cursors.length > 1 ? <Button type="button" variant="outline" disabled={change.isPending} onClick={() => setCursors(current => current[current.length - 1] === afterId ? current.slice(0, -1) : current)}>صفحة القنوات السابقة</Button> : null}
      {cursors.length > 2 ? <Button type="button" variant="ghost" disabled={change.isPending} onClick={() => setCursors([0])}>أول القنوات</Button> : null}
      {next != null && next > afterId ? <Button type="button" variant="ghost" disabled={change.isPending || channels.isFetching}
        onClick={() => setCursors(current => current[current.length - 1] === afterId ? [...current, next] : current)}>المزيد من القنوات</Button> : null}
    </div>
  </div>;
}

function PrivateLedgerSummary() {
  const view = trpc.capitalguard.privateLedgerSummary.useQuery(undefined, { refetchOnWindowFocus: false, retry: false });
  const summary = view.isError || view.fetchStatus === "paused" || recordedUtcTimestamp(view.data?.as_of_utc) === null ? undefined : view.data;
  if (view.isLoading || (!summary && view.isFetching)) {
    return <WorkspaceReadState state="loading" className="mt-3" message="جارٍ قراءة ملخص التصدير من Core…" />;
  }
  if (!summary) {
    return <WorkspaceReadState state="failure" className="mt-3" message="تعذر قراءة التصدير الكامل من Core؛ لم تُعرض أرقام جزئية."
      onRetry={() => { void view.refetch({ cancelRefetch: false }); }} />;
  }
  const { scope, outcome, row_count } = summary;
  return <div className="mt-3 space-y-2 text-sm">
    <CoreReadStamp source="ملخص تصدير السجل الخاص" time={summary.as_of_utc} refreshing={view.isFetching}/>
    <p>{scope.kind === "ANALYST_SCALAR_RECOMMENDATIONS" ? "توصياتي الفردية" : "صفقاتي الشخصية الفردية"} · كامل الفترة · جميع الأسواق</p>
    <p>صفوف النطاق: {row_count} · المقام: {outcome.denominator} مغلقة مقاسة</p>
    <p>نسبة الفوز: {outcome.win_rate_pct == null ? "لا نتيجة مقاسة" : <bdi>{outcome.win_rate_pct}%</bdi>} · رابحة {outcome.wins} · خاسرة {outcome.losses} · متعادلة {outcome.breakeven}</p>
    <p className="text-muted-foreground">المنهج: <bdi>{outcome.method}</bdi> · أساس النتيجة: عائد سعري، لا عائد رأس مال. لا تدخل الخطط المركبة والورقي والسجلات الظلية{scope.kind === "PERSONAL_SCALAR_TRADES" ? " والمراقبة خارج سجل الصفقات" : ""} في هذا النطاق.</p>
    {Object.keys(outcome.basis_mix).length ? <p>مزيج الأسس: {Object.entries(outcome.basis_mix).map(([basis, n]) => <span key={basis} className="me-3 inline-block"><bdi>{({ WEIGHTED_EXITS: "خروجات موزونة", LEGACY_LAST_EXIT: "آخر خروج قديم", EXITS_INCOMPLETE: "خروجات ناقصة" } as Record<string, string>)[basis] ?? basis}</bdi>: {n}</span>)}</p> : null}
    <p className="text-muted-foreground">لملف CSV الكامل لهذا النطاق، أرسل <bdi>/export</bdi> في محادثتك الخاصة مع البوت فقط.</p>
  </div>;
}

export default function Workspace() {
  const {user} = useAuth();
  const canCreate = canOpenWorkspace(user?.role,"create", user?.canCreateRecommendation);
  const analystMode = user?.role === "analyst";
  const [managingChannels, setManagingChannels] = React.useState(false);
  const [showExportScope, setShowExportScope] = React.useState(false);
  const snapshot = trpc.capitalguard.core.traderSnapshot.useQuery(undefined, {
    refetchInterval: 20_000,
    staleTime: 10_000,
    refetchOnWindowFocus: false,
  });
  const recommendations = trpc.capitalguard.recommendations.useQuery(undefined, {
    refetchInterval: 20_000,
    staleTime: 10_000,
    refetchOnWindowFocus: false,
  });
  const analyst = trpc.capitalguard.analyst.dashboard.useQuery(undefined, {
    enabled: analystMode, refetchOnWindowFocus: false, retry: false,
  });
  const analystData = analystMode && !analyst.isError && analyst.fetchStatus !== "paused" ? analyst.data : undefined;
  const model = !snapshot.isError && snapshot.fetchStatus !== "paused" && snapshot.data?.ok === true && Array.isArray(snapshot.data.portfolio?.positions) && recordedUtcTimestamp(snapshot.data.as_of) !== null ? snapshot.data : null;
  const positions = model?.portfolio.positions ?? [];
  const performance = model?.performance as Record<string, unknown> | undefined;
  const snapshotPaused = snapshot.fetchStatus === "paused";
  const snapshotUnavailable = snapshot.isError || snapshotPaused;
  const funnel = snapshotUnavailable || model?.funnel?.error ? undefined : model?.funnel;
  // Stage B: the Web reads the same A1 Core result contract the bot/channel cards render.
  // The headline number keeps its explicit denominator, win-rate numerator, basis mix,
  // excluded rows and the not-a-capital-return assumption — never a bare percentage.
  const contract = (performance?.result_contract ?? null) as {
    value?: string | null;
    availability?: string;
    denominator?: number;
    not_capital_return?: boolean;
    basis_mix?: Record<string, number>;
    excluded?: Record<string, number>;
    counts?: { winning?: number; losing?: number; breakeven?: number };
    win_rate_pct?: { value?: string | null; numerator?: number; denominator?: number };
  } | null;
  const denominator = typeof contract?.denominator === "number" && Number.isSafeInteger(contract.denominator) ? contract.denominator : null;
  const measured = contract?.availability === "MEASURED" && denominator !== null && denominator > 0;
  const noSample = contract?.availability === "NO_RESULT" && denominator === 0;
  const readPercentage = (value: string | null | undefined) => typeof value === "string" && value.trim() && Number.isFinite(Number(value)) ? `${value}%` : null;
  const priceReturn = measured ? readPercentage(contract?.value) : null;
  const wins = contract?.win_rate_pct;
  const winRate = measured && denominator !== null && wins?.denominator === denominator && typeof wins.numerator === "number"
    && Number.isSafeInteger(wins.numerator) && wins.numerator >= 0 && wins.numerator <= denominator
    ? readPercentage(wins.value) : null;
  // The snapshot and tracked recommendations are independent Core reads.
  const trackedItems = !recommendations.isError && recommendations.fetchStatus !== "paused" &&
    Array.isArray(recommendations.data?.items) ? recommendations.data.items : undefined;
  const stale = model != null && (snapshotUnavailable || snapshot.isFetching);
  const trackedPaused = recommendations.fetchStatus === "paused";
  const trackedRefreshing = trackedItems !== undefined && recommendations.isFetching;
  const recsNote = trackedPaused ? "قراءة التوصيات المتتبعة متوقفة مؤقتاً. ستستأنف عند عودة الاتصال."
    : recommendations.isLoading || (!trackedItems && recommendations.isFetching) ? "جارٍ تحميل حالات المتداول…"
    : !trackedItems ? "تعذر تحميل حالات المتداول الآن." : null;

  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[1500px]">
    <header className="mb-4 grid gap-3 rounded-2xl border border-cyan-300/20 bg-cyan-300/[.045] p-4 sm:p-5 lg:grid-cols-[minmax(0,1fr)_auto] lg:items-start">
      <div><p className="mb-1 text-xs font-semibold text-cyan-300">مراكزي وتوصياتي</p>
        <h1 className="text-2xl font-semibold tracking-tight sm:text-3xl">لوحة اليوم</h1>
        <p className="mt-1 max-w-2xl text-xs leading-5 text-slate-300 sm:text-sm">ابدأ من آخر قراءة مسجّلة وانتقل إلى العمل الذي تريده. «اليوم» اسم نقطة البداية، لا نطاق زمني لنتائج السجل.</p>
      </div>
      <nav aria-label="وجهات لوحة اليوم" className="flex flex-wrap gap-2">
        {canCreate ? <Button asChild size="sm" className="bg-cyan-300 text-slate-950 hover:bg-cyan-200"><Link href={workspacePaths.create}>ابدأ إنشاء توصية</Link></Button> : null}
        <Button asChild size="sm" variant="outline"><Link href="/recommendations">التوصيات المتتبعة</Link></Button>
        <Button asChild size="sm" variant="outline"><a href="#my-alerts">تنبيهاتي</a></Button>
        <Button asChild size="sm" variant="outline"><a href="#account-record">سجل الحساب</a></Button>
        <Button asChild size="sm" variant="ghost"><Link href="/signal-discovery">اكتشاف الإشارات المنشورة</Link></Button>
      </nav>
    </header>
    <MyAlerts/>
    <TodayTracked items={trackedItems} asOf={trackedItems ? recommendations.data?.as_of : undefined} refreshing={Boolean(trackedRefreshing)} readNote={recsNote}/>
    <div className={`mt-3 grid gap-3 ${analystMode ? "lg:grid-cols-2" : ""}`}>
      <TodayDrafts canCreate={canCreate}/>
      {analystMode ? <TodayAnalyst data={analystData} refreshing={analyst.isFetching} loading={analyst.isLoading || (!analystData && analyst.isFetching)}/> : null}
    </div>
    <section id="account-record" aria-labelledby="account-record-heading" className="mt-6 scroll-mt-6 rounded-2xl border border-white/10 bg-card/70 p-4">
      <h2 id="account-record-heading" className="font-semibold">ملخص سجل الحساب</h2>
      <p className="mt-1 text-xs text-slate-300">السجل الشخصي، منفصل عن سجل توصيات المحلل. النطاق والمقام كما يردان من Core.</p>
      <div id="account-record-provenance" className="mt-1"><CoreReadStamp source="قراءة المحفظة ونتيجة سجل الصفقات" time={model?.as_of} refreshing={stale}/></div>
    </section>
    {snapshotPaused ? <section role="status" className="mt-6 rounded-3xl border border-amber-300/20 bg-amber-300/[.05] p-6 text-sm text-amber-100">قراءة المراكز متوقفة مؤقتاً. ستستأنف عند عودة الاتصال.</section> : null}
    {!snapshotPaused && snapshot.isLoading ? <section className="mt-6 rounded-3xl border border-white/10 bg-card/70 p-6 text-sm text-muted-foreground">جارٍ تحميل مراكزك وتوصياتك…</section> : null}
    {!snapshotPaused && (snapshot.isError || (!snapshot.isLoading && !model)) ? <section className="mt-6 rounded-3xl border border-amber-300/20 bg-amber-300/[.05] p-6"><h2 className="font-semibold text-amber-100">تعذر تحميل القراءة الحية</h2><p className="mt-2 text-sm leading-6 text-muted-foreground">{model ? "تعذر تحديث المراكز الآن. أرقام المراكز من آخر قراءة ناجحة وقد تكون قديمة." : "لم تُعرض أي بيانات بديلة للمراكز. يمكنك مراجعة سجلات التتبع إذا نجحت قراءتها."}</p></section> : null}
    {model ? <>
      <div className="mt-3 grid gap-4 sm:grid-cols-2 xl:grid-cols-4" aria-labelledby="account-record-heading" aria-describedby="account-record-provenance">
        <KpiCard label="مراكز مفتوحة" value={String(showCount(model.portfolio.open_position_count))} change={stale ? "من آخر قراءة ناجحة" : "حسب آخر تحديث"} icon={<WalletCards className="h-4 w-4" />} />
        <KpiCard label="مجموع نسب العائد السعري للصفقات المغلقة" value={priceReturn ?? (noSample ? "لا نتيجة مقاسة" : "غير متاح")} change={priceReturn ? `${denominator} صفقة مفعّلة مغلقة مقاسة · ليس عائد رأس المال` : noSample ? "لا صفقات مغلقة بنتيجة مقاسة" : "النتيجة ونطاقها غير متاحين في هذه القراءة"} icon={<ArrowUpRight className="h-4 w-4" />} tone="emerald" />
        <KpiCard label="نسبة الفوز" value={winRate ?? (noSample ? "لا نتيجة مقاسة" : "غير متاح")} change={winRate ? `${wins?.numerator} من ${denominator} صفقة مفعّلة مغلقة مقاسة` : noSample ? "لا صفقات مغلقة بنتيجة مقاسة" : "النسبة أو مقامها غير متاح في هذه القراءة"} icon={<Activity className="h-4 w-4" />} tone="cyan" />
        <KpiCard label="صفقات مفعلة" value={String(showCount(funnel?.activated))} change="دورة حياة السجلات" icon={<CircleDollarSign className="h-4 w-4" />} tone="violet" />
      </div>
      {contract ? <section className="mt-6 rounded-3xl border border-white/8 bg-card/70 p-5"><SectionTitle eyebrow="نتيجة الأداء" title="أساس نتيجة الأداء" /><CoreReadStamp source="نتيجة سجل الصفقات" time={model.as_of} refreshing={stale}/>{measured ? <div className="mt-4 grid gap-3 text-sm sm:grid-cols-2"><p className="rounded-2xl border border-white/8 bg-white/[.025] p-4">المقام: <span className="font-semibold">{denominator}</span> صفقة مفعلة مغلقة · رابحة {showCount(contract.counts?.winning)} / خاسرة {showCount(contract.counts?.losing)} / تعادل {showCount(contract.counts?.breakeven)}</p><p className="rounded-2xl border border-white/8 bg-white/[.025] p-4">الأساس: موزونة الخروجات {showCount(contract.basis_mix?.WEIGHTED_EXITS)} · آخر خروج قديم {showCount(contract.basis_mix?.LEGACY_LAST_EXIT)} · خروجات غير مكتملة {showCount(contract.basis_mix?.EXITS_INCOMPLETE)}</p></div> : <p className="mt-4 rounded-2xl border border-dashed border-white/10 p-4 text-sm text-muted-foreground">{noSample ? "لا نتيجة مقاسة بعد؛ المقام صفر صفقة مفعلة مغلقة." : "أساس النتيجة غير متاح في هذه القراءة."}</p>}<ExclusionReasons value={snapshotUnavailable ? undefined : contract.excluded}/><p className="mt-3 text-xs text-muted-foreground">مجموع نسب عائد سعري غير مدروس الرافعة — ليس عائد رأس مال ولا محفظة.</p></section> : null}
      <section className="mt-6 rounded-3xl border border-cyan-300/15 bg-cyan-300/[.04] p-5"><div className="flex flex-wrap items-center justify-between gap-3"><div><p className="text-xs font-semibold uppercase tracking-[.16em] text-cyan-300">آخر تحديث</p><h2 className="mt-1 font-semibold">مصدر البيانات ووقت القراءة</h2></div><StatusPill value={stale ? "CORE_STALE" : "CORE_LIVE"} /></div><div className="mt-2"><CoreReadStamp source="لقطة مراكز الحساب" time={model.as_of} refreshing={stale}/></div></section>
    </> : null}
    {(!model || !contract) && !snapshot.isLoading ? <section className="mt-6 rounded-3xl border border-white/8 bg-card/70 p-5"><SectionTitle title="أسباب الاستبعاد"/><ExclusionReasons value={undefined}/></section> : null}
    <FunnelLifecycle value={funnel} loading={snapshot.isLoading} time={model?.as_of} refreshing={stale}/>
    <section id="private-ledger" className="mt-6 scroll-mt-6 rounded-3xl border border-white/10 bg-card/70 p-5">
      <SectionTitle eyebrow="سجل خاص" title="نطاق تصدير سجل الأداء" action={<Button aria-expanded={showExportScope} type="button" variant="outline" onClick={() => setShowExportScope(open => !open)}>{showExportScope ? "إخفاء ملخص التصدير" : "عرض ملخص التصدير"}</Button>}/>
      {showExportScope ? <PrivateLedgerSummary/> : null}
    </section>
    <div className="mt-6 grid gap-2"><CoreConnectionStatus/><LiveSignalStatus/></div>
    <section className="mt-6 rounded-3xl border border-white/10 bg-card/70 p-5">
      <SectionTitle eyebrow="متابعة" title="متابعة القنوات" action={<Button aria-expanded={managingChannels} type="button" variant="outline" onClick={() => setManagingChannels(open => !open)}>{managingChannels ? "إخفاء المتابعة" : "إدارة متابعة القنوات"}</Button>}/>
      {managingChannels ? <ChannelFollowingControls/> : null}
    </section>
    {model ? <>
      <section className="mt-6 rounded-3xl border border-white/8 bg-card/70 p-5"><SectionTitle eyebrow="المراكز" title={stale ? "المراكز الشخصية · آخر قراءة ناجحة" : "المراكز الشخصية الحية"} /><CoreReadStamp source="قراءة المراكز الشخصية" time={model.as_of} refreshing={stale}/>{positions.length === 0 ? <p className="mt-5 rounded-2xl border border-dashed border-white/10 p-5 text-sm text-muted-foreground">{stale ? "لا توجد مراكز مفتوحة في آخر قراءة ناجحة." : "لا توجد مراكز مفتوحة في القراءة الحالية."}</p> : <div className="mt-4 overflow-x-auto"><table className="w-full min-w-[760px] text-right"><thead className="text-[11px] uppercase tracking-[.12em] text-muted-foreground"><tr><th className="pb-3 font-medium">المرجع</th><th className="pb-3 font-medium">الأصل</th><th className="pb-3 font-medium">سعر الدخول</th><th className="pb-3 font-medium">{stale ? "السعر (آخر قراءة ناجحة)" : "السعر الحي"}</th><th className="pb-3 font-medium">المصدر</th><th className="pb-3 font-medium">الحالة</th><th className="pb-3 font-medium">الحماية</th><th className="pb-3 text-left font-medium">{stale ? "PnL (آخر قراءة ناجحة)" : "PnL حي"}</th></tr></thead><tbody>{positions.map(position => { const direction = positionDirection(position.side); const { priceCell, pnlCell } = positionMarketCells({ price: position.live_price, pnl: position.pnl_live_pct }); return <tr key={position.id} className="border-t border-white/6 text-sm"><td className="py-4 font-mono text-xs text-slate-300">UT-{position.id}</td><td className="py-4"><span className="font-medium">{position.asset}</span><span className={`mr-2 text-xs ${direction.tone}`}>{direction.label}</span></td><td className="py-4 text-muted-foreground">{recordedPositionPrice(position.entry)}</td><td className="py-4 text-muted-foreground">{priceCell}</td><td className="py-4 text-xs text-muted-foreground">{positionSourceLabel(position.source_type)}</td><td className="py-4"><StatusPill value={position.status}/></td><td className="py-4 text-xs text-muted-foreground">{positionProtectionLabel(position.protection)}</td>{pnlCell}</tr>; })}</tbody></table></div>}</section>
      <section className="mt-6"><SectionTitle eyebrow={stale ? "آخر قراءة ناجحة" : "نتائج التوصيات الحالية"} title={stale ? "التوصيات المتصلة بمراكزك · آخر قراءة ناجحة" : "التوصيات المتصلة بمراكزك"} /><CoreReadStamp source="قراءة المراكز الشخصية" time={model.as_of} refreshing={stale}/>{positions.length === 0 ? <p className="mt-4 text-sm text-muted-foreground">{stale ? "لا توجد توصيات مفعلة في آخر قراءة ناجحة." : "لا توجد توصيات مفعلة لعرضها حالياً."}</p> : <div className="mt-4 grid gap-4 lg:grid-cols-3">{positions.slice(0, 3).map(position => <article key={position.id} className="rounded-3xl border border-white/8 bg-card/70 p-5"><div className="flex items-start justify-between"><div><p className="font-mono text-[11px] text-cyan-300">UT-{position.id}</p><h3 className="mt-2 text-xl font-semibold">{position.asset}</h3></div><StatusPill value={position.status}/></div><p className={`mt-4 text-sm ${positionDirection(position.side).tone}`}>{positionDirection(position.side).label} · {positionSourceLabel(position.source_type)}</p><div className="mt-5 grid grid-cols-2 gap-3 text-xs"><div className="rounded-xl bg-white/[.04] p-3"><p className="text-muted-foreground">سعر الدخول</p><p className="mt-1 font-medium">{recordedPositionPrice(position.entry)}</p></div><div className="rounded-xl bg-white/[.04] p-3"><p className="text-muted-foreground">وقف الخسارة</p><p className="mt-1 font-medium">{recordedPositionPrice(position.stop_loss)}</p></div></div><p className="mt-4 text-xs text-muted-foreground">الأهداف: {Array.isArray(position.targets) && position.targets.length ? position.targets.map(target => recordedPositionPrice(target?.price)).join(" · ") : "غير متاح"}</p><p className="mt-2 text-xs text-muted-foreground">الحماية: {positionProtectionLabel(position.protection)}</p></article>)}</div>}</section>
    </> : null}
  </main></DashboardLayout>;
}
