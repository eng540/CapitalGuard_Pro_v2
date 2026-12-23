import { COSTS_LABEL_AR, adenTime } from "@/lib/face";
import React, { useEffect, useRef } from "react";
import { Archive } from "lucide-react";
import { Link, useSearch } from "wouter";
import { Button } from "@/components/ui/button";
import { CoreReadStamp } from "@/components/TodayBoard";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { recordedUtcTimestamp } from "@/lib/recommendation-chart-values";
import { trpc } from "@/lib/trpc";
import type { CoreClosedResults } from "../../../server/core-adapter";
import { analystClosedScope, closedResultEvidenceVersion, personalClosedScope } from "@shared/closed-results";
import { closedArchiveDetailHref, closedArchiveSelection } from "@/lib/workspace-navigation";
import { usePrivateReadOnline } from "@/lib/private-read-online";
import { hasFreshAnalystAuthorization as hasFreshAuthorization } from "@/lib/analyst-authorization-freshness";

type ClosedScope = CoreClosedResults["reports"][number];
type ClosedRow = ClosedScope["items"][number];
const muted = "text-xs leading-relaxed text-slate-300";
const coverage = {
  WEIGHTED_COMPLETE: "كامل على أساس الخروجات الموزونة",
  LAST_EXIT_ONLY: "أساس آخر خروج فقط؛ الكلي غير متاح",
  EXITS_INCOMPLETE: "خروجات غير مكتملة؛ الكلي غير متاح",
  UNCONFIRMED: "اكتمال النتيجة: غير متاح",
  NO_RESULT: "نتيجة قابلة للقياس: غير متاح",
};
const bases: Record<string, string> = { WEIGHTED_EXITS: "خروجات موزونة", LEGACY_LAST_EXIT: "آخر خروج قديم", EXITS_INCOMPLETE: "خروجات غير مكتملة" };
const why: Record<string, string> = {
  NOT_ACTIVATED: "لا تفعيل مسجّل", NO_RECORDED_RESULT: "لا نتيجة مسجّلة", NO_RESULT: "لا نتيجة مسجّلة",
  EXPIRED_BEFORE_ENTRY: "إغلاق دون تفعيل مسجّل", ADMINISTRATIVELY_CLOSED: "إغلاق إداري", OTHER_UNCLASSIFIED: "أساس الإغلاق غير متاح",
  EXITS_INCOMPLETE: "الخروجات الموثقة غير مكتملة",
};
const label = (key: string | null, dictionary: Record<string, string>) => key && Object.hasOwn(dictionary, key) ? dictionary[key] : "غير متاح";

export function ClosedResultFacts({ row }: {row: ClosedRow}) {
  const closedAt = row.closed_at ? adenTime(row.closed_at) : null;
  return <>
    <div className="flex flex-wrap items-baseline justify-between gap-1">
      <h4 className="text-sm font-semibold"><bdi>{row.asset}</bdi> · {row.market === "Spot" || row.market === "Futures" ? row.market : "غير مذكور في المصدر"}</h4>
      <p className="text-sm font-semibold text-cyan-100">{row.value === null ? "" : <>Result <bdi dir="ltr" className="tabular-nums">{row.value}%</bdi></>}</p>
    </div>
    <p className={muted}>الأساس: {label(row.basis,bases)} · {coverage[row.coverage]}</p>
    {row.coverage === "EXITS_INCOMPLETE" ? <p className={muted}>هذه قيمة مخزّنة؛ لا يثبت العقد أنها عائد جزئي محقّق أو عائد كامل.</p> : null}
    {row.value === null && row.reason ? <p className={muted}>سبب الغياب: {label(row.reason,why)}</p> : null}
    {closedAt ? <p className={muted}>أُغلقت (بتوقيت عدن): <time dateTime={row.closed_at ?? undefined}><bdi dir="ltr" className="tabular-nums">{closedAt}</bdi></time></p> : null}
    {row.value !== null ? <p className={muted}>{COSTS_LABEL_AR}</p> : null}
  </>;
}

type Selection = ReturnType<typeof closedArchiveSelection>;
function ResultRow({ row, scope, evidence, restored }: {row: ClosedRow; scope: ClosedScope["scope"]; evidence:boolean; restored:boolean}) {
  const item = useRef<HTMLLIElement>(null);
  useEffect(() => {
    if (!restored || !item.current) return;
    item.current.focus({preventScroll:true});
    item.current.scrollIntoView?.({block:"nearest"});
  }, [restored]);
  const ref = scope === personalClosedScope ? row.detail_ref : row.public_ref;
  const href = evidence && ref ? closedArchiveDetailHref(scope, ref)
    : scope === personalClosedScope && row.detail_ref ? `/recommendations?ref=${encodeURIComponent(row.detail_ref)}` : null;
  return <li ref={item} tabIndex={restored ? -1 : undefined} aria-current={restored ? "true" : undefined}
    className="min-w-0 space-y-1 rounded-lg border border-white/10 bg-slate-950/50 p-3 focus:outline-2 focus:outline-cyan-300">
    <ClosedResultFacts row={row}/>
    <div className={`flex flex-wrap items-baseline justify-between gap-2 ${muted}`}>
      {row.public_ref ? <span className="min-w-0 break-all">المرجع: <bdi>{row.public_ref}</bdi></span> : <span/>}
      {href ? <Link className="inline-flex min-h-11 items-center text-cyan-200 underline underline-offset-2" href={href}>فتح التفاصيل القائمة</Link>
        : null}
    </div>
  </li>;
}

function ArchiveScope({ report, evidence, selection }: {report: ClosedScope; evidence:boolean; selection:Selection}) {
  const analyst = report.scope === analystClosedScope;
  const hasRestorableRow = selection?.scope === report.scope && report.items.filter(row => row.public_ref === selection.ref).length === 1;
  const title = analyst ? "توصياتي المغلقة" : "صفقاتي الشخصية المغلقة";
  return <section className="min-w-0 rounded-xl border border-white/10 p-3" aria-label={title}>
    <h3 className="font-semibold text-cyan-100">{title}</h3>
    <p className={`mt-1 ${muted}`}>{analyst ? "توصيات المحلل المملوكة لهذا الحساب" : "صفقات الحساب الفردية الشخصية؛ القياس للمفعّلة منها"} · جميع الأسواق ضمن النافذة المعروضة.</p>
    <p className={`mt-1 ${muted}`}>المغلقة المعروضة: <bdi>{report.closed_count}</bdi> · مقام القياس: <bdi>{report.denominator}</bdi>، من المغلقة ذات النتيجة المقاسة في هذه النافذة.</p>
    <p className={`mt-1 ${muted}`}>مزيج الأسس المعروفة للصفوف المقاسة: {Object.entries(report.basis_mix).map(([basis,count]) => <span className="me-2 inline-block" key={basis}>{label(basis,bases)}: <bdi>{count}</bdi></span>)}{Object.keys(report.basis_mix).length === 0 ? "غير متاح" : null}</p>
    {report.has_more ? <p className={`mt-1 ${muted}`}>توجد مغلقات أخرى خارج هذه النافذة.</p> : null}
    {report.items.length ? <ul className="mt-3 grid max-h-[34rem] gap-2 overflow-y-auto rounded-lg focus-visible:outline-2 focus-visible:outline-cyan-300 xl:grid-cols-2" aria-label={`سجلات ${title}`} tabIndex={0}>
      {report.items.map((row,index)=><ResultRow key={`${row.public_ref ?? "missing"}-${index}`} row={row} scope={report.scope} evidence={evidence}
        restored={hasRestorableRow && row.public_ref === selection?.ref}/>)}
    </ul> : <p className={`mt-3 ${muted}`}>لا سجلات مغلقة في هذا النطاق.</p>}
  </section>;
}

function ArchiveConnection({ accountId }: {accountId:number}) {
  const online = usePrivateReadOnline();
  return online ? <ArchiveRead accountId={accountId}/> : <div id="closed-results-content" className="mt-3">
    <WorkspaceReadState state="failure" message="قراءة أرشيف النتائج غير متاحة دون اتصال."/>
  </div>;
}

function ArchiveRead({ accountId }: {accountId:number}) {
  const selection = closedArchiveSelection(useSearch());
  const query = trpc.capitalguard.closedResultsArchive.useQuery({accountId}, {retry:false, gcTime:0,
    refetchOnMount:"always", refetchOnReconnect:"always", refetchOnWindowFocus:"always"});
  const paused = query.fetchStatus === "paused";
  const fresh = hasFreshAuthorization(!paused, query);
  const read = fresh && query.data?.state === "ready" && query.data.accountId === accountId ? query.data.read : undefined;
  const refusal = query.error?.data?.code === "FORBIDDEN" || query.error?.data?.code === "UNAUTHORIZED";
  return <div id="closed-results-content" className="mt-3 space-y-2">
    <CoreReadStamp source="أرشيف النتائج المغلقة" time={read?.as_of} refreshing={Boolean(read) && query.isFetching}/>
    {paused ? <WorkspaceReadState state="failure" message="قراءة أرشيف النتائج غير متاحة دون اتصال."/>
      : query.isError ? <WorkspaceReadState state="failure" message={refusal ? "تعذر التحقق من هوية حساب الأرشيف. أعد فتح التطبيق من حسابك الموثق." : "تعذر تحميل أرشيف النتائج ."}
          onRetry={refusal ? undefined : () => { void query.refetch({cancelRefetch:false}); }}/>
      : query.isLoading || query.isFetching ? <WorkspaceReadState state="loading" message="جارٍ قراءة النتائج المغلقة…"/>
      : read ? <>
          <p className={muted}>أحدث المغلقات بحسب وقت الإغلاق المسجّل، وما بلا وقت في نهاية الترتيب. حدّ كل نطاق: <bdi>{read.coverage.limit_per_scope}</bdi> سجلاً. النتيجة عائد سعري بلا رافعة، ليست عائد رأس مال.</p>
          {selection && !read.reports.some(report => report.scope === selection.scope && report.items.some(row => row.public_ref === selection.ref))
            ? <p role="status" className={muted}>السجل المطلوب غير متاح في قراءة الأرشيف الحالية.</p> : null}
          <div className="grid items-start gap-2 lg:grid-cols-2">{read.reports.map(report => <ArchiveScope key={report.scope} report={report}
            selection={selection} evidence={read.evidence_version === closedResultEvidenceVersion}/>)}</div>
        </> : <p className={muted}><strong>أرشيف النتائج: غير متاح.</strong> {query.data?.state === "unavailable" && "reason" in query.data && query.data.reason ? query.data.reason : "هذا لا يعني أن السجل خالٍ من المغلقات."}</p>}
  </div>;
}

export default function ClosedResultsArchive({open,onToggle,accountId}: {open:boolean; onToggle:()=>void; accountId?:number}) {
  return <section id="closed-results" aria-labelledby="closed-results-heading" tabIndex={-1} className="mt-6 min-w-0 scroll-mt-6 rounded-2xl border border-cyan-300/20 bg-card/70 p-3 outline-none focus-visible:outline-2 focus-visible:outline-cyan-300 sm:p-5">
    <div className="flex flex-wrap items-start justify-between gap-2">
      <div><h2 id="closed-results-heading" className="flex items-center gap-2 font-semibold text-cyan-100"><Archive className="size-4" aria-hidden="true"/>أرشيف نتائجي المغلقة</h2>
        <p className={`mt-1 ${muted}`}>المغلقات المسجّلة ونتيجة كل سجل وأساسها. لا تدخل المفتوحة أو الملغاة، ولا تُمزج الصفقات الشخصية بتوصيات المحلل.</p></div>
      <Button type="button" variant="outline" aria-expanded={open} aria-controls="closed-results-content" onClick={onToggle}>{open ? "إخفاء الأرشيف" : "عرض الأرشيف"}</Button>
    </div>
    {open && accountId ? <ArchiveConnection key={accountId} accountId={accountId}/> : <div id="closed-results-content" hidden/>}
  </section>;
}
