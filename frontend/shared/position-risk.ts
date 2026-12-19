/** Linear price-distance sizing shared by the existing planner and the local decision aid. */
export type RiskSide = "long" | "short";

function decimalParts(value: number) {
  const [mantissa, exponent = "0"] = String(value).split("e");
  const [whole, fractional = ""] = mantissa.split(".");
  return { coefficient: BigInt(whole + fractional), exponent: Number(exponent) - fractional.length };
}

function priceDistance(a: number, b: number) {
  // Avoid subtracting two almost equal binary floats; use their canonical decimal spellings.
  const x = decimalParts(a), y = decimalParts(b);
  const scale = Math.min(x.exponent, y.exponent);
  const padded = (part: ReturnType<typeof decimalParts>) => BigInt(`${part.coefficient}${"0".repeat(part.exponent - scale)}`);
  const delta = padded(x) - padded(y);
  return Number(`${delta < BigInt(0) ? -delta : delta}e${scale}`);
}

export function calculatePositionRisk(input: {capital:number; riskPercent:number; entry:number; stop:number; side:RiskSide; directRiskAmount?:number}) {
  const { capital, riskPercent, entry, stop, side, directRiskAmount } = input;
  const positive = (n: number) => Number.isFinite(n) && n > 0;
  if (![capital, riskPercent, entry, stop].every(positive) || (directRiskAmount !== undefined && !positive(directRiskAmount))) return {ok:false, reason:"INVALID_INPUT"} as const;
  if (stop === entry) return {ok:false, reason:"STOP_EQUALS_ENTRY"} as const;
  if (side !== "long" && side !== "short" || (side === "long" ? stop > entry : stop < entry)) return {ok:false, reason:"STOP_DIRECTION_INVALID"} as const;
  const distance = priceDistance(entry, stop);
  const riskAmount = directRiskAmount ?? capital * (riskPercent / 100);
  const distancePct = (distance / entry) * 100;
  const quantity = riskAmount / distance;
  if (![distance, riskAmount, distancePct, quantity].every(positive)) return {ok:false, reason:"INVALID_INPUT"} as const;
  return {ok:true, riskAmount, distance, distancePct, quantity} as const;
}
