import React, { useId, useState } from "react";
import { Calculator } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { parseRiskInput } from "@/lib/position-risk-input";
import { calculatePositionRisk, type RiskSide } from "@shared/position-risk";

export type PositionRiskSeed = { entry:string; stop:string; side:RiskSide; source:string; expiresAt?:number };
type Fields = {capital:string; percent:string; entry:string; stop:string; side:RiskSide};
type FieldName = Exclude<keyof Fields,"side">;
const fields: Array<{name:FieldName; label:string}> = [
  {name:"capital",label:"رأس المال"}, {name:"percent",label:"نسبة المخاطرة (%)"},
  {name:"entry",label:"سعر الدخول الافتراضي"}, {name:"stop",label:"سعر وقف الخسارة"},
];
const messages = {
  capital:"أدخل رأس مال موجباً بصيغة رقمية.", percent:"أدخل نسبة مخاطرة أكبر من صفر وحتى 10%.",
  entry:"أدخل سعر دخول موجباً بصيغة رقمية.", stop:"أدخل سعر وقف موجباً بصيغة رقمية.",
};
const show = new Intl.NumberFormat("en",{maximumSignificantDigits:10,useGrouping:false});
const note = "text-xs leading-relaxed text-slate-300";

export default function PositionRiskCalculator({seed, unavailableSeedNote}: {seed?: PositionRiskSeed; unavailableSeedNote?: string}) {
  const id = useId();
  const [values,setValues] = useState<Fields>({capital:"", percent:"", entry:"", stop:"",side:"long"});
  const [copied,setCopied] = useState<string>();
  const [copyError,setCopyError] = useState(false);
  const [showResult,setShowResult] = useState(false);
  const parsed = {
    capital:parseRiskInput(values.capital,true), percent:parseRiskInput(values.percent),
    entry:parseRiskInput(values.entry,true), stop:parseRiskInput(values.stop,true),
  };
  const invalid = {capital:parsed.capital === null, percent:parsed.percent === null || parsed.percent > 10,
    entry:parsed.entry === null, stop:parsed.stop === null};
  const result = !showResult || invalid.percent || parsed.capital === null || parsed.percent === null || parsed.entry === null || parsed.stop === null
    ? null : calculatePositionRisk({capital:parsed.capital,riskPercent:parsed.percent,entry:parsed.entry,stop:parsed.stop,side:values.side});
  const geometryError = result && !result.ok ? result.reason === "STOP_EQUALS_ENTRY" ? "سعر الوقف يساوي سعر الدخول؛ أدخل سعرين مختلفين."
    : result.reason === "STOP_DIRECTION_INVALID" ? values.side === "long" ? "للشراء يجب أن يكون الوقف أقل من الدخول." : "للبيع يجب أن يكون الوقف أعلى من الدخول."
    : "تعذر تمثيل هذه القيم بأمان؛ راجع المدخلات." : null;
  const change = (name: keyof Fields, value: string) => {
    if (name === "entry" || name === "stop" || name === "side") { setCopied(undefined); setCopyError(false); }
    setValues(current=>({...current,[name]:value}));
    setShowResult(false);
  };
  return <details className="rounded-2xl border border-cyan-300/20 bg-cyan-300/[.035] p-3 sm:p-4">
    <summary className="cursor-pointer font-semibold text-cyan-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-cyan-300"><Calculator className="me-1 inline size-4" aria-hidden="true"/>حاسبة حجم الصفقة بالمخاطرة</summary>
    <div className="mt-3 space-y-3">
      <p className={note}>تقدير لاتخاذ القرار فقط. استخدم وحدة التسعير نفسها لرأس المال والدخول والوقف. لا يغيّر الحساب التوصية ولا يسجّل حجماً فيها.</p>
      {seed ? <Button type="button" size="sm" variant="outline" onClick={()=>{
        if (seed.expiresAt !== undefined && !(seed.expiresAt > Date.now())) { setCopyError(true); return; }
        setCopyError(false);
        setValues(current=>({...current,entry:seed.entry,stop:seed.stop,side:seed.side}));setCopied(seed.source);setShowResult(false);
      }}>انسخ الدخول والوقف والاتجاه إلى الحاسبة</Button> : unavailableSeedNote ? <p className={note}>{unavailableSeedNote}</p> : null}
      {copyError ? <p role="alert" className="text-xs text-rose-200">انتهت معاينة السوق؛ لم تُنسخ أي قيم. اطلب معاينة جديدة أو أدخل أسعاراً افتراضية.</p> : null}
      {copied ? <p role="status" className={note}>{copied} نُسخت القيم للحاسبة فقط ولا تتحدث مع المسودة تلقائياً.</p> : null}
      <form noValidate onSubmit={event=>{event.preventDefault();event.stopPropagation();setShowResult(true);}} className="space-y-3">
        <div className="grid grid-cols-2 gap-2 lg:grid-cols-3">
          {fields.map(({name,label})=><label key={name} htmlFor={`${id}-${name}`} className="min-w-0 space-y-1 text-sm"><span id={`${id}-${name}-label`}>{label}</span>
            <Input aria-labelledby={`${id}-${name}-label`} id={`${id}-${name}`} inputMode="decimal" autoComplete="off" maxLength={64} value={values[name]}
              aria-invalid={showResult && (invalid[name] || (name === "stop" && Boolean(geometryError)))}
              aria-describedby={showResult && invalid[name] ? `${id}-${name}-error` : name === "stop" && geometryError ? `${id}-geometry` : undefined}
              onChange={event=>change(name,event.target.value)}/>
            {showResult && invalid[name] ? <span id={`${id}-${name}-error`} className="block text-xs text-rose-200">{messages[name]}</span> : null}
          </label>)}
          <label htmlFor={`${id}-side`} className="col-span-2 space-y-1 text-sm lg:col-span-1"><span>اتجاه الصفقة في الحاسبة</span>
            <select id={`${id}-side`} value={values.side} onChange={event=>change("side",event.target.value)} className="h-9 w-full rounded-md border border-input bg-background px-2"><option value="long">شراء</option><option value="short">بيع</option></select>
          </label>
        </div>
        <Button type="submit" size="sm">احسب حجم الصفقة</Button>
      </form>
      {showResult && Object.values(invalid).some(Boolean) ? <p role="alert" className="text-sm text-rose-200">راجع الحقول المحددة قبل الحساب.</p> : null}
      {geometryError ? <p id={`${id}-geometry`} role="alert" className="text-sm text-rose-200">{geometryError}</p> : null}
      {result?.ok ? <section aria-label="نتيجة حساب حجم الصفقة" aria-live="polite" className="rounded-xl border border-white/10 bg-slate-950/40 p-3">
        <h3 className="font-semibold text-cyan-100">حجم تقديري، لا كمية تنفيذ</h3>
        <dl className="mt-2 grid grid-cols-2 gap-2 text-sm">
          <div><dt>مبلغ المخاطرة</dt><dd className="break-all"><bdi>{show.format(result.riskAmount)}</bdi> بوحدة التسعير</dd></div>
          <div><dt>مسافة الوقف (قيمة)</dt><dd className="break-all"><bdi>{show.format(result.distance)}</bdi> لكل وحدة من الأصل</dd></div>
          <div><dt>مسافة الوقف من الدخول (%)</dt><dd className="break-all"><bdi>{show.format(result.distancePct)}%</bdi></dd></div>
          <div><dt>الحجم/الكمية التقديرية</dt><dd className="break-all"><bdi>{show.format(result.quantity)}</bdi> وحدة من الأصل</dd></div>
        </dl>
        <p className={`mt-2 ${note}`}>المبلغ = رأس المال × نسبة المخاطرة ÷ 100. المسافة = الفرق المطلق بين الدخول والوقف؛ نسبتها = المسافة ÷ الدخول × 100. الكمية = مبلغ المخاطرة ÷ المسافة.</p>
      </section> : null}
      <p className={note}>هذا تقدير خطي يفترض التنفيذ عند الأسعار المدخلة. لا يحسب الرسوم أو الانزلاق أو الرافعة أو التصفية أو حجم عقد المنصة؛ وقد تتجاوز الخسارة الفعلية هذا المبلغ.</p>
    </div>
  </details>;
}
