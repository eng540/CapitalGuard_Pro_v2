import React, { useState } from "react";
import DashboardLayout from "@/components/DashboardLayout";
import { SectionTitle, StatusPill } from "@/components/finance-ui";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { Button } from "@/components/ui/button";
import { trpc } from "@/lib/trpc";
import { useAuth } from "@/_core/hooks/useAuth";
import { hasFreshAnalystAuthorization } from "@/lib/analyst-authorization-freshness";
import { analystProofHref } from "@/lib/workspace-navigation";
import { canOpenWorkspace } from "@shared/workspace-access";
import { Link } from "wouter";

export default function SignalDiscovery() {
  const [asset, setAsset] = useState("");
  const [windowDays, setWindowDays] = useState("30");
  const [minPnlPct, setMinPnlPct] = useState("");
  const [filters, setFilters] = useState<{ asset?: string; windowDays: number; minPnlPct?: number }>({ windowDays: 30 });
  const signals = trpc.capitalguard.signalDiscovery.useQuery({...filters, approvedScopeOnly:true}, { refetchOnWindowFocus: true });
  const coverage = signals.data?.coverage;
  const unavailable = !signals.isError && signals.data && coverage?.scope === "UNAVAILABLE";
  const examined = coverage?.examined_count;
  const items = signals.data?.items;
  const ready = !signals.isError && signals.fetchStatus !== "paused" && coverage?.scope === "APPROVED_PUBLISHED_ONLY" &&
    typeof examined === "number" && Number.isSafeInteger(examined) && examined >= 0 &&
    Number.isSafeInteger(coverage.limit) && coverage.limit > 0 && examined <= coverage.limit &&
    Array.isArray(items) && items.length <= examined && signals.data?.window_days === filters.windowDays;
  const auth = useAuth();
  const showProofLink = hasFreshAnalystAuthorization(Boolean(ready && !auth.loading && !auth.error
    && auth.user && canOpenWorkspace(auth.user.role, "analysts")), signals);
  const draft = { asset: asset.trim().toUpperCase() || undefined, windowDays: Number(windowDays),
    minPnlPct: minPnlPct.trim() ? Number(minPnlPct) : undefined };
  const hasUnappliedFilters = draft.asset !== filters.asset || draft.windowDays !== filters.windowDays || draft.minPnlPct !== filters.minPnlPct;
  const apply = (event: React.FormEvent) => {
    event.preventDefault();
    setFilters(draft);
  };
  const retry = () => { void signals.refetch({cancelRefetch:false}); };
  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[1280px]">
    <header className="mb-8"><h1 className="text-3xl font-semibold">اكتشاف الإشارات المنشورة</h1>
      <p className="mt-2 text-sm text-muted-foreground">تعرض هذه القراءة إشارات منشورة ضمن نطاق مأذون فقط. لا تنشئ توصيات أو تنفذ صفقات.</p></header>
    <form onSubmit={apply} className="rounded-3xl border border-white/8 bg-card/70 p-5">
      <SectionTitle title="فلاتر البحث"/>
      <div className="mt-4 grid gap-3 md:grid-cols-[1fr_180px_180px_auto]">
        <label>الأصل<input className="mt-1 w-full rounded-xl border border-white/10 bg-slate-950/60 p-2" maxLength={24} value={asset} onChange={e=>setAsset(e.target.value)} placeholder="BTCUSDT"/></label>
        <label>الفترة بالأيام<input className="mt-1 w-full rounded-xl border border-white/10 bg-slate-950/60 p-2" value={windowDays} onChange={e=>setWindowDays(e.target.value)} type="number" min="1" max="3650" required/></label>
        <label>الحد الأدنى للعائد السعري (%)<input className="mt-1 w-full rounded-xl border border-white/10 bg-slate-950/60 p-2" value={minPnlPct} onChange={e=>setMinPnlPct(e.target.value)} type="number" step="any"/></label>
        <Button type="submit" className="self-end bg-cyan-400 text-slate-950 hover:bg-cyan-300">تطبيق</Button>
      </div>
      {hasUnappliedFilters ? <p role="status" className="mt-3 text-sm text-amber-200">لم تُطبَّق تعديلات الفلاتر. اضغط «تطبيق» للقراءة بالقيم الجديدة.</p> : null}
    </form>
    <section aria-label="الإشارات المطابقة" className="mt-6 rounded-3xl border border-white/8 bg-card/70 p-5">
      <SectionTitle title="الإشارات المطابقة" action={ready && signals.data?.as_of && Number.isFinite(Date.parse(signals.data.as_of))
        ? <span className="text-xs text-muted-foreground">وقت القراءة: <bdi>{new Date(signals.data.as_of).toLocaleString("ar-SA")}</bdi></span> : undefined}/>
      {signals.isLoading ? <WorkspaceReadState state="loading" message="جارٍ تحميل الإشارات…" className="mt-3"/>
        : unavailable ? <WorkspaceReadState state="failure" message="نطاق الاكتشاف غير متاح. لا يمكن عرض إشارات مأذون بها من هذه القراءة." onRetry={retry} className="mt-3"/>
        : !ready || !items || !coverage ? <WorkspaceReadState state="failure" message="تعذر تحميل الإشارات أو إثبات نطاق القراءة. لم تُعرض بيانات بديلة." onRetry={retry} className="mt-3"/>
        : <><div role="group" aria-label="فلاتر هذه القراءة" className="mt-3 rounded-xl border border-white/10 bg-white/[.025] p-3 text-sm">
          <p className="font-medium">فلاتر هذه القراءة</p>
          <dl className="mt-2 grid gap-2 text-xs sm:grid-cols-3">
            <div><dt className="text-muted-foreground">الأصل</dt><dd><bdi className="break-all">{filters.asset ?? "جميع الأصول ضمن النطاق المأذون"}</bdi></dd></div>
            <div><dt className="text-muted-foreground">الفترة (بالأيام)</dt><dd>{filters.windowDays}</dd></div>
            <div><dt className="text-muted-foreground">الحد الأدنى للعائد السعري</dt><dd>{filters.minPnlPct === undefined ? "دون حد أدنى" : <bdi>{filters.minPnlPct}%</bdi>}</dd></div>
          </dl>
        </div><p className="mt-3 text-sm text-muted-foreground">المطابقة: {items.length} من {examined} سجلاً قرأها Core ضمن النطاق المأذون والفترة والأصل المحددين (حتى {coverage.limit} سجلاً)، وليس كل السوق. يُطبّق حد العائد بعد هذه القراءة.</p>
          {items.length === 0 ? <WorkspaceReadState state="empty" message="لا توجد إشارات مطابقة في هذه القراءة." className="mt-3"/>
            : <div className="mt-4 grid gap-3 md:grid-cols-2 xl:grid-cols-3">{items.map((signal,index) => {
              const href = showProofLink ? analystProofHref(signal.analyst_code, signal.public_ref, signal.proof_market) : null;
              return <article key={signal.public_ref ?? `${signal.asset}-${index}`} className="rounded-2xl border border-white/8 bg-white/[.025] p-4">
                <div className="flex justify-between gap-3"><div><p className="font-mono text-xs text-cyan-200">{signal.public_ref ?? "غير متاح"}</p><h2 className="mt-2 font-semibold">{signal.asset}</h2>
                  <p className="text-sm">{signal.side === "LONG" ? "شراء" : signal.side === "SHORT" ? "بيع" : "اتجاه غير متاح"}</p></div><StatusPill value={signal.status}/></div>
                <p className="mt-3 text-sm">المحلل: {signal.analyst_name ?? signal.analyst_code ?? "غير متاح"}</p>
                <dl className="mt-3 text-sm"><dt>النتيجة السعرية المقاسة (لا عائد رأس مال)</dt>
                  <dd className="font-semibold">{typeof signal.pnl_pct === "number" && Number.isFinite(signal.pnl_pct) ? `${signal.pnl_pct.toFixed(2)}%` : "غير متاحة"}</dd><dt className="mt-2">تاريخ الإنشاء</dt><dd>{signal.created_at && Number.isFinite(Date.parse(signal.created_at))
                      ? new Date(signal.created_at).toLocaleDateString("ar-SA") : "غير متاح"}</dd></dl>
                {href && <Button asChild variant="outline" size="sm" className="mt-3"><Link href={href}>فتح الإثبات</Link></Button>}
              </article>;
            })}</div>}
        </>}
    </section>
  </main></DashboardLayout>;
}
