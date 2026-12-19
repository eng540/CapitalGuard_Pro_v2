import { useEffect, useState, type Ref } from "react";
import { Button } from "@/components/ui/button";
import { recordedDecimal, recordedPrice, recordedShare } from "@/lib/recommendation-chart-values";
import type { RecommendationChartLevel, RecommendationChartPlan } from "@shared/recommendation-chart";

export type ExitDraft = { entry: number | null; stop: number | null; targets: {price: number; percent: number}[] };
const unavailable = "غير متاح";
const numberText = (value: number | null) => value === null ? null : String(value);
const shareBasis = (share: string | null) => share === null ? unavailable : Number(share) === 100 ? "كامل" : Number(share) === 0 ? "لا إغلاق" : "جزئي";

function Value({ value, suffix = "" }: { value: string | null; suffix?: string }) {
  return value === null ? <span className="text-muted-foreground">{unavailable}</span> : <bdi dir="ltr" className="tabular-nums">{value}{suffix}</bdi>;
}

function draftLevels({entry, stop, targets}: ExitDraft): RecommendationChartLevel[] {
  return [
    {kind:"entry",number:null,price:numberText(entry),share_pct:null,distance_pct:null,reward_risk:null},
    {kind:"stop",number:null,price:numberText(stop),share_pct:null,distance_pct:null,reward_risk:null},
    ...targets.map((target, index) => ({kind:"target" as const,number:index+1,price:numberText(target.price),
      share_pct:numberText(target.percent),distance_pct:null,reward_risk:null})),
  ];
}

export default function ExitScenarios({ draft, draftProblem, draftKey, review, entryBasis, panelRef }: {
  draft: ExitDraft;
  draftProblem: string | null;
  draftKey: string;
  review?: RecommendationChartPlan;
  entryBasis: string;
  panelRef?: Ref<HTMLDetailsElement>;
}) {
  const [snapshot, setSnapshot] = useState<{key:string; levels:RecommendationChartLevel[]} | null>(null);
  const [rejectedKey, setRejectedKey] = useState<string | null>(null);
  useEffect(() => { setSnapshot(null); setRejectedKey(null); }, [draftKey]);
  const copy = () => {
    if (draftProblem) { setSnapshot(null); setRejectedKey(draftKey); return; }
    setSnapshot({key:draftKey,levels:draftLevels(draft)});
    setRejectedKey(null);
  };
  const signed = Array.isArray(review?.levels);
  const selected = snapshot?.key === draftKey ? snapshot.levels : [];
  const levels = signed ? review!.levels : selected;
  const entry = recordedPrice(levels.find(level => level?.kind === "entry")?.price);
  const hasMetricBasis = signed && entry !== null;
  const rows = levels.filter(level => level?.kind === "target" || level?.kind === "stop");

  return <details ref={panelRef} className="scroll-mt-3 rounded-2xl border border-cyan-300/25 bg-cyan-300/[.04] p-3 sm:p-4">
    <summary className="cursor-pointer font-semibold text-cyan-100">سيناريوهات الخروج قبل النشر</summary>
    <div className="mt-2 space-y-2 text-xs sm:text-sm">
      <p className="text-muted-foreground">للمراجعة فقط. لا يغيّر الجدول التوصية ولا ينشرها.</p>
      {!signed ? <Button type="button" size="sm" variant="outline" onClick={copy}>انسخ أسعار وحصص المسودة للعرض</Button> : null}
      {!signed && rejectedKey === draftKey && draftProblem ? <p role="alert" className="text-rose-200">رفض النسخ: {draftProblem}</p> : null}
      <p role="status" className="text-muted-foreground">{signed ? <>المصدر: مخطط المخاطر في المعاينة الموقّعة. {entryBasis}: <Value value={entry}/>.</> : selected.length ? <>المصدر: لقطة من المسودة. {entryBasis}: <Value value={entry}/>. النسبة وR غير متاحين بلا مخطط معاينة مطابق وسارٍ.</> : "أساس الحساب غير متاح. انسخ المسودة للعرض فقط، أو اطلب المعاينة الآمنة القائمة للحصول على أرقام مخطط المخاطر."}</p>
      <table className="w-full table-fixed text-right [overflow-wrap:anywhere]">
        <caption className="sr-only">سيناريوهات الأسعار والحصص من مخطط المخاطر</caption>
        <thead className="border-b border-white/15 text-cyan-100"><tr>
          <th scope="col" className="w-[22%] py-2">الخروج</th><th scope="col">السعر</th><th scope="col">الحصة</th><th scope="col" className="w-[24%]">عائد / خسارة %</th><th scope="col" className="w-[14%]"><bdi>R</bdi></th>
        </tr></thead>
        <tbody>{rows.length ? rows.map((level, index) => {
          const price = recordedPrice(level.price);
          const share = recordedShare(level.share_pct);
          const canShowMetric = hasMetricBasis && price !== null;
          return <tr key={index} className="border-b border-white/10 align-top">
            <th scope="row" className="py-2 font-medium">{level.kind === "stop" ? "الوقف" : <>الهدف <Value value={recordedDecimal(level.number)}/></>}</th>
            <td className="py-2 pl-1"><Value value={price}/></td>
            <td className="py-2 pl-1"><Value value={share} suffix="%"/>{share !== null ? <span className="block text-[0.65rem] text-muted-foreground">{shareBasis(share)}</span> : null}</td>
            <td className="py-2 pl-1"><Value value={canShowMetric ? recordedDecimal(level.distance_pct) : null} suffix="%"/></td>
            <td className="py-2"><Value value={canShowMetric ? recordedDecimal(level.reward_risk) : null} suffix="R"/></td>
          </tr>;
        }) : <tr><td colSpan={5} className="py-2 text-muted-foreground">غير متاح</td></tr>}</tbody>
      </table>
      <p className="text-muted-foreground">النسبة حركة السعر باتجاه الصفقة من الدخول، بلا رافعة أو رسوم. مضاعف R للهدف هو عائده مقابل مسافة الوقف الأولية. هذه أرقام لكل مستوى، غير موزونة بالحصة ولا تمثل نتيجة تنفيذ.</p>
      <p className="text-muted-foreground">الحصة المبيّنة من أصل الصفقة: أقل من 100% إغلاق جزئي، و100% كامل عند ذلك المستوى. باقي الحصة والعائد الجزئي الموزون أو الكلي: غير متاح؛ لا يقدّمها العقد.</p>
    </div>
  </details>;
}
