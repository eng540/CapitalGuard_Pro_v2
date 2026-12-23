import { KpiCard } from "@/components/finance-ui";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { trpc } from "@/lib/trpc";
import { Gauge, ShieldCheck, Target, Wallet } from "lucide-react";
import React, {useId,useState} from "react";

export type RiskPlanInput = {capital:number;riskPercent:number;riskAmount?:number;entry:number;stop:number;side:"long"|"short";leverage:number};

/** Both views read the same result contract, with the same submitted-input guard. */
export function useRiskPlan(input:RiskPlanInput, revision?:string) {
  const planner = trpc.capitalguard.riskPlan.useMutation(revision === undefined ? undefined : {gcTime:0});
  const [submittedRevision,setSubmittedRevision] = useState<string>();
  const submitted = planner.variables;
  const matchesDraft = submitted !== undefined && revision === submittedRevision && (Object.keys(input) as (keyof typeof input)[])
    .every(key => Object.is(input[key], submitted[key]));
  const draftChanged = submitted !== undefined && !matchesDraft;
  const result = matchesDraft ? planner.data : undefined;
  const invalidResult = result?.valid === true && ![result.riskAmount,result.quantity,result.notional,result.marginRequired].every(Number.isFinite);
  const plan = !planner.isPending && !planner.isError && result?.valid === true && !invalidResult ? result : undefined;
  const run = () => {setSubmittedRevision(revision); planner.mutate(input);};
  return {plan,run,draftChanged,pending:planner.isPending,failed:planner.isError,invalidResult,invalidDirection:result?.valid === false};
}

export function RiskPlanResult({calculation,hypothetical=false}: {calculation:ReturnType<typeof useRiskPlan>;hypothetical?:boolean}) {
  const {plan,draftChanged,pending,failed,invalidResult,invalidDirection} = calculation;
  const amount = (value:number|undefined) => hypothetical
    ? <bdi className="break-words" dir="ltr">{value} <span className="text-sm">USDT</span></bdi> : `${value} USDT`;
  return <>{draftChanged ? <WorkspaceReadState className="mt-4" state="empty" message="تغيّرت المدخلات. أعد الحساب لعرض خطة تطابقها." />
          : pending ? <WorkspaceReadState className="mt-4" state="loading" message="جارٍ حساب الخطة…" />
          : failed || invalidResult ? <WorkspaceReadState className="mt-4" state="failure" message="تعذر حساب خطة حجم المركز. راجع المدخلات ثم أعد الحساب." />
          : invalidDirection ? <WorkspaceReadState className="mt-4" state="failure" message="اتجاه وقف الخسارة لا يناسب اتجاه الصفقة. صحّح سعر الوقف ثم أعد الحساب." />
          : plan ? <>
            <div className={hypothetical ? "mt-3 grid gap-2 min-[380px]:grid-cols-2" : "grid gap-4 sm:grid-cols-2 xl:grid-cols-4"}>
              <KpiCard label={hypothetical ? "مخاطرة افتراضية" : "المخاطرة القصوى"} value={amount(plan.riskAmount)} icon={<ShieldCheck className="h-4 w-4"/>} tone="amber"/>
              <KpiCard label={hypothetical ? "كمية افتراضية" : "حجم المركز"} value={String(plan.quantity)} icon={<Target className="h-4 w-4"/>}/>
              <KpiCard label={hypothetical ? "قيمة اسمية افتراضية" : "القيمة الاسمية"} value={amount(plan.notional)} icon={<Wallet className="h-4 w-4"/>} tone="violet"/>
              <KpiCard label={hypothetical ? "هامش افتراضي تقريبي" : "الهامش التقريبي"} value={amount(plan.marginRequired)} icon={<Gauge className="h-4 w-4"/>} tone="cyan"/>
            </div>
            <p className="mt-6 rounded-xl border border-white/8 bg-white/[.03] p-4 text-sm leading-6 text-muted-foreground">{plan.liquidationBufferNote === "HIGH_LEVERAGE_REVIEW_REQUIRED" ? "الرافعة مرتفعة؛ راجع هامش التصفية والرسوم يدويًا قبل أي قرار." : "تُعرض النتائج كمساعدة قرار فقط. تحقق من السيولة والرسوم والرافعة قبل أي تنفيذ يدوي."}</p>
          </> : <WorkspaceReadState className="mt-4" state="empty" message="أدخل بياناتك واحسب الخطة لعرض النتيجة." />}</>;
}

export function RiskField({ label, value, onChange, placeholder }: { label: string; value: string; onChange: (value: string) => void; placeholder?: string }) { const id = useId(); return <div className="space-y-2"><Label htmlFor={id}>{label}</Label><Input id={id} value={value} placeholder={placeholder} onChange={event => onChange(event.target.value)} inputMode="decimal" dir="ltr" className="min-h-11 border-white/10 bg-white/[.03]" /></div>; }
