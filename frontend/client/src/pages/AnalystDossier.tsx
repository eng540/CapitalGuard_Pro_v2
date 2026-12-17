import DashboardLayout from "@/components/DashboardLayout";
import { AnalystScopePicker, AnalystScopedMetrics, analystMetricLabel, type AnalystDays } from "@/components/AnalystScopedMetrics";
import { trpc } from "@/lib/trpc";
import { Link, useParams, useSearch } from "wouter";
import React, { useState } from "react";
import type { AnalystMarket, DossierRecommendation } from "../../../server/core-adapter";

function Recommendation({ row }: { row: DossierRecommendation }) {
  return <div className="space-y-2 text-sm">
    <p><bdi>{row.asset}</bdi> · {row.side === "LONG" ? "شراء" : row.side === "SHORT" ? "بيع" : "اتجاه غير معروف"} · {analystMetricLabel(row.state)}</p>
    <p className="text-muted-foreground">وقت الإنشاء: <bdi>{row.created_at}</bdi></p>
    {row.remaining_pct != null ? <p>الحصة المتبقية المسجلة: <bdi>{row.remaining_pct}%</bdi></p> : null}
    {row.result_pct == null ? <p>لا عائد سعري كلي مقاس: {analystMetricLabel(row.unavailable_reason)}.</p> : <p>عائد سعري لتوصية مغلقة مقاسة واحدة: <bdi>{row.result_pct}%</bdi> · الأساس: {analystMetricLabel(row.basis)}</p>}
  </div>;
}

const liveRead = { gcTime: 0, staleTime: 0, refetchOnMount: "always" as const, refetchOnWindowFocus: "always" as const, retry: false };
const validCode = (code: string) => /^[A-Z0-9-]{1,40}$/.test(code);

export default function AnalystDossier() {
  const { code = "" } = useParams<{ code: string }>();
  const [market, setMarket] = useState<AnalystMarket>("Futures");
  const [days, setDays] = useState<AnalystDays>(30);
  const read = trpc.capitalguard.analystDossier.useQuery({ code, market, days }, { ...liveRead, enabled: validCode(code) });
  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[1150px] space-y-6">
    <Link href="/analysts" className="text-sm text-cyan-200">العودة إلى ملفات المحللين</Link>
    <header><h1 className="text-3xl font-semibold">ملف المحلل</h1><AnalystScopePicker market={market} days={days} onMarket={setMarket} onDays={setDays}/></header>
    {read.isFetching ? <p role="status">جارٍ التحقق من الصلاحية وقراءة الملف من Core…</p> : read.isError || !read.data ? <p role="alert">هذا الملف غير متاح لك أو تعذرت قراءة النطاق. راجع حسابك أو اختر فترة أقصر.</p> : <>
      <section className="rounded-3xl border border-white/10 bg-card/70 p-5"><h2 className="text-xl font-semibold">{read.data.report.analyst.name} · <bdi>{read.data.report.analyst.code}</bdi></h2>{read.data.report.analyst.bio ? <p className="mt-2 text-muted-foreground">{read.data.report.analyst.bio}</p> : null}<AnalystScopedMetrics report={read.data.report}/></section>
      <section className="space-y-3"><h2 className="text-xl font-semibold">التوصيات المأذونة</h2>{read.data.report.recommendations?.length ? read.data.report.recommendations.map((row, index) => <article key={row.ref ?? index} className="rounded-xl border border-white/8 bg-card/70 p-4"><Recommendation row={row}/>{row.ref ? <Link href={`/analysts/${encodeURIComponent(read.data.report.analyst.code)}/proof/${encodeURIComponent(row.ref)}?market=${market}`} className="mt-3 inline-block text-sm text-cyan-200 underline">فتح رابط الإثبات المقيد</Link> : <p className="mt-3 text-sm text-muted-foreground">لا رابط إثبات لسجل بلا مرجع ثابت.</p>}</article>) : <p>لا توصيات مأذونة ضمن هذه الفترة والسوق.</p>}</section>
    </>}
  </main></DashboardLayout>;
}

export function AnalystProof() {
  const { code = "", ref = "" } = useParams<{ code: string; ref: string }>();
  const requestedMarket = new URLSearchParams(useSearch()).get("market");
  const market = requestedMarket === "Spot" ? "Spot" : "Futures";
  const read = trpc.capitalguard.analystProof.useQuery({ code, market, ref }, {
    ...liveRead, enabled: validCode(code) && /^REC-[A-Z0-9-]{1,36}$/.test(ref) && (requestedMarket === "Spot" || requestedMarket === "Futures"),
  });
  const report = !read.isFetching && !read.isError ? read.data?.report : undefined;
  const row = report?.recommendations?.[0];
  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[850px] space-y-5">
    <h1 className="text-3xl font-semibold">إثبات توصية مقيد</h1>
    <p className="text-sm text-muted-foreground">الرابط لا يمنح وصولًا إلى البيانات. تُفحص صلاحية حسابك عند فتحه.</p>
    {read.isFetching ? <p role="status">جارٍ التحقق من الصلاحية من Core…</p> : report && row ? <section className="rounded-3xl border border-white/10 bg-card/70 p-5">
      <h2 className="mb-3 font-semibold">{report.analyst.name} · <bdi>{row.ref}</bdi></h2>
      <Recommendation row={row}/><AnalystScopedMetrics report={report}/>
    </section> : <p role="alert">الإثبات غير متاح لهذا الحساب أو تعذّر التحقق من الصلاحية.</p>}
    {validCode(code) ? <Link href={`/analysts/${encodeURIComponent(code)}`} className="text-sm text-cyan-200">العودة إلى الملف</Link> : null}
  </main></DashboardLayout>;
}
