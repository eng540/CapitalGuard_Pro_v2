import { ANALYST_PROOF_NOT_ACCESSIBLE } from "@shared/analyst-proof";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { analystScopeLink, readAnalystScope, withWorkspaceQuery } from "@/lib/workspace-navigation";
import { useAuth } from "@/_core/hooks/useAuth";
import DashboardLayout from "@/components/DashboardLayout";
import { AnalystScopePicker, AnalystScopedMetrics, analystMetricLabel, type AnalystDays } from "@/components/AnalystScopedMetrics";
import { trpc } from "@/lib/trpc";
import { hasFreshAnalystAuthorization } from "@/lib/analyst-authorization-freshness";
import { Link, useLocation, useParams, useSearch } from "wouter";
import React, { useEffect, useRef } from "react";
import type { DossierRecommendation } from "../../../server/core-adapter";
import { adenTime, faceSide, faceStatus, COSTS_LABEL_AR, ADEN_TIME_LABEL_AR } from "@/lib/face";

function recordedTime(value: unknown) {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(value) || !Number.isFinite(Date.parse(value))) return null;
  const day = value.slice(0, 10);
  return new Date(`${day}T00:00:00Z`).toISOString().startsWith(day) ? value : null;
}

function recordedPercent(value: unknown) {
  return typeof value === "string" && /^[+-]?\d+(?:\.\d+)?$/.test(value) && Number.isFinite(Number(value)) ? value : null;
}

export function AnalystRecommendation({ row }: { row: DossierRecommendation }) {
  const created = recordedTime(row.created_at);
  const remaining = recordedPercent(row.remaining_pct);
  const validRemaining = remaining !== null && Number(remaining) >= 0 && Number(remaining) <= 100;
  const measuredReturn = row.state === "CLOSED" ? recordedPercent(row.result_pct) : null;
  return <div className="space-y-2 text-sm">
    <p><bdi dir="ltr">{row.asset}</bdi> · {faceSide(row.side)} · {faceStatus(row.state)}</p>
    {created ? <p className="text-muted-foreground">نُشرت: <bdi dir="ltr" className="tabular-nums">{adenTime(created)}</bdi></p> : null}
    {row.state === "ACTIVE" && validRemaining ? <p>المتبقي من الحجم: <bdi dir="ltr" className="tabular-nums">{remaining}%</bdi></p> : null}
    {measuredReturn !== null ? <>
      <p>Result <bdi dir="ltr" className="tabular-nums">{measuredReturn}%</bdi> · الأساس: {analystMetricLabel(row.basis)}</p>
      <p className="text-xs text-muted-foreground">{COSTS_LABEL_AR}</p>
    </> : null}
  </div>;
}

const liveRead = { gcTime: 0, staleTime: 0, refetchOnMount: "always" as const, refetchOnWindowFocus: "always" as const, retry: false };
const validCode = (code: string) => /^[A-Z0-9-]{1,40}$/.test(code);

export default function AnalystDossier() {
  const { code = "" } = useParams<{ code: string }>();
  const [path, navigate] = useLocation();
  const search = useSearch();
  const { market, days } = readAnalystScope(search);
  const updateScope = (changes: Record<string, string>) => {
    navigate(withWorkspaceQuery(path, search, window.location.hash, changes), { replace: true });
  };
  const recommendations = useRef<HTMLElement>(null);
  useEffect(() => {
    if (window.location.hash === "#analyst-recommendations") {
      recommendations.current?.scrollIntoView?.({ block: "start" });
      recommendations.current?.focus({ preventScroll: true });
    }
  }, [code]);
  const auth = useAuth();
  const accountId = auth.user?.id ?? 0;
  const enabled = accountId > 0 && auth.user?.role !== "user" && !auth.loading && !auth.error && validCode(code);
  const read = trpc.capitalguard.analystDossier.useQuery({ code, market, days, accountId }, { ...liveRead, enabled });
  const authorized = read.data?.authorization;
  const report = read.data?.report;
  const frame = hasFreshAnalystAuthorization(enabled, read) && authorized?.accountId === accountId
    && authorized.code === code && authorized.market === market && authorized.days === days
    && report?.analyst?.code === code && report.scope?.market === market && report.scope.days === days ? report : undefined;
  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[1150px] space-y-6">
    <Link href={analystScopeLink("/analysts", market, days)} className="text-sm text-cyan-200 underline">العودة إلى ملفات المحللين</Link>
    <header><h1 className="text-3xl font-semibold">ملف المحلل</h1><p className="mt-1 text-xs text-muted-foreground">{ADEN_TIME_LABEL_AR}</p><AnalystScopePicker market={market} days={days} onMarket={value => updateScope({ market: value })} onDays={(value: AnalystDays) => updateScope({ days: String(value) })}/></header>
    <section id="analyst-recommendations" ref={recommendations} tabIndex={-1} className="space-y-3 scroll-mt-6">
      {enabled && read.isFetching ? <WorkspaceReadState state="loading" message="جارٍ التحقق من الوصول وتحميل الملف…" /> : !frame ? <WorkspaceReadState state="failure" message="تعذر فتح ملف المحلل في الفترة والسوق المحددين." onRetry={enabled && read.fetchStatus === "idle" ? () => { void read.refetch({cancelRefetch: false}); } : undefined} /> : <>
        <section className="rounded-3xl border border-white/10 bg-card/70 p-5"><h2 className="text-xl font-semibold">{frame.analyst.name}</h2>{frame.analyst.bio ? <p className="mt-2 text-muted-foreground">{frame.analyst.bio}</p> : null}<AnalystScopedMetrics report={frame} showWinRateConfidence/></section>
        <h2 className="text-xl font-semibold">التوصيات المنشورة</h2>
        {frame.recommendations?.length ? frame.recommendations.map((row, index) =>
          <article key={row.ref ?? index} className="rounded-xl border border-white/8 bg-card/70 p-4">
            <AnalystRecommendation row={row}/>
            {row.ref ? <Link href={`/record/${encodeURIComponent(row.ref)}`} className="mt-3 inline-flex min-h-11 items-center text-sm text-cyan-200 underline underline-offset-2">سجل التوصية</Link> : null}
          </article>)
        : <WorkspaceReadState state="empty" message="لا توصيات منشورة ضمن هذه الفترة والسوق. وسّع الفترة من المحدد أعلاه." />}
      </>}
    </section>
  </main></DashboardLayout>;
}

export type ProofSelection = {code:string;ref:string;market:"Spot"|"Futures"};

export function useAuthorizedProof({code,ref,market}:ProofSelection,accountId:number,allow:boolean) {
  const enabled = allow && accountId > 0 && validCode(code) && /^REC-[A-Z0-9-]{1,36}$/.test(ref);
  const read = trpc.capitalguard.analystProof.useQuery({code,market,ref,accountId},{...liveRead,enabled});
  const authorized = read.data?.authorization;
  const result = read.data?.report;
  const report = hasFreshAnalystAuthorization(enabled,read) && authorized?.accountId === accountId
    && authorized.code === code && authorized.ref === ref && authorized.market === market
    && result?.analyst?.code === code && result.scope?.market === market
    && result.scope.audience === "AUTHORIZED_PUBLISHED" ? result : undefined;
  const row = report?.recommendations?.length === 1 && report.recommendations[0]?.ref === ref ? report.recommendations[0] : undefined;
  const denied = enabled && read.isError && (read.error?.data?.code === "NOT_FOUND" || read.error?.data?.code === "FORBIDDEN");
  return {enabled,read,report,row,denied};
}

export function AuthorizedProofContent({verification}: {verification:ReturnType<typeof useAuthorizedProof>}) {
  const {enabled,read,report,row,denied} = verification;
  return enabled && read.isFetching ? <WorkspaceReadState state="loading" message="جارٍ التحقق من الوصول إلى الإثبات…"/> : report && row ?
    <section className="rounded-3xl border border-white/10 bg-card/70 p-5">
      <h2 className="mb-3 font-semibold">{report.analyst.name} · <bdi>{row.ref}</bdi></h2>
      <AnalystRecommendation row={row}/><AnalystScopedMetrics report={report}/>
    </section> : <WorkspaceReadState state="failure" message={denied ? ANALYST_PROOF_NOT_ACCESSIBLE : "الإثبات غير متاح الآن."}
      onRetry={!denied && enabled && read.fetchStatus === "idle" ? () => {void read.refetch({cancelRefetch:false});} : undefined}/>;
}

export function AnalystProof() {
  const {code="",ref=""} = useParams<{code:string;ref:string}>();
  const {market,days,requestedMarket} = readAnalystScope(useSearch());
  const auth = useAuth();
  const proof = useAuthorizedProof({code,ref,market},auth.user?.id ?? 0,
    auth.user?.role !== "user" && !auth.loading && !auth.error && (requestedMarket === "Spot" || requestedMarket === "Futures"));
  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[850px] space-y-5">
    <h1 className="text-3xl font-semibold">إثبات توصية مقيد</h1>
    <p className="text-sm text-muted-foreground">الرابط لا يمنح وصولًا إلى البيانات. تُفحص صلاحية حسابك عند فتحه. {ADEN_TIME_LABEL_AR}</p>
    <AuthorizedProofContent verification={proof}/>
    {!proof.denied && validCode(code) ? <Link href={analystScopeLink(`/analysts/${encodeURIComponent(code)}`, market, days, "#analyst-recommendations")} className="inline-block text-sm text-cyan-200 underline">العودة إلى ملف المحلل</Link> : null}
  </main></DashboardLayout>;
}
