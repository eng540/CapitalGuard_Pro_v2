import DashboardLayout from "@/components/DashboardLayout";
import { SectionTitle, StatusPill } from "@/components/finance-ui";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { RiskField as Field, RiskPlanResult, useRiskPlan } from "@/components/RiskPlan";
import { POSITION_SNAPSHOT_REFRESH_MS, usePositionSnapshotAge } from "@/lib/position-snapshot";
import { trpc } from "@/lib/trpc";
import { Calculator } from "lucide-react";
import React, { useState } from "react";


function directionLabel(side: string) {
  switch (side.toUpperCase()) {
    case "LONG": return "LONG";
    case "SHORT": return "SHORT";
    default: return "اتجاه غير متاح";
  }
}

function marketLabel(market: string) {
  switch (market.toUpperCase()) {
    case "SPOT": return "Spot";
    case "FUTURES": return "Futures";
    default: return "سوق غير متاحة";
  }
}

function protectionLabel(protection?: {mode: string; active: boolean}) {
  if (!protection) return "غير متاحة";
  if (!protection.active) return "غير مفعّلة";
  switch (protection.mode.toUpperCase()) {
    case "FIXED": return "وقف ثابت";
    case "TRAILING": return "وقف متحرك";
    case "BREAK_EVEN": return "حماية بالتعادل";
    case "TIME_BASED": return "حماية مرتبطة بالوقت";
    default: return "مفعّلة، النوع غير متاح";
  }
}

export default function RiskStudio() {
  const [capital, setCapital] = useState("");
  const [risk, setRisk] = useState("");
  const [riskAmount, setRiskAmount] = useState("");
  const [entry, setEntry] = useState("");
  const [stop, setStop] = useState("");
  const [leverage, setLeverage] = useState("");
  const [side, setSide] = useState<"long" | "short">("long");
  const snapshot = trpc.capitalguard.core.traderSnapshot.useQuery(undefined, { refetchInterval: POSITION_SNAPSHOT_REFRESH_MS, refetchOnWindowFocus: true });
  const oldPositionSnapshot = usePositionSnapshotAge(snapshot.data?.as_of) === "old";
  const input = { capital: Number(capital), riskPercent: Number(risk), riskAmount: riskAmount.trim() ? Number(riskAmount) : undefined,
    entry: Number(entry), stop: Number(stop), side, leverage: Number(leverage) };
  const plan = useRiskPlan(input);
  const positionsPaused = snapshot.fetchStatus === "paused";
  const positionsReading = snapshot.isLoading || snapshot.isFetching;
  const positions = !positionsPaused && !positionsReading && !snapshot.isError && snapshot.data?.ok === true
    ? snapshot.data.portfolio.positions : undefined;

  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-[1280px]">
    <div className="mb-8"><p className="mb-2 text-xs font-semibold uppercase tracking-[.2em] text-cyan-300">تخطيط المخاطر</p><h1 className="text-3xl font-semibold">احسب المخاطرة قبل أن تفتح المركز.</h1><p className="mt-2 max-w-3xl text-sm text-muted-foreground">محرك حساب مستقل بمدخلات يدوية؛ لا يعتمد على أسعار المراكز ولا ينفذ صفقة أو يرسل أوامر لأي وسيط. الحقول فارغة؛ الأمثلة داخلها موسومة «مثال» وليست قيماً جاهزة للحساب.</p></div>
    <div className="grid gap-6 lg:grid-cols-[.9fr_1.1fr]">
      <section className="rounded-3xl border border-white/8 bg-card/70 p-6"><SectionTitle title="مدخلات الخطة"/><div className="grid gap-4 sm:grid-cols-2"><Field label="رأس المال" value={capital} onChange={setCapital} placeholder="مثال: 10000"/><Field label="نسبة المخاطرة (%) عند عدم تحديد مبلغ" value={risk} onChange={setRisk} placeholder="مثال: 1"/><Field label="مبلغ المخاطرة المباشر" value={riskAmount} onChange={setRiskAmount} placeholder="مثال: 100"/><Field label="Entry" value={entry} onChange={setEntry} placeholder="مثال: 70000"/><Field label="Stop Loss" value={stop} onChange={setStop} placeholder="مثال: 69500"/><Field label="Leverage" value={leverage} onChange={setLeverage} placeholder="مثال: 1"/><div className="space-y-2"><Label htmlFor="risk-direction">الاتجاه</Label><Select value={side} onValueChange={(value: "long" | "short") => setSide(value)}><SelectTrigger id="risk-direction" className="border-white/10 bg-white/[.03]"><SelectValue/></SelectTrigger><SelectContent><SelectItem value="long">LONG</SelectItem><SelectItem value="short">SHORT</SelectItem></SelectContent></Select></div></div><Button onClick={plan.run} disabled={plan.pending} className="mt-6 w-full bg-cyan-400 text-slate-950 hover:bg-cyan-300"><Calculator className="ml-2 h-4 w-4"/>{plan.pending ? "جاري الحساب" : "احسب الخطة"}</Button></section>
      <section className="rounded-3xl border border-white/8 bg-card/70 p-6" aria-labelledby="risk-plan-title">
        <div id="risk-plan-title"><SectionTitle eyebrow="حساب افتراضي" title="خطة حجم المركز"/></div>
        <RiskPlanResult calculation={plan}/>
      </section>
    </div>
    <section className="mt-6 rounded-3xl border border-white/8 bg-card/70 p-6" aria-labelledby="risk-positions-title">
      <div id="risk-positions-title"><SectionTitle title="مراكزك المفتوحة"/></div>
      {positionsPaused ? <WorkspaceReadState className="mt-4" state="loading" message="قراءة المراكز متوقفة مؤقتاً. ستستأنف عند عودة الاتصال." />
        : positionsReading ? <WorkspaceReadState className="mt-4" state="loading" message="جارٍ تحميل مراكزك…" />
        : !positions ? <WorkspaceReadState className="mt-4" state="failure" message="تعذر تحميل مراكزك. لم تُعرض بيانات بديلة." />
        : positions.length === 0 ? <WorkspaceReadState className="mt-4" state="empty" message="لا مراكز مفتوحة في آخر قراءة. تابع توصية من قناتها لتظهر هنا." />
        : <>
          <p className="mt-2 text-xs text-muted-foreground">النسبة المتبقية من حجم كل مركز كما سُجّلت. لا نعرض التعرّض النقدي لأن القراءة لا تتضمن كمية المركز، ولا نعرض سعراً أو عائداً على أنه حي دون وقت رصده.</p>
          <div className="mt-4 grid gap-3 md:grid-cols-2 xl:grid-cols-3">{positions.map(position => {
            const share = position.open_size_percent;
            const remaining = typeof share === "number" && Number.isFinite(share) && share >= 0 && share <= 100 ? `${share}%` : "غير متاح";
            const price = position.live_price;
            const hasPrice = typeof price === "number" && Number.isFinite(price) && price > 0;
            const priceState = !hasPrice ? "غير متاح"
              : oldPositionSnapshot ? "غير متاح (لقطة المراكز قديمة)" : "غير متاح (حداثة السعر غير مؤكدة)";
            return <article key={position.id} className="rounded-2xl border border-white/8 bg-white/[.025] p-4">
              <div className="flex items-center justify-between gap-3"><div><p className="font-semibold">{position.asset}</p><p className="mt-1 text-xs text-muted-foreground">{directionLabel(position.side)} · {marketLabel(position.market)}</p></div><StatusPill value={position.status}/></div>
              <dl className="mt-4 space-y-2 text-xs text-muted-foreground">
                <div className="flex justify-between gap-3"><dt>نسبة الحجم المتبقي</dt><dd><bdi>{remaining}</bdi></dd></div>
                <div className="flex justify-between gap-3"><dt>سعر المركز</dt><dd>{priceState}</dd></div>
                <div className="flex justify-between gap-3"><dt>العائد السعري</dt><dd>غير متاح</dd></div>
                <div className="flex justify-between gap-3"><dt>الحماية</dt><dd>{protectionLabel(position.protection)}</dd></div>
              </dl>
            </article>;
          })}</div>
        </>}
    </section>
  </main></DashboardLayout>;
}
