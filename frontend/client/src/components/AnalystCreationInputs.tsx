import { useState } from "react";
import { Button } from "@/components/ui/button";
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

// Percent fields accept what an analyst actually types: a trailing % or ٪ (input only; display is %) and a
// decimal comma (2,5 means 2.5, never 25). Prices keep thousands commas elsewhere.
export function cleanPercentText(value: string): string {
  return value.replace(/[%٪]\s*$/, "").trim();
}
export function parsePercentAmount(amount: string): number {
  const cleaned = cleanPercentText(amount).replace(/[٠-٩]/g, digit => String("٠١٢٣٤٥٦٧٨٩".indexOf(digit)))
    .replace(/[۰-۹]/g, digit => String("۰۱۲۳۴۵۶۷۸۹".indexOf(digit))).replace(/،/g, ",");
  const decimalComma = /^([+-]?\d+),(\d+)$/.exec(cleaned.replace(/\s/g, ""));
  return normalizeFinancialNumber(decimalComma ? `${decimalComma[1]}.${decimalComma[2]}` : cleaned);
}

export function draftLevel(reference: number, side: AnalystSide, amount: string, kind: "stop-percent"|"target-percent"|"target-risk", stop?: number): string | null {
  const value = parsePercentAmount(amount);
  if (!Number.isFinite(reference) || reference <= 0 || !Number.isFinite(value) || value <= 0) return null;
  const sign = side === "LONG" ? 1 : -1;
  if (kind === "target-risk" && (!stop || sign * (reference - stop) <= 0)) return null;
  const distance = kind === "target-risk" ? Math.abs(reference - stop!) * value : reference * value / 100;
  const result = reference + sign * distance * (kind === "stop-percent" ? -1 : 1);
  if (!Number.isFinite(result) || result <= 0) return null;
  const text = result.toFixed(8).replace(/\.?0+$/, "");
  return Number(text) > 0 && Number(text) !== reference && !text.includes("e") ? text : null;
}

export type FrozenRelativeLevel = { raw: string; price: string; basis: number; side: AnalystSide };
export type RelativeLevelKind = "stop-percent"|"target-percent"|"target-risk";

// A percent/R level is fixed as a price at the moment it is entered, from the
// reference then in force. Later quote snapshots never move it, and the raw
// amount the analyst typed stays the amount displayed (including in preview).
export function freezeRelativeLevel(reference: number, side: AnalystSide, amount: string,
  kind: RelativeLevelKind, stop?: number): FrozenRelativeLevel {
  return { raw: amount, price: draftLevel(reference, side, amount, kind, stop) ?? "",
    basis: reference, side };
}

// A pending invalid amount (for example 0%) stays the identical object, so a
// state effect cannot recalculate and rerender it repeatedly. It is retried
// only when the amount/reference inputs themselves change.
export function freezePendingRelativeLevel(level: FrozenRelativeLevel, reference: number,
  side: AnalystSide, kind: RelativeLevelKind, stop?: number): FrozenRelativeLevel {
  if (!level.raw || level.price) return level;
  const frozen = freezeRelativeLevel(reference, side, level.raw, kind, stop);
  return frozen.price ? frozen : level;
}

// Entered amounts as they stood when a signed preview was requested. The
// review card reads this snapshot only, never the live draft, so editing a
// field to the same signed price cannot hide or rewrite the entered percent.
export type EnteredAmounts = {
  stopPercent: string | null;
  targets: Array<{ kind: "percent" | "risk"; raw: string } | undefined>;
};
// A draft target row: typed price/share, plus the frozen relative level when
// the price came from a percent/R entry. Typed rows carry no relative level.
export type RelativeTargetRow = {
  price?: string;
  percent?: string;
  relative?: FrozenRelativeLevel & { kind: "percent" | "risk" };
};
export function snapshotEnteredAmounts(
  stop: FrozenRelativeLevel | null,
  targets: Array<RelativeTargetRow>,
): EnteredAmounts {
  return {
    stopPercent: stop?.raw ? stop.raw : null,
    targets: targets.map(target => target.relative?.raw
      ? { kind: target.relative.kind, raw: target.relative.raw } : undefined),
  };
}

// Typed-entry orders (LIMIT/STOP_MARKET) only: a percent level follows the
// typed entry/trigger, so editing the entry recalculates its price from the
// same entered percent. MARKET levels stay frozen at entry-time live price;
// R levels and typed prices are never rebased by an entry edit.
export function rebaseRelativeLevel(level: FrozenRelativeLevel, reference: number,
  side: AnalystSide, kind: "stop-percent"|"target-percent"): FrozenRelativeLevel {
  if (!level.raw || (level.basis === reference && level.side === side)) return level;
  return freezeRelativeLevel(reference, side, level.raw, kind);
}
export function rebasePercentTarget<T extends RelativeTargetRow>(
  item: T, reference: number, side: AnalystSide): T {
  if (!item.relative || item.relative.kind !== "percent") return item;
  const relative = rebaseRelativeLevel(item.relative, reference, side, "target-percent");
  return relative === item.relative ? item : { ...item, relative: { ...relative, kind: "percent" as const } };
}

// Direction switch: percent levels move to the new direction's side from the
// same frozen basis; R levels keep their frozen price (caller drops relative).
export function moveRelativeLevel(level: FrozenRelativeLevel, next: AnalystSide,
  kind: "stop-percent"|"target-percent"): FrozenRelativeLevel {
  return { ...level, side: next,
    price: draftLevel(level.basis, next, level.raw, kind) ?? "" };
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
