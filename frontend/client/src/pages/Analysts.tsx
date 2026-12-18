import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { analystScopeLink, readAnalystScope, withWorkspaceQuery } from "@/lib/workspace-navigation";
import { useAuth } from "@/_core/hooks/useAuth";
import DashboardLayout from "@/components/DashboardLayout";
import { AnalystScopePicker, AnalystScopedMetrics, type AnalystDays } from "@/components/AnalystScopedMetrics";
import { SectionTitle } from "@/components/finance-ui";
import { Button } from "@/components/ui/button";
import { trpc } from "@/lib/trpc";
import { hasFreshAnalystAuthorization } from "@/lib/analyst-authorization-freshness";
import React, { useState } from "react";
import { Link, useLocation, useSearch } from "wouter";

function utcInstant(value: unknown): number | null {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|\+00:00)$/.test(value)) return null;
  const instant = Date.parse(value);
  // Date.parse can normalize impossible dates into the next month.
  return Number.isFinite(instant) && new Date(instant).toISOString().slice(0, 10) === value.slice(0, 10) ? instant : null;
}

export default function Analysts() {
  const directory = trpc.capitalguard.discoverAnalysts.useQuery(undefined, { gcTime: 0 });
  const [selected, setSelected] = useState<string[]>([]);
  const [path, navigate] = useLocation();
  const search = useSearch();
  const { market, days } = readAnalystScope(search);
  const updateScope = (changes: Record<string, string>) => {
    navigate(withWorkspaceQuery(path, search, window.location.hash, changes), { replace: true });
  };
  const auth = useAuth();
  const accountId = auth.user?.id ?? 0;
  const enabled = accountId > 0 && auth.user?.role !== "user" && !auth.loading && !auth.error && selected.length >= 2;
  const comparison = trpc.capitalguard.compareAnalysts.useQuery({ codes: selected, market, days, accountId }, { enabled, gcTime: 0, refetchOnMount:"always", refetchOnWindowFocus:"always", retry: false });
  const authorized = comparison.data?.authorization;
  const reports = comparison.data?.reports;
  const baseScope = reports?.[0]?.scope;
  const scopeMatches = Array.isArray(reports) && reports.length === selected.length
    && baseScope?.method && baseScope.created_from_utc && baseScope.created_through_utc
    && reports.every((report, i) => report?.analyst?.code === selected[i] && report.scope?.audience === "AUTHORIZED_PUBLISHED"
      && report.scope.market === market && report.scope.days === days && report.scope.method === baseScope.method
      && report.scope.created_from_utc === baseScope.created_from_utc && report.scope.created_through_utc === baseScope.created_through_utc);
  const freshFrame = hasFreshAnalystAuthorization(enabled, comparison) && authorized?.accountId === accountId
    && authorized.market === market && authorized.days === days && Array.isArray(authorized.codes)
    && authorized.codes.length === selected.length && authorized.codes.every((code, i) => code === selected[i])
    && scopeMatches ? comparison.data : undefined;
  const from = utcInstant(baseScope?.created_from_utc);
  const through = utcInstant(baseScope?.created_through_utc);
  const validWindow = from !== null && through !== null && through - from === days * 86_400_000;
  const frame = validWindow ? freshFrame : undefined;
  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[1150px] space-y-6">
    <header><h1 className="text-3xl font-semibold">ملفات المحللين</h1><p className="mt-2 text-muted-foreground">تظهر التوصيات في ملف المحلل حسب صلاحيتك. قارن محللين اثنين أو ثلاثة على السوق والفترة والمنهج نفسه.</p></header>
    <section className="rounded-3xl border border-white/10 bg-card/70 p-5"><SectionTitle title="دليل المحللين"/>
      {directory.isLoading ? <WorkspaceReadState state="loading" className="mt-3" message="جارٍ تحميل ملفات المحللين…" /> : directory.isError || !directory.data ? <WorkspaceReadState state="failure" className="mt-3" message="تعذرت قراءة ملفات المحللين. أعد القراءة للمحاولة مرة أخرى." onRetry={() => { void directory.refetch(); }} /> : !directory.data.items.length ? <WorkspaceReadState state="empty" className="mt-3" message="لا ملفات محللين متاحة لهذا الحساب." /> : <div className="mt-4 grid gap-3 md:grid-cols-2">
        {directory.data.items.map(analyst => <article key={analyst.code} className="rounded-xl border border-white/8 p-4">
          <h2 className="font-semibold">{analyst.name}{analyst.own ? " · ملفي" : ""}</h2><p className="mt-1 text-sm text-muted-foreground"><bdi>{analyst.code}</bdi></p>
          <div className="mt-3 flex flex-wrap gap-2"><Button asChild variant="outline" size="sm"><Link href={analystScopeLink(`/analysts/${encodeURIComponent(analyst.code)}`, market, days)}>عرض الملف</Link></Button><Button type="button" variant="outline" size="sm" aria-pressed={selected.includes(analyst.code)} disabled={selected.length === 3 && !selected.includes(analyst.code)} onClick={() => setSelected(prev => prev.includes(analyst.code) ? prev.filter(code => code !== analyst.code) : [...prev, analyst.code])}>{selected.includes(analyst.code) ? "إزالة من المقارنة" : "أضف للمقارنة"}</Button></div>
        </article>)}
      </div>}
    </section>
    <section className="rounded-3xl border border-white/10 bg-card/70 p-5"><SectionTitle title="مقارنة متكافئة"/>
      <AnalystScopePicker market={market} days={days} onMarket={value => updateScope({ market: value })} onDays={(value: AnalystDays) => updateScope({ days: String(value) })}/>
      <p className="my-4 text-sm text-muted-foreground">لكل طرف تُقارن التوصيات المنشورة التي يحق لك رؤيتها فقط، حتى عند مقارنة ملفك. تُعرض المقامات كما هي بلا ترتيب أو عائد رأس مال.</p>
      {selected.length < 2 ? <p>اختر محللين للبدء.</p> : enabled && comparison.isFetching ? <WorkspaceReadState state="loading" message="جارٍ التحقق من الوصول وتحميل المقارنة…" /> : !frame ? <WorkspaceReadState state="failure" message={freshFrame ? "الفترة المسجّلة لا تطابق فترة المقارنة. لم تُعرض النتائج." : "تعذر عرض المقارنة."} onRetry={enabled ? () => { void comparison.refetch({cancelRefetch: false}); } : undefined} /> : <div className="grid gap-3 lg:grid-cols-2">
        {frame.reports.map(report => <article key={report.analyst.code} className="min-w-0 rounded-xl border border-white/8 p-4"><h2 className="font-semibold">{report.analyst.name} · <bdi>{report.analyst.code}</bdi></h2><AnalystScopedMetrics report={report} comparison/></article>)}
      </div>}
    </section>
  </main></DashboardLayout>;
}
