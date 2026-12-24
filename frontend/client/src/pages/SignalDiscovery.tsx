import React, { useState } from "react";
import DashboardLayout from "@/components/DashboardLayout";
import { SectionTitle } from "@/components/finance-ui";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { Button } from "@/components/ui/button";
import { trpc } from "@/lib/trpc";
import { useAuth } from "@/_core/hooks/useAuth";
import { canOpenWorkspace } from "@shared/workspace-access";
import { usePrivateReadOnline } from "@/lib/private-read-online";
import { adenTime, facePct, faceSide, faceStatus, COSTS_LABEL_AR, ADEN_TIME_LABEL_AR } from "@/lib/face";
import type { CoreSignalDiscoveryItem } from "../../../server/core-adapter";
import { Link } from "wouter";

// Discovery without a minimum-return filter: filtering by return trains
// winner-picking and contradicts the record's honesty. Proof/comparison
// surfaces stay internal (post-launch); the face opens the layered record.
export default function SignalDiscovery() {
  const auth = useAuth();
  return <DiscoveryWorkspace key={auth.user ? `${auth.user.id}:${auth.user.openId}` : "unverified"} auth={auth}/>;
}

function DiscoveryWorkspace({ auth }: { auth: ReturnType<typeof useAuth> }) {
  const online = usePrivateReadOnline();
  const [asset, setAsset] = useState("");
  const [windowDays, setWindowDays] = useState("30");
  const [filters, setFilters] = useState<{ asset?: string; windowDays: number }>({ windowDays: 30 });
  const allowed = Boolean(!auth.loading && !auth.error && auth.user && canOpenWorkspace(auth.user.role, "analysts"));
  const draft = { asset: asset.trim().toUpperCase() || undefined, windowDays: Number(windowDays) };
  const hasUnappliedFilters = draft.asset !== filters.asset || draft.windowDays !== filters.windowDays;
  const signals = trpc.capitalguard.signalDiscovery.useQuery(
    { ...filters, approvedScopeOnly: true },
    { gcTime: 0, refetchOnMount: "always", refetchOnWindowFocus: false, enabled: allowed && online });
  const coverage = signals.data?.coverage;
  const examined = coverage?.examined_count;
  const items = signals.data?.items;
  const ready = allowed && !signals.isError && signals.fetchStatus !== "paused"
    && coverage?.scope === "APPROVED_PUBLISHED_ONLY"
    && typeof examined === "number" && Number.isSafeInteger(examined) && examined >= 0
    && Array.isArray(items) && signals.data?.window_days === filters.windowDays;
  const shown = ready ? items.filter(item => !filters.asset || item.asset.toUpperCase() === filters.asset) : [];

  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[1280px]">
    <header className="mb-8"><h1 className="text-3xl font-semibold">اكتشاف الإشارات المنشورة</h1>
      <p className="mt-2 text-sm text-muted-foreground">إشارات منشورة ضمن نطاق مأذون، بلا فلتر حد أدنى للعائد حتى لا تُنتقى الرابحة وحدها. {ADEN_TIME_LABEL_AR}.</p></header>
    <form onSubmit={event => { event.preventDefault(); if (hasUnappliedFilters) setFilters(draft); }}
      className="rounded-3xl border border-white/8 bg-card/70 p-5">
      <SectionTitle title="فلاتر البحث"/>
      <div className="mt-4 grid gap-3 md:grid-cols-[1fr_180px_auto]">
        <label>الأصل<input className="mt-1 min-h-11 w-full rounded-xl border border-white/10 bg-slate-950/60 p-2" maxLength={24} value={asset} onChange={e => setAsset(e.target.value)} placeholder="مثال: BTCUSDT"/></label>
        <label>الفترة بالأيام<input className="mt-1 min-h-11 w-full rounded-xl border border-white/10 bg-slate-950/60 p-2" value={windowDays} onChange={e => setWindowDays(e.target.value)} type="number" min="1" max="3650" required/></label>
        <Button type="submit" className="min-h-11 self-end bg-cyan-400 text-slate-950 hover:bg-cyan-300">تطبيق</Button>
      </div>
      {hasUnappliedFilters ? <p role="status" className="mt-3 text-sm text-amber-200">لم تُطبَّق تعديلات الفلاتر. اضغط «تطبيق» للقراءة بالقيم الجديدة.</p> : null}
    </form>
    {!online ? <WorkspaceReadState state="failure" className="mt-4" message="لا اتصال لقراءة الإشارات. لم نعرض نتائج سابقة."/>
      : !allowed ? <WorkspaceReadState state="failure" className="mt-4" message="تعذّر التحقق من صلاحية حسابك لهذه القراءة. أعد فتح التطبيق من حسابك الموثق."/>
      : <section aria-label="الإشارات المطابقة" className="mt-6 rounded-3xl border border-white/8 bg-card/70 p-5">
        <SectionTitle title="الإشارات المطابقة" action={ready && signals.data?.as_of
          ? <span className="text-xs text-muted-foreground">آخر تحديث: <bdi dir="ltr" className="tabular-nums">{adenTime(signals.data.as_of)}</bdi></span> : undefined}/>
        {signals.isLoading ? <WorkspaceReadState state="loading" message="جارٍ تحميل الإشارات…" className="mt-3"/>
          : !ready ? <WorkspaceReadState state="failure" message="تعذر تحميل الإشارات أو إثبات نطاق القراءة. لم تُعرض بيانات بديلة."
              onRetry={() => { void signals.refetch({ cancelRefetch: false }); }} className="mt-3"/>
          : <>
            <p className="mt-3 text-sm text-muted-foreground">المطابقة: {shown.length} من {examined} سجلاً في النطاق المأذون والفترة والأصل المحددين، وليس كل السوق.</p>
            {signals.isFetching ? <p role="status" className="mt-1 text-xs text-muted-foreground">جارٍ التحديث؛ المعروض من آخر قراءة ناجحة.</p> : null}
            {!shown.length ? <WorkspaceReadState state="empty" className="mt-3"
                message="لا إشارات مطابقة في هذه القراءة. وسّع الفترة أو أزل فلتر الأصل ثم طبّق من جديد."/>
              : <div className="mt-4 grid gap-3 md:grid-cols-2 xl:grid-cols-3">
                  {shown.map((signal, index) => <SignalCard key={`${signal.public_ref ?? signal.asset}:${index}`} signal={signal}/>)}
                </div>}
          </>}
      </section>}
  </main></DashboardLayout>;
}

function SignalCard({ signal }: { signal: CoreSignalDiscoveryItem }) {
  const result = typeof signal.pnl_pct === "number" && Number.isFinite(signal.pnl_pct) ? facePct(signal.pnl_pct) : null;
  return <article className="min-w-0 rounded-2xl border border-white/8 bg-white/[.025] p-4">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div>
        <h2 className="break-all font-semibold"><bdi dir="ltr">{signal.asset}</bdi> · {faceSide(signal.side)}</h2>
        <p className="text-sm text-muted-foreground">المحلل: {signal.analyst_name ?? "محلل CapitalGuard"}</p>
      </div>
      <span className="text-sm font-medium">{faceStatus(signal.status)}</span>
    </div>
    {result ? <div className="mt-3">
      <p className="text-sm">Result <bdi dir="ltr" className="tabular-nums font-semibold">{result}</bdi></p>
      <p className="mt-1 text-xs text-muted-foreground">النتيجة السعرية على الكلي، لا عائد رأس مال. {COSTS_LABEL_AR}</p>
    </div> : null}
    {signal.created_at ? <p className="mt-2 text-xs text-muted-foreground">نُشرت: <bdi dir="ltr" className="tabular-nums">{adenTime(signal.created_at)}</bdi></p> : null}
    {signal.public_ref ? <Button asChild variant="outline" className="mt-3 min-h-11">
      <Link href={`/record/${encodeURIComponent(signal.public_ref)}`}>سجل التوصية</Link></Button> : null}
  </article>;
}
