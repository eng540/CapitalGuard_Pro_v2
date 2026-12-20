import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { analystScopeLink, readAnalystScope, withWorkspaceQuery } from "@/lib/workspace-navigation";
import { useAuth } from "@/_core/hooks/useAuth";
import DashboardLayout from "@/components/DashboardLayout";
import { AnalystScopePicker, AnalystScopedMetrics, type AnalystDays } from "@/components/AnalystScopedMetrics";
import { SectionTitle } from "@/components/finance-ui";
import { Button } from "@/components/ui/button";
import { trpc } from "@/lib/trpc";
import { hasFreshAnalystAuthorization } from "@/lib/analyst-authorization-freshness";
import { usePrivateReadOnline } from "@/lib/private-read-online";
import { ANALYST_PROOF_NOT_ACCESSIBLE } from "@shared/analyst-proof";
import { AnalystRecommendation } from "./AnalystDossier";
import React, { useEffect, useRef, useState } from "react";
import { Link, useLocation, useSearch } from "wouter";
import type { AnalystMarket, ComparisonExplanation } from "../../../server/core-adapter";

function utcInstant(value: unknown): number | null {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|\+00:00)$/.test(value)) return null;
  const instant = Date.parse(value);
  // Date.parse can normalize impossible dates into the next month.
  return Number.isFinite(instant) && new Date(instant).toISOString().slice(0, 10) === value.slice(0, 10) ? instant : null;
}
const frameTag = /^[0-9a-f]{64}$/;
type Inspection = { request: ComparisonExplanation; revision: string };
type FrameSelection = { codes:string[]; market:AnalystMarket; days:AnalystDays; accountId:number };

export default function Analysts() {
  const auth = useAuth();
  const account = auth.user ? `${auth.user.id}:${auth.user.openId}` : "unverified";
  // Keep only the attempted view's identity outside the keyed workspace. A new
  // account gets a clear refusal, never the old selection, request, or evidence.
  const [inspectionOwner, setInspectionOwner] = useState<string | null>(null);
  return <AnalystWorkspace key={account} auth={auth} accountChanged={inspectionOwner !== null && inspectionOwner !== account}
    onInspect={open => setInspectionOwner(open ? account : null)}/>;
}

function AnalystWorkspace({auth, accountChanged, onInspect}: {
  auth:ReturnType<typeof useAuth>; accountChanged:boolean; onInspect:(open:boolean)=>void;
}) {
  const directory = trpc.capitalguard.discoverAnalysts.useQuery(undefined, { gcTime: 0 });
  const [selected, setSelected] = useState<string[]>([]);
  const [path, navigate] = useLocation();
  const search = useSearch();
  const { market, days } = readAnalystScope(search);
  const scopeKey = `${market}:${days}`;
  const lastScope = useRef(scopeKey);
  const [inspection, setInspection] = useState<Inspection | null>(null);
  const [resumed, setResumed] = useState<Inspection | null>(null);
  const compareHeading = useRef<HTMLDivElement>(null);
  const evidenceHeading = useRef<HTMLDivElement>(null);
  const online = usePrivateReadOnline();
  const ready = Boolean(auth.user?.id && auth.user.role !== "user" && !auth.loading && !auth.error);
  const accountId = auth.user?.id ?? 0;
  const selection = {codes:selected, market, days, accountId};
  const enabled = ready && selected.length >= 2;
  const updateScope = (changes: Record<string,string>) => {
    setInspection(null); setResumed(null); onInspect(false);
    navigate(withWorkspaceQuery(path, search, window.location.hash, changes), {replace:true});
  };
  const toggleAnalyst = (code:string) => {
    setInspection(null); setResumed(null); onInspect(false);
    setSelected(prev => prev.includes(code) ? prev.filter(item => item !== code) : [...prev, code]);
  };
  const resume = () => { setResumed(inspection); setInspection(null); onInspect(false); };
  useEffect(() => {
    if (scopeKey === lastScope.current) return;
    lastScope.current = scopeKey;
    setInspection(null); setResumed(null); onInspect(false);
  }, [scopeKey, onInspect]);
  useEffect(() => {
    if (inspection) evidenceHeading.current?.focus();
    else if (resumed) compareHeading.current?.focus();
  }, [resumed, inspection]);

  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[1150px] space-y-6">
    <header><h1 className="text-3xl font-semibold">ملفات المحللين</h1><p className="mt-2 text-muted-foreground">تظهر التوصيات في ملف المحلل حسب صلاحيتك. قارن محللين اثنين أو ثلاثة على السوق والفترة والمنهج نفسه.</p></header>
    {accountChanged ? <WorkspaceReadState state="failure" message="تبدّل الحساب. لم نعرض الدليل أو إطار المقارنة السابق."/> : null}
    {!inspection ? <section className="rounded-3xl border border-white/10 bg-card/70 p-5"><SectionTitle title="دليل المحللين"/>
      {directory.isLoading ? <WorkspaceReadState state="loading" className="mt-3" message="جارٍ تحميل ملفات المحللين…" /> : directory.isError || !directory.data ? <WorkspaceReadState state="failure" className="mt-3" message="تعذرت قراءة ملفات المحللين. أعد القراءة للمحاولة مرة أخرى." onRetry={() => { void directory.refetch(); }} /> : !directory.data.items.length ? <WorkspaceReadState state="empty" className="mt-3" message="لا ملفات محللين متاحة لهذا الحساب." /> : <div className="mt-4 grid gap-3 md:grid-cols-2">
        {directory.data.items.map(analyst => <article key={analyst.code} className="rounded-xl border border-white/8 p-4">
          <h2 className="font-semibold">{analyst.name}{analyst.own ? " · ملفي" : ""}</h2><p className="mt-1 text-sm text-muted-foreground"><bdi>{analyst.code}</bdi></p>
          <div className="mt-3 flex flex-wrap gap-2"><Button asChild variant="outline" size="sm"><Link href={analystScopeLink(`/analysts/${encodeURIComponent(analyst.code)}`, market, days)}>عرض الملف</Link></Button><Button type="button" variant="outline" size="sm" aria-pressed={selected.includes(analyst.code)} disabled={selected.length === 3 && !selected.includes(analyst.code)} onClick={() => toggleAnalyst(analyst.code)}>{selected.includes(analyst.code) ? "إزالة من المقارنة" : "أضف للمقارنة"}</Button></div>
        </article>)}
      </div>}
    </section> : null}
    <section className="rounded-3xl border border-white/10 bg-card/70 p-5" aria-label={inspection ? "دليل المقارنة المأذون" : "مقارنة متكافئة"}>
      {inspection ? <div className="mb-4 flex flex-wrap items-center justify-between gap-3"><div tabIndex={-1} ref={evidenceHeading}><SectionTitle title="دليل المقارنة المأذون"/></div>
        <Button type="button" variant="outline" className="min-h-11" onClick={resume}>العودة إلى المقارنة</Button>
      </div> : <>
        <div tabIndex={-1} ref={compareHeading}><SectionTitle title="مقارنة متكافئة"/></div>
        <AnalystScopePicker market={market} days={days} onMarket={value => updateScope({market:value})} onDays={(value:AnalystDays) => updateScope({days:String(value)})}/>
        <p className="my-4 text-sm text-muted-foreground">لكل طرف تُقارن التوصيات المنشورة التي يحق لك رؤيتها فقط، حتى عند مقارنة ملفك. تُعرض المقامات كما هي بلا ترتيب أو عائد رأس مال.</p>
      </>}
      {!online ? <WorkspaceReadState state="failure" message="لا تتوفر قراءة المقارنة دون اتصال. لم نعرض نسخة قديمة." />
        : <ComparisonRead key={inspection ? `${inspection.request.code}:${inspection.request.token}` : "summary"}
          selection={selection} enabled={enabled} inspection={inspection} resumed={resumed} open={next => {setInspection(next); onInspect(true);}}/>}
    </section>
  </main></DashboardLayout>;
}

function ComparisonRead({selection, enabled, inspection, resumed, open}: {
  selection:FrameSelection; enabled:boolean; inspection:Inspection|null; resumed:Inspection|null; open:(inspection:Inspection)=>void;
}) {
  const {accountId,codes:selected,market,days} = selection;
  const explanation = inspection?.request;
  const comparison = trpc.capitalguard.compareAnalysts.useQuery(explanation ? {...selection,explanation} : selection, {
    enabled, gcTime:0, refetchOnMount:"always", refetchOnWindowFocus:"always", refetchOnReconnect:"always", retry:false,
  });
  const authorized = comparison.data?.authorization;
  const reports = comparison.data?.reports;
  const baseScope = reports?.[0]?.scope;
  const scopeMatches = Array.isArray(reports) && reports.length === selected.length
    && baseScope?.method && baseScope.created_from_utc && baseScope.created_through_utc
    && reports.every((report, i) => report?.analyst?.code === selected[i] && report.scope?.audience === "AUTHORIZED_PUBLISHED"
      && report.scope.market === market && report.scope.days === days && report.scope.method === baseScope.method
      && report.scope.created_from_utc === baseScope.created_from_utc && report.scope.created_through_utc === baseScope.created_through_utc);
  const authExplanation = authorized && "explanation" in authorized ? authorized.explanation : undefined;
  const explanationMatches = explanation ? authExplanation?.code === explanation.code
    && authExplanation.through === explanation.through && authExplanation.token === explanation.token : !authExplanation;
  const freshFrame = hasFreshAnalystAuthorization(enabled, comparison) && authorized?.accountId === accountId
    && authorized.market === market && authorized.days === days && Array.isArray(authorized.codes)
    && authorized.codes.length === selected.length && authorized.codes.every((code, i) => code === selected[i])
    && explanationMatches && scopeMatches ? comparison.data : undefined;
  const from = utcInstant(baseScope?.created_from_utc);
  const through = utcInstant(baseScope?.created_through_utc);
  const validWindow = from !== null && through !== null && through - from === days * 86_400_000;
  const frame = validWindow ? freshFrame : undefined;
  if (inspection) {
    if (enabled && comparison.isFetching) return <WorkspaceReadState state="loading" message="جارٍ إعادة التحقق من الدليل ونطاق المقارنة…"/>;
    const result = frame?.comparison_evidence;
    const validInspection = frame?.comparison_frame === inspection.request.token && frame.comparison_revision === inspection.revision
      && baseScope?.created_through_utc === inspection.request.through;
    const code = comparison.error?.data?.code;
    if (code === "CONFLICT") return <WorkspaceReadState state="failure" message="تغيّرت القراءة المأذونة. لم نعرض دليلاً من إطار المقارنة السابق. عُد للمقارنة لإعادة القراءة."/>;
    if (!enabled || code === "NOT_FOUND" || code === "FORBIDDEN") return <WorkspaceReadState state="failure" message={ANALYST_PROOF_NOT_ACCESSIBLE}/>;
    if (!validInspection || result === undefined || (result && result.code !== inspection.request.code)) {
      return <WorkspaceReadState state="failure" message="تعذرت إعادة التحقق من دليل المقارنة. لم تُعرض بيانات بديلة."/>;
    }
    if (!result) return <WorkspaceReadState state="empty" message="لا يوجد دليل مقاس متاح لهذا الطرف داخل إطار المقارنة."/>;
    return <article className="space-y-3 rounded-xl border border-white/10 p-4" aria-label="صف منشور مأذون من مجموعة المقارنة">
      <p className="text-sm text-muted-foreground">هذا صف مقاس واحد من المجموعة المنشورة المأذونة نفسها، لا نتيجة المقارنة كاملة.</p>
      <dl className="space-y-1 text-sm text-muted-foreground">
        <div className="flex flex-wrap gap-x-1"><dt>النطاق:</dt><dd>{market === "Spot" ? "فوري" : "عقود آجلة"} · {days} يومًا</dd></div>
        <div><dt>بداية نافذة الإنشاء (UTC)</dt><dd className="break-all"><bdi>{baseScope.created_from_utc}</bdi></dd></div>
        <div><dt>نهاية نافذة الإنشاء (UTC)</dt><dd className="break-all"><bdi>{baseScope.created_through_utc}</bdi></dd></div>
      </dl>
      <p className="break-words font-medium">{frame.reports.find(report => report.analyst.code === result.code)?.analyst.name} · <bdi>{result.row.ref}</bdi></p>
      <AnalystRecommendation row={result.row}/>
    </article>;
  }
  if (selected.length < 2) return <p>اختر محللين للبدء.</p>;
  if (enabled && comparison.isFetching) return <WorkspaceReadState state="loading" message="جارٍ التحقق من الوصول وتحميل المقارنة…"/>;
  if (!frame) return <WorkspaceReadState state="failure" message={freshFrame ? "الفترة المسجّلة لا تطابق فترة المقارنة. لم تُعرض النتائج." : "تعذر عرض المقارنة."}
    onRetry={enabled ? () => { void comparison.refetch({cancelRefetch:false}); } : undefined}/>;
  const token = frame.comparison_frame, revision = frame.comparison_revision;
  const displayChange = resumed ? (!revision || !baseScope
    ? "هذه قراءة جديدة. لم تتوفر بيانات تؤكد تطابقها مع إطار المقارنة السابق."
    : revision !== resumed.revision
    ? "تغيّرت مجموعة المقارنة أو نتائجها عند إعادة القراءة. هذه الأرقام تخص القراءة الحالية فقط."
    : baseScope.created_through_utc !== resumed.request.through
      ? "تحدّثت نافذة القراءة، ولم تتغير المجموعة المقاسة أو نتائجها."
      : "أُعيد التحقق؛ إطار المقارنة ونتائجه لم يتغيرا.") : null;
  return <>{displayChange ? <p role="status" className="mb-3 text-sm text-cyan-100">{displayChange}</p> : null}
    <div className="grid gap-3 lg:grid-cols-2">{frame.reports.map(report => <article key={report.analyst.code} className="min-w-0 rounded-xl border border-white/8 p-4">
      <h2 className="font-semibold">{report.analyst.name} · <bdi>{report.analyst.code}</bdi></h2>
      <AnalystScopedMetrics report={report} comparison/>
      {report.evidence_available && token && revision && baseScope && frameTag.test(token) && frameTag.test(revision)
        ? <Button type="button" variant="outline" className="mt-3 min-h-11" onClick={() => open({revision,request:{code:report.analyst.code,through:baseScope.created_through_utc,token}})}>تفسير المقارنة بدليل</Button>
        : <p className="mt-3 text-sm text-muted-foreground">لا يوجد دليل مقاس متاح لهذا الطرف في هذه القراءة.</p>}
    </article>)}</div></>;
}
