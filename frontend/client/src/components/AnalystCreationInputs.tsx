import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { normalizeFinancialNumber } from "@/lib/financial-input";
import type { AnalystMarket, AnalystOrderType, AnalystSide } from "@/lib/analyst-trade-flow";

export type CreationSeed = {asset: string; side: AnalystSide; orderType: AnalystOrderType; entry: string; stop: string; targets: {price:string;percent:string}[]};
export const exitSharePresets = [["100"], ["50", "50"], ["50", "30", "20"]] as const;
const numberText = /^\d{1,15}(?:\.\d{1,8})?$/;

// This reads only the displayed fill-in template. Telegram text parsing and Core review remain separate.
export function readCreationTemplate(text: string, market: AnalystMarket): CreationSeed | null {
  const lines = text.trim().toUpperCase().replace(/\r\n/g, "\n").split("\n").map(line => line.trim());
  if (text.length > 1200 || lines.length !== 3) return null;
  const header = /^([A-Z0-9]{3,24})\s+(LONG|SHORT)\s+(MARKET|LIMIT|STOP_MARKET)(?:\s+(\S+))?$/.exec(lines[0]);
  const stop = /^STOP\s+(\S+)$/.exec(lines[1])?.[1];
  const rawTargets = /^TARGETS\s+(.+)$/.exec(lines[2])?.[1];
  if (!header || !stop || !numberText.test(stop) || Number(stop) <= 0 || !rawTargets) return null;
  const [, asset, side, orderType, rawEntry] = header;
  if ((market === "Spot" && side === "SHORT") || (orderType === "MARKET" && rawEntry) ||
      (orderType !== "MARKET" && (!rawEntry || !numberText.test(rawEntry) || Number(rawEntry) <= 0))) return null;
  const targets = rawTargets.split(/\s*,\s*/).map(pair => {
    const [price, percent, ...extra] = pair.split(":");
    return !extra.length && numberText.test(price ?? "") && numberText.test(percent ?? "") && Number(price) > 0 && Number(percent) <= 100
      ? {price, percent} : null;
  });
  if (!targets.length || targets.length > 12 || targets.some(t => t === null)) return null;
  const validTargets = targets.filter(t => t !== null);
  if (Math.abs(validTargets.reduce((sum, t) => sum + Number(t.percent),0) - 100) >= 0.001) return null;
  return {asset,side:side as AnalystSide,orderType:orderType as AnalystOrderType,entry:rawEntry ?? "",stop,targets:validTargets};
}

export function draftLevel(reference: number, side: AnalystSide, amount: string, kind: "stop-percent"|"target-percent"|"target-risk", stop?: number): string | null {
  const value = normalizeFinancialNumber(amount);
  if (!Number.isFinite(reference) || reference <= 0 || !Number.isFinite(value) || value <= 0) return null;
  const sign = side === "LONG" ? 1 : -1;
  if (kind === "target-risk" && (!stop || sign * (reference - stop) <= 0)) return null;
  const distance = kind === "target-risk" ? Math.abs(reference - stop!) * value : reference * value / 100;
  const result = reference + sign * distance * (kind === "stop-percent" ? -1 : 1);
  if (!Number.isFinite(result) || result <= 0) return null;
  const text = result.toFixed(8).replace(/\.?0+$/, "");
  return Number(text) > 0 && Number(text) !== reference && !text.includes("e") ? text : null;
}

export function AnalystCreationTemplate({market, duplicate, apply}: {market:AnalystMarket;duplicate:CreationSeed|null;apply:(seed:CreationSeed)=>void}) {
  const [text,setText] = useState("");
  const [error,setError] = useState(false);
  return <section aria-labelledby="cg-creation-template-title" className="rounded-xl border border-white/10 p-3 text-sm">
    <h3 id="cg-creation-template-title" className="font-semibold text-cyan-200">لصق قالب التوصية <span className="ms-1 text-xs font-normal text-muted-foreground">اختياري</span></h3>
    <label htmlFor="cg-creation-template" className="block py-1.5 text-xs">قالب من ثلاثة أسطر للسوق المختار</label>
    <Textarea id="cg-creation-template" dir="ltr" rows={text ? 3 : 2} maxLength={1200} placeholder={"ETHUSDT SHORT STOP_MARKET 100\nSTOP 104\nTARGETS 96:50,92:30,88:20"} value={text} onChange={event=>{setText(event.target.value);setError(false);}} />
    <p className="my-2 text-xs text-muted-foreground">تعبئة الحقول تستبدل الأصل والاتجاه ونوع الدخول وسعره والوقف والأهداف في المسودة؛ لا تنسخ القنوات أو الملاحظة أو الرافعة ولا تطلب المعاينة أو النشر.</p>
    <div className="flex flex-wrap gap-2">
      <Button size="sm" variant="outline" disabled={!text.trim()} onClick={()=>{const seed=readCreationTemplate(text,market);if(seed){apply(seed);setError(false);}else setError(true);}}>تعبئة الحقول</Button>
      {duplicate ? <Button size="sm" variant="outline" onClick={()=>{apply(duplicate);setError(false);}}>تكرار مستويات آخر معاينة</Button> : null}
    </div>
    {error ? <p role="status" className="mt-2 text-xs text-rose-300">لم تتغير الحقول. تحقق من صيغة القالب ومجموع الحصص (100%) واتجاه السوق.</p> : null}
  </section>;
}

export function AnalystCreationLevelInput({label,reference,kind,side,stop,apply}: {label:string;reference:number;kind:Parameters<typeof draftLevel>[3];side:AnalystSide;stop?:number;apply:(price:string)=>void}) {
  const [value,setValue]=useState("");
  const candidate=draftLevel(reference,side,value,kind,stop);
  return <div className="flex items-center gap-2 text-xs"><span className="flex-1">{label}</span>
    <Input aria-label={label} className="w-20" inputMode="decimal" value={value} onChange={event=>setValue(event.target.value)}/>
    <Button size="sm" variant="outline" aria-label={`تطبيق ${label}`} disabled={!candidate} onClick={()=>{if(candidate)apply(candidate);}}>تطبيق</Button>
  </div>;
}
