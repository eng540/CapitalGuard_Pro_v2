const arabic = "٠١٢٣٤٥٦٧٨٩";
const eastern = "۰۱۲۳۴۵۶۷۸۹";

/** No loose parseFloat, grouping inference, exponent input, or implicit zero. */
export function parseRiskInput(raw: string, allowSuffix = false): number | null {
  const input = raw.trim().replace(/[٠-٩]/g, d => String(arabic.indexOf(d)))
    .replace(/[۰-۹]/g, d => String(eastern.indexOf(d))).replace(/٫/g,".").replace(/٬/g,",").toUpperCase();
  if (input.length > 64) return null;
  const match = /^(\d+|\d{1,3}(?:,\d{3})+)(?:\.(\d+))?([KMB])?$/.exec(input);
  if (!match || (match[3] && !allowSuffix)) return null;
  const whole = match[1].replace(/,/g, "");
  const frac = match[2] ?? "";
  // Refuse excessive precision instead of collapsing distinct entered prices to the same Number.
  if ((whole + frac).replace(/^0+|0+$/g, "").length > 15 || frac.length > 24 || whole.length > 24) return null;
  const exponent = match[3] === "K" ? 3 : match[3] === "M" ? 6 : match[3] === "B" ? 9 : 0;
  const parsed = Number(`${whole}.${frac || "0"}e${exponent}`);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
}
