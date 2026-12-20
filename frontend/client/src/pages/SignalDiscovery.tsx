import React, { useCallback, useEffect, useRef, useState } from "react";
import DashboardLayout from "@/components/DashboardLayout";
import { SectionTitle, StatusPill } from "@/components/finance-ui";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { Button } from "@/components/ui/button";
import { trpc } from "@/lib/trpc";
import { useAuth } from "@/_core/hooks/useAuth";
import { hasFreshAnalystAuthorization } from "@/lib/analyst-authorization-freshness";
import { analystProofHref } from "@/lib/workspace-navigation";
import { canOpenWorkspace } from "@shared/workspace-access";
import { usePrivateReadOnline } from "@/lib/private-read-online";
import { AuthorizedProofContent, useAuthorizedProof, type ProofSelection } from "./AnalystDossier";
import type { CoreSignalDiscoveryItem } from "../../../server/core-adapter";
import { Link } from "wouter";

type Filters = {asset?:string;windowDays:number;minPnlPct?:number};
const identity = ({code,ref,market}:ProofSelection) => `${code}:${market}:${ref}`;
function selection(signal:CoreSignalDiscoveryItem):ProofSelection|null {
  return analystProofHref(signal.analyst_code,signal.public_ref,signal.proof_market)
    ? {code:signal.analyst_code!,ref:signal.public_ref!,market:signal.proof_market!} : null;
}

export default function SignalDiscovery() {
  const auth = useAuth();
  return <DiscoveryWorkspace key={auth.user ? `${auth.user.id}:${auth.user.openId}` : "unverified"} auth={auth}/>;
}

function DiscoveryWorkspace({auth}: {auth:ReturnType<typeof useAuth>}) {
  const online = usePrivateReadOnline();
  const [asset,setAsset] = useState("");
  const [windowDays,setWindowDays] = useState("30");
  const [minPnlPct,setMinPnlPct] = useState("");
  const [filters,setFilters] = useState<Filters>({windowDays:30});
  const [chosen,setChosen] = useState<ProofSelection[]>([]);
  const [view,setView] = useState<"list"|"review"|"proof">("list");
  const [proof,setProof] = useState<ProofSelection|null>(null);
  const [restoring,setRestoring] = useState<string|null>(null);
  const [removed,setRemoved] = useState<string[]>([]);
  const accountId = auth.user?.id ?? 0;
  const allowed = Boolean(!auth.loading && !auth.error && auth.user && canOpenWorkspace(auth.user.role,"analysts"));
  const openProof = (selected:ProofSelection) => {setProof(selected);setRestoring(identity(selected));setView("proof");};
  const returnToReview = () => {setProof(null);setView("review");};
  const returnToList = () => {if (!restoring) setRestoring(chosen[0] ? identity(chosen[0]) : "none");setView("list");};
  const remove = useCallback((key:string) => {
    setRemoved(current=>current.includes(key) ? current : [...current,key]);setChosen(current=>current.some(item=>identity(item)===key) ? current.filter(item=>identity(item)!==key) : current);
  }, []);
  const flip = (item:ProofSelection) => setChosen(current => current.some(row=>identity(row)===identity(item))
    ? current.filter(row=>identity(row)!==identity(item)) : current.length<2 ? [...current,item] : current);
  const draft = {asset:asset.trim().toUpperCase()||undefined,windowDays:Number(windowDays),minPnlPct:minPnlPct.trim()?Number(minPnlPct):undefined};
  const hasUnappliedFilters = draft.asset!==filters.asset || draft.windowDays!==filters.windowDays || draft.minPnlPct!==filters.minPnlPct;
  const apply = (event:React.FormEvent) => {event.preventDefault(); if (hasUnappliedFilters) {
    setFilters(draft);setChosen([]);setRestoring(null);setRemoved([]);
  }};
  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[1280px]">
    <header className="mb-8"><h1 className="text-3xl font-semibold">اكتشاف الإشارات المنشورة</h1>
      <p className="mt-2 text-sm text-muted-foreground">تعرض هذه القراءة إشارات منشورة ضمن نطاق مأذون فقط. لا تنشئ توصيات أو تنفذ صفقات.</p></header>
    {view === "list" ? <form onSubmit={apply} className="rounded-3xl border border-white/8 bg-card/70 p-5">
      <SectionTitle title="فلاتر البحث"/>
      <div className="mt-4 grid gap-3 md:grid-cols-[1fr_180px_180px_auto]">
        <label>الأصل<input className="mt-1 w-full rounded-xl border border-white/10 bg-slate-950/60 p-2" maxLength={24} value={asset} onChange={e=>setAsset(e.target.value)} placeholder="BTCUSDT"/></label>
        <label>الفترة بالأيام<input className="mt-1 w-full rounded-xl border border-white/10 bg-slate-950/60 p-2" value={windowDays} onChange={e=>setWindowDays(e.target.value)} type="number" min="1" max="3650" required/></label>
        <label>الحد الأدنى للعائد السعري (%)<input className="mt-1 w-full rounded-xl border border-white/10 bg-slate-950/60 p-2" value={minPnlPct} onChange={e=>setMinPnlPct(e.target.value)} type="number" step="any"/></label>
        <Button type="submit" className="self-end bg-cyan-400 text-slate-950 hover:bg-cyan-300">تطبيق</Button>
      </div>
      {hasUnappliedFilters ? <p role="status" className="mt-3 text-sm text-amber-200">لم تُطبَّق تعديلات الفلاتر. اضغط «تطبيق» للقراءة بالقيم الجديدة.</p> : null}
    </form> : null}
    {!online ? <WorkspaceReadState state="failure" className="mt-4" message="لا اتصال لإعادة التحقق من الإشارات. لم نعرض نتائج سابقة."/>
      : !allowed && view !== "list" ? <WorkspaceReadState state="failure" message="تعذّر التحقق من صلاحية هذه المراجعة للحساب الحالي."/>
      : view === "proof" && proof ? <DiscoveryProof selection={proof} accountId={accountId} allowed={allowed} onReturn={returnToReview} onRemove={remove}/>
      : <DiscoveryFrame key={view} filters={filters} allowed={allowed} accountId={accountId} chosen={chosen} reviewing={view==="review"}
          removed={removed} restoring={restoring} onRestored={()=>setRestoring(null)} onFlip={flip} onRemove={remove}
          onReview={()=>setView("review")} onProof={openProof} onReturn={returnToList}/>}
    {!online && view !== "list" ? <Button type="button" variant="outline" className="mt-3" onClick={view==="proof"?returnToReview:returnToList}>
      {view==="proof" ? "العودة إلى قائمة المراجعة" : "العودة إلى نتائج الاكتشاف"}</Button> : null}
  </main></DashboardLayout>;
}

function DiscoveryFrame({filters,allowed,accountId,chosen,reviewing,removed,restoring,onRestored,onFlip,onRemove,onReview,onProof,onReturn}: {
  filters:Filters;allowed:boolean;accountId:number;chosen:ProofSelection[];reviewing:boolean;removed:string[];restoring:string|null;
  onRestored:()=>void;onFlip:(selection:ProofSelection)=>void;onRemove:(key:string)=>void;onReview:()=>void;onProof:(selection:ProofSelection)=>void;onReturn:()=>void;
}) {
  const signals = trpc.capitalguard.signalDiscovery.useQuery({...filters,approvedScopeOnly:true},
    {gcTime:0,refetchOnMount:"always",refetchOnWindowFocus:"always",refetchOnReconnect:"always"});
  const coverage = signals.data?.coverage;
  const unavailable = !signals.isError && signals.data && coverage?.scope === "UNAVAILABLE";
  const examined = coverage?.examined_count;
  const items = signals.data?.items;
  const ready = !signals.isError && signals.fetchStatus !== "paused" && coverage?.scope === "APPROVED_PUBLISHED_ONLY" &&
    typeof examined === "number" && Number.isSafeInteger(examined) && examined >= 0 &&
    Number.isSafeInteger(coverage.limit) && coverage.limit > 0 && examined <= coverage.limit &&
    Array.isArray(items) && items.length <= examined && signals.data?.window_days === filters.windowDays;
  const fresh = hasFreshAnalystAuthorization(Boolean(ready && allowed),signals);
  const shownItems = items?.filter(item => {
    const option = selection(item);
    return !option || !removed.includes(identity(option));
  });
  const indexed = new Map<string,CoreSignalDiscoveryItem>();
  const ambiguous = new Set<string>();
  if (fresh) for (const item of shownItems ?? []) {
    const key = selection(item);
    if (!key || (filters.asset !== undefined && item.asset.toUpperCase() !== filters.asset)
      || (filters.minPnlPct !== undefined && (typeof item.pnl_pct !== "number" || !Number.isFinite(item.pnl_pct) || item.pnl_pct < filters.minPnlPct))) continue;
    const id = identity(key);
    if (indexed.has(id)) ambiguous.add(id);
    indexed.set(id,item);
  }
  for (const id of Array.from(ambiguous)) indexed.delete(id);
  const section = useRef<HTMLElement>(null);
  useEffect(() => {
    if (reviewing || !restoring || signals.isLoading || signals.isFetching) return;
    const target = fresh && indexed.has(restoring) ? document.getElementById(`discovered-${restoring}`) : null;
    (target ?? section.current)?.focus();
    onRestored();
  }, [reviewing, restoring, signals.isLoading, signals.isFetching, fresh, indexed, onRestored]);
  const retry = () => {void signals.refetch({cancelRefetch:false});};
  if (reviewing) return <section aria-label="قائمة مراجعة الإشارات" className="mt-6 space-y-3 rounded-3xl border border-white/10 bg-card/70 p-5">
    <div className="flex flex-wrap items-center justify-between gap-2"><SectionTitle title="قائمة مراجعة الإشارات"/>
      <Button type="button" variant="outline" className="min-h-11" onClick={onReturn}>العودة إلى نتائج الاكتشاف</Button></div>
    <p className="text-sm text-muted-foreground">اختيار مؤقت من فلاترك المطبّقة. نعيد قراءة كل إشارة ودليلها؛ لا حفظ ولا توصية ولا تنفيذ.</p>
    <p className="text-xs text-muted-foreground">الأصل: <bdi>{filters.asset ?? "جميع الأصول المأذونة"}</bdi> · {filters.windowDays} يومًا · {filters.minPnlPct===undefined ? "دون حد أدنى" : <bdi>{filters.minPnlPct}%</bdi>}</p>
    {removed.length ? <p role="status">أُزيل من القائمة ما لم يعد متاحًا للقراءة المأذونة.</p> : null}
    {signals.isFetching || signals.isLoading ? <WorkspaceReadState state="loading" message="جارٍ إعادة قراءة الإشارات بنفس الفلاتر…"/>
      : !fresh ? <WorkspaceReadState state="failure" message="تعذّر التحقق من قراءة الاكتشاف الحالية. لم نعرض إشارات سابقة." onRetry={retry}/>
      : chosen.length ? <div className="grid gap-3 md:grid-cols-2">{chosen.map(item=>
        <ReviewedSignal key={identity(item)} item={item} signal={indexed.get(identity(item))} accountId={accountId}
          allowed={allowed} restore={restoring===identity(item)} onRemove={onRemove} onProof={onProof}/>)}</div>
      : <WorkspaceReadState state="empty" message="لا إشارات مأذونة باقية في قائمة المراجعة."/>}
  </section>;
  return <section ref={section} tabIndex={-1} aria-label="الإشارات المطابقة" className="mt-6 rounded-3xl border border-white/8 bg-card/70 p-5">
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
          {allowed && indexed.size ? <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-white/10 p-3 text-sm">
            <span aria-live="polite">قائمة مؤقتة: {chosen.length} من إشارتين.</span>
            <Button type="button" variant="outline" disabled={chosen.length !== 2 || !fresh} onClick={onReview}>راجع الإشارتين</Button>
          </div> : null}
          {removed.length ? <p role="status" className="mt-3 text-sm">لا تُستعاد في القائمة إشارات لم يعد دليلها مأذونًا.</p> : null}
          {!shownItems?.length ? <WorkspaceReadState state="empty" message={items.length ? "لا إشارات متاحة للعرض بعد إعادة التحقق." : "لا توجد إشارات مطابقة في هذه القراءة."} className="mt-3"/>
            : <div className="mt-4 grid gap-3 md:grid-cols-2 xl:grid-cols-3">{shownItems.map((signal,index) => {
              const option = selection(signal);
              const key = option ? identity(option) : undefined;
              const href = fresh && option && key && indexed.has(key) ? analystProofHref(option.code,option.ref,option.market) : null;
              const pinned = Boolean(key && chosen.some(row=>identity(row)===key));
              return <SignalCard key={`${signal.public_ref ?? signal.asset}:${index}`} signal={signal} marker={key && indexed.has(key) ? key : undefined}>
                {href && <Button asChild variant="outline" size="sm"><Link href={href}>فتح الإثبات</Link></Button>}
                {option && key && indexed.has(key) ? <Button type="button" variant="outline" size="sm" aria-pressed={pinned}
                  disabled={chosen.length===2 && !pinned} onClick={()=>onFlip(option)} aria-label={`${pinned ? "أزل" : "اختر"} ${option.ref} ${pinned ? "من المراجعة" : "للمراجعة"}`}>
                  {pinned ? "إزالة من القائمة" : "اختر للمراجعة"}
                </Button> : null}
              </SignalCard>;
            })}</div>}
        </>}
  </section>;
}

function SignalCard({signal,marker,children}: {signal:CoreSignalDiscoveryItem;marker?:string;children:React.ReactNode}) {
  return <article id={marker ? `discovered-${marker}` : undefined} tabIndex={marker ? -1 : undefined} className="min-w-0 rounded-2xl border border-white/8 bg-white/[.025] p-4">
    <div className="flex flex-wrap items-start justify-between gap-3"><div><p className="break-all font-mono text-xs text-cyan-200"><bdi>{signal.public_ref ?? "غير متاح"}</bdi></p>
      <h2 className="mt-2 break-all font-semibold"><bdi>{signal.asset}</bdi></h2>
      <p className="text-sm">{signal.side === "LONG" ? "شراء" : signal.side === "SHORT" ? "بيع" : "اتجاه غير متاح"}</p></div><StatusPill value={signal.status}/></div>
    <p className="mt-3 text-sm">المحلل: {signal.analyst_name ?? signal.analyst_code ?? "غير متاح"}</p>
    <dl className="mt-3 text-sm"><dt>النتيجة السعرية المقاسة (لا عائد رأس مال)</dt>
      <dd className="font-semibold">{typeof signal.pnl_pct === "number" && Number.isFinite(signal.pnl_pct) ? `${signal.pnl_pct.toFixed(2)}%` : "غير متاحة"}</dd><dt className="mt-2">تاريخ الإنشاء</dt><dd>{signal.created_at && Number.isFinite(Date.parse(signal.created_at)) ? new Date(signal.created_at).toLocaleDateString("ar-SA") : "غير متاح"}</dd></dl>
    <div className="mt-3 flex flex-wrap items-center gap-2">{children}</div>
  </article>;
}

function ReviewedSignal({item,signal,accountId,allowed,restore,onRemove,onProof}: {
  item:ProofSelection;signal:CoreSignalDiscoveryItem|undefined;accountId:number;allowed:boolean;restore:boolean;onRemove:(key:string)=>void;onProof:(item:ProofSelection)=>void;
}) {
  const verification = useAuthorizedProof(item,accountId,allowed && Boolean(signal));
  const remove = !signal || verification.denied;
  const key = identity(item);
  const proofButton = useRef<HTMLButtonElement>(null);
  const focusDone = useRef(false);
  useEffect(()=>{if(remove) onRemove(key);},[remove,key,onRemove]);
  useEffect(()=>{
    if (restore && !focusDone.current && proofButton.current) {proofButton.current.focus();focusDone.current=true;}
  },[restore,verification.row]);
  if (remove) return null;
  if (verification.read.isFetching || verification.read.isPending) return <WorkspaceReadState state="loading" message="جارٍ التحقق من صلاحية الإشارة…"/>;
  if (!verification.row || !verification.report) return <WorkspaceReadState state="failure" message="تعذّر تأكيد إحدى الإشارات الآن. لم نعرض بياناتها."
    onRetry={()=>{void verification.read.refetch({cancelRefetch:false});}}/>;
  return <SignalCard signal={signal}>
    <Button ref={proofButton} type="button" variant="outline" className="min-h-11" onClick={()=>onProof(item)}>افتح إثبات الإشارة <bdi>{item.ref}</bdi></Button>
  </SignalCard>;
}

function DiscoveryProof({selection:chosen,accountId,allowed,onReturn,onRemove}: {selection:ProofSelection;accountId:number;allowed:boolean;onReturn:()=>void;onRemove:(key:string)=>void}) {
  const proof = useAuthorizedProof(chosen,accountId,allowed);
  const title = useRef<HTMLHeadingElement>(null);
  const key = identity(chosen);
  useEffect(()=>{if(proof.denied) onRemove(key);},[proof.denied,key,onRemove]);
  useEffect(()=>{title.current?.focus();},[]);
  return <section aria-label="إثبات الإشارة المختارة" className="space-y-3">
    <div className="flex flex-wrap items-center justify-between gap-2"><h2 ref={title} tabIndex={-1} className="font-semibold">إثبات الإشارة المختارة</h2>
      <Button type="button" variant="outline" className="min-h-11" onClick={onReturn}>العودة إلى قائمة المراجعة</Button></div>
    <AuthorizedProofContent verification={proof}/>
  </section>;
}
