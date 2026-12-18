import React from "react";
import DashboardLayout from "@/components/DashboardLayout";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import CoreConnectionStatus from "@/components/CoreConnectionStatus";
import LiveSignalStatus from "@/components/LiveSignalStatus";
import { KpiCard, SectionTitle, StatusPill } from "@/components/finance-ui";
import { Button } from "@/components/ui/button";
import { trpc } from "@/lib/trpc";
import { userTradeEventCopy } from "@/lib/user-trade-event-copy";
import { Activity, ArrowUpRight, ChevronLeft, CircleDollarSign, WalletCards } from "lucide-react";
import { Link } from "wouter";
import { publicLedgerCopy } from "@shared/arabic-user-copy.generated";

type TraderRecommendation = {
  public_ref: string;
  display_ref: string;
  asset: string;
  side: string;
  status: string;
  timeline: Array<{ event_type: string; event_timestamp: string }>;
};

function trackedRecommendationHref(publicRef: string) {
  return `/recommendations?ref=${encodeURIComponent(publicRef)}`;
}

const lifecycleCopy: Record<string, { label: string; className: string; detail: string }> = {
  WATCHLIST: { label: "قيد المتابعة", className: "text-slate-200", detail: "لم تدخل الصفقة السوق بعد؛ يمكن إلغاء التتبع بلا سعر خروج أو PnL." },
  PENDING_ACTIVATION: { label: "بانتظار التفعيل", className: "text-amber-200", detail: "الأمر لم يتفعل بعد؛ لا يعامل كصفقة مغلقة." },
  ACTIVATED: { label: "مفعلة", className: "text-cyan-200", detail: "الصفقة دخلت السوق؛ الإغلاق اليدوي، إن طُلب، يعتمد على سعر Core الموثوق." },
  CLOSED: { label: "مغلقة", className: "text-emerald-200", detail: "سجل طرفي للقراءة فقط؛ لا يظهر إجراء إغلاق مكرر." },
  CANCELLED: { label: "أُلغي التتبع", className: "text-slate-300", detail: "أُلغي الأمر أو التتبع المعلق بلا سعر خروج أو PnL." },
};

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

function FunnelLifecycle({ value, loading }: { value: Record<string, unknown> | undefined; loading: boolean }) {
  const logged = readCount(value?.total_logged);
  const activated = readCount(value?.activated);
  const closed = readCount(value?.closed_activated);
  const rate = (reported: unknown, numerator: number | null, denominator: number | null, from: string, to: string) =>
    typeof reported === "number" && Number.isFinite(reported) && reported >= 0 && reported <= 100 &&
    numerator !== null && denominator !== null && denominator > 0 && numerator <= denominator
      ? `${reported}% · ${numerator} ${to} من ${denominator} ${from}` : "غير متاح";
  return <section aria-label="مراحل دورة حياة السجلات" className="mt-6 rounded-3xl border border-white/8 bg-card/70 p-5">
    <SectionTitle title="مراحل دورة حياة السجلات"/>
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
  const count = rows?.reduce((sum, [, number]) => sum + (readCount(number) ?? NaN), 0);
  if (count === undefined || !Number.isSafeInteger(count)) return <p className="mt-3 text-xs text-muted-foreground">أسباب الاستبعاد غير متاحة في هذه القراءة.</p>;
  if (!count) return <p className="mt-3 text-xs text-muted-foreground">لا استبعادات مسجلة في هذه القراءة.</p>;
  return <div className="mt-3 text-xs text-muted-foreground"><p>مستبعدة بلا نتيجة مقاسة: {count} — لا تدخل المقام.</p>
    <ul className="mt-2 list-inside list-disc">{rows?.filter(([, number]) => (readCount(number) ?? 0) > 0).map(([reason, number]) => {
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
  const summary = view.isError || view.fetchStatus === "paused" ? undefined : view.data;
  if (view.isLoading || (!summary && view.isFetching)) {
    return <WorkspaceReadState state="loading" className="mt-3" message="جارٍ قراءة ملخص التصدير من Core…" />;
  }
  if (!summary) {
    return <WorkspaceReadState state="failure" className="mt-3" message="تعذر قراءة التصدير الكامل من Core؛ لم تُعرض أرقام جزئية."
      onRetry={() => { void view.refetch({ cancelRefetch: false }); }} />;
  }
  const { scope, outcome, row_count } = summary;
  return <div className="mt-3 space-y-2 text-sm">
    <p>{scope.kind === "ANALYST_SCALAR_RECOMMENDATIONS" ? "توصياتي الفردية" : "صفقاتي الشخصية الفردية"} · كامل الفترة · جميع الأسواق</p>
    <p>صفوف النطاق: {row_count} · المقام: {outcome.denominator} مغلقة مقاسة</p>
    <p>نسبة الفوز: {outcome.win_rate_pct == null ? "لا نتيجة مقاسة" : <bdi>{outcome.win_rate_pct}%</bdi>} · رابحة {outcome.wins} · خاسرة {outcome.losses} · متعادلة {outcome.breakeven}</p>
    <p className="text-muted-foreground">المنهج: <bdi>{outcome.method}</bdi> · أساس النتيجة: عائد سعري، لا عائد رأس مال. لا تدخل الخطط المركبة والورقي والسجلات الظلية{scope.kind === "PERSONAL_SCALAR_TRADES" ? " والمراقبة خارج سجل الصفقات" : ""} في هذا النطاق.</p>
    {Object.keys(outcome.basis_mix).length ? <p>مزيج الأسس: {Object.entries(outcome.basis_mix).map(([basis, n]) => <span key={basis} className="me-3 inline-block"><bdi>{({ WEIGHTED_EXITS: "خروجات موزونة", LEGACY_LAST_EXIT: "آخر خروج قديم", EXITS_INCOMPLETE: "خروجات ناقصة" } as Record<string, string>)[basis] ?? basis}</bdi>: {n}</span>)}</p> : null}
    <p className="text-muted-foreground">لقطة Core: <bdi>{summary.as_of_utc}</bdi></p>
    <p className="text-muted-foreground">لملف CSV الكامل لهذا النطاق، أرسل <bdi>/export</bdi> في محادثتك الخاصة مع البوت فقط. <Link href="/analysts" className="text-cyan-200 underline">ملفات المحللين والمقارنة</Link></p>
  </div>;
}

export default function Workspace() {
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
  const model = !snapshot.isError && snapshot.fetchStatus !== "paused" && snapshot.data?.ok === true ? snapshot.data : null;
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
  const trackedItems = !recommendations.isError && recommendations.fetchStatus !== "paused" ? recommendations.data?.items : undefined;
  const traderItems = (trackedItems ?? []) as TraderRecommendation[];
  const lifecycleCounts = traderItems.reduce<Record<string, number>>((counts, item) => ({ ...counts, [item.status]: (counts[item.status] ?? 0) + 1 }), {});
  const recentEvents = traderItems.flatMap(item => item.timeline.map(event => ({ ...event, publicRef: item.public_ref, displayRef: item.display_ref, asset: item.asset, status: item.status }))).sort((left, right) => right.event_timestamp.localeCompare(left.event_timestamp)).slice(0, 6);
  const stale = model != null && (snapshotUnavailable || snapshot.isFetching);
  const trackedPaused = recommendations.fetchStatus === "paused";
  const trackedRefreshing = trackedItems !== undefined && recommendations.isFetching;
  const recsNote = trackedPaused ? "قراءة التوصيات المتتبعة متوقفة مؤقتاً. ستستأنف عند عودة الاتصال."
    : recommendations.isLoading || (!trackedItems && recommendations.isFetching) ? "جارٍ تحميل حالات المتداول…"
    : !trackedItems ? "تعذر تحميل حالات المتداول الآن." : null;
  const recsPlaceholder = <p className="mt-4 rounded-2xl border border-white/10 p-4 text-sm text-muted-foreground">{recsNote}</p>;
  const attentionItems = traderItems.filter(item => ["ACTIVATED", "PENDING_ACTIVATION", "WATCHLIST"].includes(item.status));

  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[1500px]">
    <header className="mb-8 flex flex-col justify-between gap-5 lg:flex-row lg:items-end"><div><p className="mb-2 text-xs font-semibold uppercase tracking-[.2em] text-cyan-300">المحفظة</p><h1 className="text-3xl font-semibold tracking-tight">{stale ? "مراكزي وتوصياتي · آخر قراءة ناجحة" : "مراكزي وتوصياتي"}</h1><p className="mt-2 max-w-2xl text-sm leading-6 text-muted-foreground">{stale ? "أرقام المراكز من آخر قراءة ناجحة وقد تكون قديمة." : "ابدأ بما يحتاج قرارًا الآن، ثم راجع مراكزك وسجل الأحداث. تُقرأ المراكز والسجلات من Core كلٌّ على حدة."}</p></div><div className="flex gap-3"><Button variant="outline" className="border-white/10 bg-white/[.03]" asChild></Button><Button className="bg-cyan-400 text-slate-950 hover:bg-cyan-300" asChild><Link href="/recommendations">استكشاف التوصيات <ChevronLeft className="mr-1 h-4 w-4" /></Link></Button></div></header>
    <CoreConnectionStatus />
    <LiveSignalStatus />
    <section className="mt-6 rounded-3xl border border-white/10 bg-card/70 p-5" aria-labelledby="analyst-directory-heading">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 id="analyst-directory-heading" className="font-semibold">ملفات المحللين</h2>
          <p className="mt-1 text-sm text-muted-foreground">قارن الأداء في السوق والفترة نفسيهما، حسب ما يحق لك الاطلاع عليه.</p>
        </div>
        <div className="flex flex-wrap gap-2"><Button asChild variant="outline"><Link href="/analysts">ملفات المحللين والمقارنة</Link></Button><Button asChild variant="outline"><Link href="/signal-discovery">اكتشاف الإشارات المنشورة</Link></Button></div>
      </div>
    </section>
    <section className="mt-6 rounded-3xl border border-white/10 bg-card/70 p-5">
      <SectionTitle eyebrow="متابعة" title="متابعة القنوات" action={<Button aria-expanded={managingChannels} type="button" variant="outline" onClick={() => setManagingChannels(open => !open)}>{managingChannels ? "إخفاء المتابعة" : "إدارة متابعة القنوات"}</Button>}/>
      {managingChannels ? <ChannelFollowingControls/> : null}
    </section>
    <section className="mt-6 rounded-3xl border border-white/10 bg-card/70 p-5">
      <SectionTitle eyebrow="سجل خاص" title="نطاق تصدير سجل الأداء" action={<Button aria-expanded={showExportScope} type="button" variant="outline" onClick={() => setShowExportScope(open => !open)}>{showExportScope ? "إخفاء ملخص التصدير" : "عرض ملخص التصدير"}</Button>}/>
      {showExportScope ? <PrivateLedgerSummary/> : null}
    </section>
    {snapshotPaused ? <section role="status" className="mt-6 rounded-3xl border border-amber-300/20 bg-amber-300/[.05] p-6 text-sm text-amber-100">قراءة المراكز متوقفة مؤقتاً. ستستأنف عند عودة الاتصال.</section> : null}
    {!snapshotPaused && snapshot.isLoading ? <section className="mt-6 rounded-3xl border border-white/10 bg-card/70 p-6 text-sm text-muted-foreground">جارٍ تحميل مراكزك وتوصياتك…</section> : null}
    {!snapshotPaused && (snapshot.isError || (!snapshot.isLoading && !model)) ? <section className="mt-6 rounded-3xl border border-amber-300/20 bg-amber-300/[.05] p-6"><h2 className="font-semibold text-amber-100">تعذر تحميل القراءة الحية</h2><p className="mt-2 text-sm leading-6 text-muted-foreground">{model ? "تعذر تحديث المراكز الآن. أرقام المراكز من آخر قراءة ناجحة وقد تكون قديمة." : "لم تُعرض أي بيانات بديلة للمراكز. يمكنك مراجعة سجلات التتبع إذا نجحت قراءتها."}</p></section> : null}
      <section className="mt-6 rounded-3xl border border-amber-300/15 bg-amber-300/[.035] p-5"><SectionTitle eyebrow={trackedRefreshing ? "آخر قراءة ناجحة" : recsNote ? undefined : "الآن"} title="ما يحتاج انتباهك" action={<Link href="/recommendations" className="text-xs text-cyan-300 hover:text-cyan-200">عرض التوصيات المتتبعة</Link>} />{recsNote ? recsPlaceholder : attentionItems.length === 0 ? <p className="rounded-2xl border border-dashed border-white/10 p-4 text-sm text-muted-foreground">{trackedRefreshing ? "لم تُظهر آخر قراءة ناجحة توصيات مفتوحة أو معلقة تحتاج قرارًا." : "لا توجد توصيات مفتوحة أو معلقة تحتاج قرارًا الآن."}</p> : <div className="grid gap-3 md:grid-cols-3">{attentionItems.slice(0, 3).map(item => { const copy = lifecycleCopy[item.status] ?? lifecycleCopy.WATCHLIST; return <Link key={item.public_ref} href={trackedRecommendationHref(item.public_ref)} className="rounded-2xl border border-amber-300/15 bg-white/[.025] p-4 transition hover:border-cyan-300/35"><div className="flex items-center justify-between gap-3"><span className="font-medium">{item.asset}</span><StatusPill value={item.status} /></div><p className="mt-3 text-xs leading-5 text-muted-foreground">{copy.detail}</p><span className="mt-3 inline-flex items-center text-xs text-cyan-300">عرض سجل الأحداث <ChevronLeft className="mr-1 h-3.5 w-3.5" /></span></Link>; })}</div>}</section>
    {model ? <>
      <div className="mt-6 grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <KpiCard label="مراكز مفتوحة" value={String(model.portfolio.open_position_count)} change={stale ? "من آخر قراءة ناجحة" : "حسب آخر تحديث"} icon={<WalletCards className="h-4 w-4" />} />
        <KpiCard label="مجموع نسب العائد السعري للصفقات المغلقة" value={priceReturn ?? (noSample ? "لا نتيجة مقاسة" : "غير متاح")} change={priceReturn ? `${denominator} صفقة مفعّلة مغلقة مقاسة · ليس عائد رأس المال` : noSample ? "لا صفقات مغلقة بنتيجة مقاسة" : "النتيجة ونطاقها غير متاحين في هذه القراءة"} icon={<ArrowUpRight className="h-4 w-4" />} tone="emerald" />
        <KpiCard label="نسبة الفوز" value={winRate ?? (noSample ? "لا نتيجة مقاسة" : "غير متاح")} change={winRate ? `${wins?.numerator} من ${denominator} صفقة مفعّلة مغلقة مقاسة` : noSample ? "لا صفقات مغلقة بنتيجة مقاسة" : "النسبة أو مقامها غير متاح في هذه القراءة"} icon={<Activity className="h-4 w-4" />} tone="cyan" />
        <KpiCard label="صفقات مفعلة" value={String(showCount(funnel?.activated))} change="دورة حياة السجلات" icon={<CircleDollarSign className="h-4 w-4" />} tone="violet" />
      </div>
      {contract ? <section className="mt-6 rounded-3xl border border-white/8 bg-card/70 p-5"><SectionTitle eyebrow="نتيجة الأداء" title="أساس نتيجة الأداء" />{measured ? <div className="mt-4 grid gap-3 text-sm sm:grid-cols-2"><p className="rounded-2xl border border-white/8 bg-white/[.025] p-4">المقام: <span className="font-semibold">{denominator}</span> صفقة مفعلة مغلقة · رابحة {showCount(contract.counts?.winning)} / خاسرة {showCount(contract.counts?.losing)} / تعادل {showCount(contract.counts?.breakeven)}</p><p className="rounded-2xl border border-white/8 bg-white/[.025] p-4">الأساس: موزونة الخروجات {showCount(contract.basis_mix?.WEIGHTED_EXITS)} · آخر خروج قديم {showCount(contract.basis_mix?.LEGACY_LAST_EXIT)} · خروجات غير مكتملة {showCount(contract.basis_mix?.EXITS_INCOMPLETE)}</p></div> : <p className="mt-4 rounded-2xl border border-dashed border-white/10 p-4 text-sm text-muted-foreground">{noSample ? "لا نتيجة مقاسة بعد؛ المقام صفر صفقة مفعلة مغلقة." : "أساس النتيجة غير متاح في هذه القراءة."}</p>}<ExclusionReasons value={snapshotUnavailable ? undefined : contract.excluded}/><p className="mt-3 text-xs text-muted-foreground">مجموع نسب عائد سعري غير مدروس الرافعة — ليس عائد رأس مال ولا محفظة.</p></section> : null}
      <section className="mt-6 rounded-3xl border border-cyan-300/15 bg-cyan-300/[.04] p-5"><div className="flex flex-wrap items-center justify-between gap-3"><div><p className="text-xs font-semibold uppercase tracking-[.16em] text-cyan-300">آخر تحديث</p><h2 className="mt-1 font-semibold">مصدر البيانات ووقت القراءة</h2></div><StatusPill value={stale ? "CORE_STALE" : "CORE_LIVE"} /></div><p className="mt-3 text-sm text-muted-foreground">آخر تحديث: {model.as_of ? new Date(model.as_of).toLocaleString("ar-SA") : "غير متاح"}. تُقرأ البيانات خادمياً من Core ولا تُكرر في قاعدة Web.</p></section>
    </> : null}
    {(!model || !contract) && !snapshot.isLoading ? <section className="mt-6 rounded-3xl border border-white/8 bg-card/70 p-5"><SectionTitle title="أسباب الاستبعاد"/><ExclusionReasons value={undefined}/></section> : null}
    <FunnelLifecycle value={funnel} loading={snapshot.isLoading}/>
      <section className="mt-6 grid gap-4 lg:grid-cols-[1.15fr_.85fr]"><article className="rounded-3xl border border-white/8 bg-card/70 p-5"><SectionTitle eyebrow="حالة المتابعة" title="حالات سجلاتك" action={<Link href="/recommendations" className="text-xs text-cyan-300 hover:text-cyan-200">عرض التفاصيل</Link>} />{recommendations.isLoading ? <p className="mt-4 text-sm text-muted-foreground">جارٍ تحميل حالات UserTrade من Core…</p> : !trackedItems ? <p className="mt-4 rounded-2xl border border-amber-300/20 bg-amber-300/[.05] p-4 text-sm text-amber-100">تعذر تحميل حالات المتداول الآن. لم نعرض أي بيانات بديلة.</p> : <div className="mt-4 grid gap-2 sm:grid-cols-2">{Object.entries(lifecycleCopy).map(([status, copy]) => <div key={status} className="rounded-2xl border border-white/8 bg-white/[.025] p-3"><div className="flex items-center justify-between gap-3"><p className={`text-sm font-semibold ${copy.className}`}>{copy.label}</p><span className="font-mono text-sm">{lifecycleCounts[status] ?? 0}</span></div><p className="mt-2 text-xs leading-5 text-muted-foreground">{copy.detail}</p></div>)}</div>}</article><article aria-labelledby="workspace-read-alerts" className="rounded-3xl border border-white/8 bg-card/70 p-5"><p className="text-xs font-semibold text-cyan-300">تنبيهات المتابعة</p><h2 id="workspace-read-alerts" className="mt-1 font-semibold">تنبيهات القراءة الحالية</h2>{recommendations.isLoading ? <p className="mt-4 text-sm">جارٍ تحميل تنبيهات القراءة…</p> : !trackedItems ? <p className="mt-4 text-sm">تنبيهات القراءة غير متاحة. لم تُعرض نتائج بديلة.</p> : attentionItems.length === 0 ? <p className="mt-4 rounded-2xl border border-dashed border-white/10 p-4 text-sm text-muted-foreground">لا توجد حالياً سجلات مفتوحة أو معلقة تحتاج متابعة.</p> : <div className="mt-4 space-y-2">{attentionItems.slice(0, 3).map(item => { const copy = lifecycleCopy[item.status] ?? lifecycleCopy.WATCHLIST; return <Link key={item.public_ref} href={trackedRecommendationHref(item.public_ref)} className="block rounded-2xl border border-white/8 bg-white/[.025] p-3 transition hover:border-cyan-300/30"><div className="flex items-center justify-between gap-3"><p className="font-medium">{item.asset}</p><span className={`text-xs font-semibold ${copy.className}`}>{copy.label}</span></div><p className="mt-1 text-xs text-muted-foreground">{copy.detail}</p></Link>; })}</div>}</article></section>
      <section className="mt-6 rounded-3xl border border-white/8 bg-card/70 p-5"><SectionTitle eyebrow={trackedRefreshing ? "آخر قراءة ناجحة" : "سجل الأحداث"} title="أحدث أحداثك" action={<Link href="/recommendations" className="text-xs text-cyan-300 hover:text-cyan-200">التوصيات المتتبعة</Link>} />{recsNote ? recsPlaceholder : recentEvents.length === 0 ? <p className="mt-4 rounded-2xl border border-dashed border-white/10 p-5 text-sm text-muted-foreground">{trackedRefreshing ? "لا توجد أحداث متاحة في آخر قراءة ناجحة." : "لا توجد أحداث متاحة في القراءة الحالية."}</p> : <ol className="mt-4 space-y-2">{recentEvents.map(event => { const copy = userTradeEventCopy(event.event_type); return <li key={`${event.publicRef}-${event.event_type}-${event.event_timestamp}`} className="flex items-start justify-between gap-4 rounded-2xl border border-white/8 bg-white/[.025] p-3"><div><p className="text-sm font-medium">{copy.label} · {event.asset}</p><p className="mt-1 text-xs text-muted-foreground">{copy.source} · {copy.detail}</p><Link href={trackedRecommendationHref(event.publicRef)} className="mt-1 inline-block font-mono text-[11px] text-cyan-300 underline underline-offset-2 hover:text-cyan-200"><bdi>{event.displayRef}</bdi></Link></div><time className="shrink-0 text-xs text-muted-foreground">{new Date(event.event_timestamp).toLocaleString("ar-SA")}</time></li>; })}</ol>}</section>
    {model ? <>
      <section className="mt-6 rounded-3xl border border-white/8 bg-card/70 p-5"><SectionTitle eyebrow="المراكز" title={stale ? "المراكز الشخصية · آخر قراءة ناجحة" : "المراكز الشخصية الحية"} action={<Link href="/recommendations" className="text-xs text-cyan-300 hover:text-cyan-200">كل الصفقات</Link>} />{positions.length === 0 ? <p className="mt-5 rounded-2xl border border-dashed border-white/10 p-5 text-sm text-muted-foreground">{stale ? "لا توجد مراكز مفتوحة في آخر قراءة ناجحة." : "لا توجد مراكز مفتوحة في القراءة الحالية."}</p> : <div className="mt-4 overflow-x-auto"><table className="w-full min-w-[760px] text-right"><thead className="text-[11px] uppercase tracking-[.12em] text-muted-foreground"><tr><th className="pb-3 font-medium">المرجع</th><th className="pb-3 font-medium">الأصل</th><th className="pb-3 font-medium">سعر الدخول</th><th className="pb-3 font-medium">{stale ? "السعر (آخر قراءة ناجحة)" : "السعر الحي"}</th><th className="pb-3 font-medium">المصدر</th><th className="pb-3 font-medium">الحالة</th><th className="pb-3 font-medium">الحماية</th><th className="pb-3 text-left font-medium">{stale ? "PnL (آخر قراءة ناجحة)" : "PnL حي"}</th></tr></thead><tbody>{positions.map(position => { const direction = positionDirection(position.side); const { priceCell, pnlCell } = positionMarketCells({ price: position.live_price, pnl: position.pnl_live_pct }); return <tr key={position.id} className="border-t border-white/6 text-sm"><td className="py-4 font-mono text-xs text-slate-300">UT-{position.id}</td><td className="py-4"><span className="font-medium">{position.asset}</span><span className={`mr-2 text-xs ${direction.tone}`}>{direction.label}</span></td><td className="py-4 text-muted-foreground">{recordedPositionPrice(position.entry)}</td><td className="py-4 text-muted-foreground">{priceCell}</td><td className="py-4 text-xs text-muted-foreground">{positionSourceLabel(position.source_type)}</td><td className="py-4"><StatusPill value={position.status}/></td><td className="py-4 text-xs text-muted-foreground">{positionProtectionLabel(position.protection)}</td>{pnlCell}</tr>; })}</tbody></table></div>}</section>
      <section className="mt-6"><SectionTitle eyebrow={stale ? "آخر قراءة ناجحة" : "نتائج التوصيات الحالية"} title={stale ? "التوصيات المتصلة بمراكزك · آخر قراءة ناجحة" : "التوصيات المتصلة بمراكزك"} />{positions.length === 0 ? <p className="mt-4 text-sm text-muted-foreground">{stale ? "لا توجد توصيات مفعلة في آخر قراءة ناجحة." : "لا توجد توصيات مفعلة لعرضها حالياً."}</p> : <div className="mt-4 grid gap-4 lg:grid-cols-3">{positions.slice(0, 3).map(position => <article key={position.id} className="rounded-3xl border border-white/8 bg-card/70 p-5"><div className="flex items-start justify-between"><div><p className="font-mono text-[11px] text-cyan-300">UT-{position.id}</p><h3 className="mt-2 text-xl font-semibold">{position.asset}</h3></div><StatusPill value={position.status}/></div><p className={`mt-4 text-sm ${positionDirection(position.side).tone}`}>{positionDirection(position.side).label} · {positionSourceLabel(position.source_type)}</p><div className="mt-5 grid grid-cols-2 gap-3 text-xs"><div className="rounded-xl bg-white/[.04] p-3"><p className="text-muted-foreground">سعر الدخول</p><p className="mt-1 font-medium">{recordedPositionPrice(position.entry)}</p></div><div className="rounded-xl bg-white/[.04] p-3"><p className="text-muted-foreground">وقف الخسارة</p><p className="mt-1 font-medium">{recordedPositionPrice(position.stop_loss)}</p></div></div><p className="mt-4 text-xs text-muted-foreground">الأهداف: {Array.isArray(position.targets) && position.targets.length ? position.targets.map(target => recordedPositionPrice(target?.price)).join(" · ") : "غير متاح"}</p><p className="mt-2 text-xs text-muted-foreground">الحماية: {positionProtectionLabel(position.protection)}</p></article>)}</div>}</section>
    </> : null}
  </main></DashboardLayout>;
}
