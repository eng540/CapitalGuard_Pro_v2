import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { analystScopeLink, readAnalystScope, withWorkspaceQuery } from "@/lib/workspace-navigation";
import { useAuth } from "@/_core/hooks/useAuth";
import DashboardLayout from "@/components/DashboardLayout";
import { AnalystScopePicker, type AnalystDays } from "@/components/AnalystScopedMetrics";
import { SectionTitle } from "@/components/finance-ui";
import { Button } from "@/components/ui/button";
import { trpc } from "@/lib/trpc";
import React from "react";
import { Link, useLocation, useSearch } from "wouter";

// Comparison/proof faces are hidden from the user face (post-launch
// discussion); the engines and authorized reads stay internal, undeleted.
export default function Analysts() {
  const auth = useAuth();
  const account = auth.user ? `${auth.user.id}:${auth.user.openId}` : "unverified";
  return <AnalystDirectory key={account}/>;
}

function AnalystDirectory() {
  const directory = trpc.capitalguard.discoverAnalysts.useQuery(undefined, { gcTime: 0, refetchOnWindowFocus: true });
  const [path, navigate] = useLocation();
  const search = useSearch();
  const { market, days } = readAnalystScope(search);
  const updateScope = (changes: Record<string, string>) =>
    navigate(withWorkspaceQuery(path, search, window.location.hash, changes), { replace: true });

  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[1150px] space-y-6">
    <header><h1 className="text-3xl font-semibold">ملفات المحللين</h1>
      <p className="mt-2 text-muted-foreground">ملف كل محلل يعرض توصياته المنشورة ونتائجها كما سُجّلت، حسب صلاحيتك.</p></header>
    <section className="rounded-3xl border border-white/10 bg-card/70 p-5">
      <SectionTitle title="دليل المحللين"/>
      <AnalystScopePicker market={market} days={days}
        onMarket={value => updateScope({ market: value })}
        onDays={(value: AnalystDays) => updateScope({ days: String(value) })}/>
      {directory.isLoading ? <WorkspaceReadState state="loading" className="mt-3" message="جارٍ تحميل ملفات المحللين…"/>
        : directory.isError || !directory.data ? <WorkspaceReadState state="failure" className="mt-3"
            message="تعذرت قراءة ملفات المحللين." onRetry={() => { void directory.refetch(); }}/>
        : !directory.data.items.length ? <WorkspaceReadState state="empty" className="mt-3"
            message="لا ملفات محللين متاحة لهذا الحساب بعد. حين ينشر محلل توصية في قناة تتابعها يظهر ملفه هنا."/>
        : <div className="mt-4 grid gap-3 md:grid-cols-2">
            {directory.data.items.map(analyst => <article key={analyst.code} className="rounded-xl border border-white/8 p-4">
              <h2 className="font-semibold">{analyst.name}{analyst.own ? " · ملفي" : ""}</h2>
              <div className="mt-3"><Button asChild variant="outline" className="min-h-11">
                <Link href={analystScopeLink(`/analysts/${encodeURIComponent(analyst.code)}`, market, days)}>عرض الملف</Link>
              </Button></div>
            </article>)}
          </div>}
      {directory.isFetching && directory.data ? <p role="status" className="mt-2 text-xs text-muted-foreground">جارٍ التحديث؛ المعروض من آخر قراءة ناجحة.</p> : null}
    </section>
  </main></DashboardLayout>;
}
