import { CoreReadStamp } from "@/components/TodayBoard";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { RiskField, RiskPlanResult, useRiskPlan } from "@/components/RiskPlan";
import { Button } from "@/components/ui/button";
import React, {useEffect, useRef, useState} from "react";

export type RiskPosition = {id:number;public_ref?:string|null;display_ref?:string|null;asset:string;side:"long"|"short";market:"Spot"|"Futures";entry:number;stop:number};
type Draft = {capital:string;risk:string;entry:string;leverage:string};
type Control = {draft:string;revision:number};
const assumptions = {capital:"",risk:"",entry:"",leverage:""};
const parse = (text:string) => /^\d+(?:\.\d+)?$/.test(text.trim()) ? Number(text) : NaN;
const difference = (left:number,right:number,places:number) => {
  const delta = Number((right-left).toFixed(places));
  return delta > 0 ? `+${delta}` : String(delta);
};

export default function OwnedPositionRisk({position,asOf,waiting,message,onRetry,onReturn}: {
  position:RiskPosition;asOf?:string;waiting:boolean;message?:string;onRetry:()=>void;onReturn:()=>void;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {heading.current?.focus();}, []);
  const [shared,setShared] = useState<{draft:Draft;revision:number}>({draft:assumptions,revision:0});
  const [stops,setStops] = useState<[Control,Control]>([{draft:"",revision:0},{draft:"",revision:0}]);
  const editShared = (field:keyof Draft) => (value:string) => setShared(previous => ({draft:{...previous.draft,[field]:value},revision:previous.revision+1}));
  const editStop = (index:0|1) => (draft:string) => setStops(previous => previous.map((item,i) => i === index ? {draft,revision:item.revision+1} : item) as [Control,Control]);
  const {capital,risk,entry,leverage} = shared.draft;
  const sharedInput = {capital:parse(capital),riskPercent:parse(risk),riskAmount:undefined,entry:parse(entry),side:position.side,leverage:parse(leverage)};
  const first = useRiskPlan({...sharedInput,stop:parse(stops[0].draft)},`${shared.revision}:${stops[0].revision}`);
  const second = useRiskPlan({...sharedInput,stop:parse(stops[1].draft)},`${shared.revision}:${stops[1].revision}`);
  const sharedValid = Object.values({capital:sharedInput.capital,risk:sharedInput.riskPercent,entry:sharedInput.entry,leverage:sharedInput.leverage})
    .every(value => Number.isFinite(value) && value > 0) && sharedInput.riskPercent <= 10 && sharedInput.leverage <= 125;
  const choices = [{name:"الافتراض الأول",calculation:first,index:0},{name:"الافتراض الثاني",calculation:second,index:1}] as const;
  const a = first.plan, b = second.plan;
  return <section aria-labelledby="owned-risk-heading" className="mx-auto max-w-[1100px] space-y-4">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <h1 ref={heading} tabIndex={-1} id="owned-risk-heading" className="text-2xl font-semibold">افتراضا مخاطر المركز</h1>
      <Button variant="outline" type="button" className="min-h-11" onClick={onReturn}>العودة إلى مراكزي</Button>
    </div>
    {message ? <WorkspaceReadState state={waiting ? "loading" : "failure"} message={message} onRetry={waiting ? undefined : onRetry}/> :
      <section aria-label="حقول المركز المسجّلة" className="space-y-3 rounded-2xl border border-white/10 bg-card/70 p-4">
        <h2 className="font-semibold">حقول المركز المسجّلة، للرجوع فقط</h2>
        <p><bdi className="break-all">{position.asset}</bdi> · {position.side === "long" ? "شراء" : "بيع"} · {position.market === "Spot" ? "سوق فورية" : "عقود آجلة"}</p>
        <CoreReadStamp source="لقطة المركز" time={asOf}/>
        <p className="text-sm">دخول مسجّل: <bdi>{position.entry}</bdi> · وقف مسجّل: <bdi>{position.stop}</bdi></p>
        <p className="text-sm text-muted-foreground">الوقت يخص قراءة المركز، لا رصد السوق. لا سعر حي ولا تعرّض نقدي فعلي في هذه القراءة، ولم تُنسخ الأسعار المسجّلة إلى الحاسبة.</p>
      </section>}
      {!message || waiting ? <><section aria-label="المدخلات اليدوية المشتركة" className="space-y-3 rounded-2xl border border-white/10 bg-card/70 p-4">
        <h2 className="font-semibold">مدخلات يدوية مشتركة</h2>
        <p className="text-sm text-muted-foreground">اكتب رأس المال ونسبة المخاطرة (حتى 10%) والدخول والرافعة الافتراضية (حتى 125). غيّر الوقف فقط بين الافتراضين. لا أوامر ولا حفظ.</p>
        <div className="grid gap-3 sm:grid-cols-2">
          <RiskField label="رأس المال الافتراضي" value={capital} onChange={editShared("capital")}/>
          <RiskField label="نسبة المخاطرة الافتراضية (%)" value={risk} onChange={editShared("risk")}/>
          <RiskField label="سعر الدخول الافتراضي" value={entry} onChange={editShared("entry")}/>
          <RiskField label="الرافعة الافتراضية" value={leverage} onChange={editShared("leverage")}/>
        </div>
      </section>
      <div className="grid gap-4 lg:grid-cols-2">{choices.map(({name,index,calculation}) =>
        <section key={index} aria-label={name} className="min-w-0 rounded-2xl border border-white/10 bg-card/70 p-4">
          <h2 className="mb-3 font-semibold">{name}</h2>
          <RiskField label={`الوقف اليدوي، ${name}`} value={stops[index].draft} onChange={editStop(index)}/>
          <Button type="button" className="mt-3 min-h-11 w-full" disabled={Boolean(message) || calculation.pending || !sharedValid || !(parse(stops[index].draft) > 0) || !Number.isFinite(parse(stops[index].draft))}
            onClick={calculation.run}>{`احسب ${name}`}</Button>
          {!message ? <RiskPlanResult calculation={calculation} hypothetical/> : null}
        </section>)}
      </div></> : null}
      {!message ? <section aria-label="الفرق بين الافتراضين" className="space-y-3 rounded-2xl border border-white/10 bg-card/70 p-4">
        <h2 className="font-semibold">الفرق بين الافتراضين</h2>
        {a && b ? <><p className="text-sm text-muted-foreground">ناتج الافتراض الثاني ناقص الأول. فروق افتراضية وليست قيماً للمركز المسجّل.</p>
          <dl className="grid gap-3 text-sm sm:grid-cols-2">
            <div><dt>فرق المخاطرة</dt><dd><bdi>{difference(a.riskAmount,b.riskAmount,2)} USDT</bdi></dd></div>
            <div><dt>فرق الكمية</dt><dd><bdi>{difference(a.quantity,b.quantity,6)}</bdi></dd></div>
            <div><dt>فرق القيمة الاسمية</dt><dd><bdi>{difference(a.notional,b.notional,2)} USDT</bdi></dd></div>
            {a.marginRequired !== undefined && b.marginRequired !== undefined ? <div><dt>فرق الهامش التقريبي</dt><dd><bdi>{difference(a.marginRequired,b.marginRequired,2)} USDT</bdi></dd></div> : null}
          </dl>
          <Button type="button" variant="outline" className="min-h-11" onClick={onReturn}>عد إلى المركز الذي بدأت منه</Button></> : <p className="text-sm text-muted-foreground">احسب الافتراضين بمدخلاتهما الحالية لعرض الفرق.</p>}
      </section> : null}
  </section>;
}
