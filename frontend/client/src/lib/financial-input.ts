const arabicDigits = "٠١٢٣٤٥٦٧٨٩";
const easternDigits = "۰۱۲۳۴۵۶۷۸۹";

export function normalizeSymbol(value: string): string {
  return value.trim().toUpperCase().replace(/^#/, "").replace(/[\s_\-/]+/g, "");
}

export function normalizeFinancialNumber(value: string): number {
  const translated = value
    .replace(/[٠-٩]/g, digit => String(arabicDigits.indexOf(digit)))
    .replace(/[۰-۹]/g, digit => String(easternDigits.indexOf(digit)))
    .replace(/[،]/g, ",")
    .trim()
    .toUpperCase()
    .replace(/\s/g, "");
  const match = /^([+\-]?[\d,.]+)([KMB])?$/.exec(translated);
  if (!match) return Number.NaN;
  const base = Number(match[1].replace(/,/g, ""));
  const multiplier = match[2] === "K" ? 1_000 : match[2] === "M" ? 1_000_000 : match[2] === "B" ? 1_000_000_000 : 1;
  return Number.isFinite(base) ? base * multiplier : Number.NaN;
}

/** Literal share precision: at most two decimal places as typed, checked on
 * the literal string before any float conversion (50.000000000000001 must
 * refuse, not collapse to 50). Trailing zeros carry no extra precision. */
export function shareLiteralIsStorable(value: string): boolean {
  const translated = value
    .replace(/[٠-٩]/g, digit => String(arabicDigits.indexOf(digit)))
    .replace(/[۰-۹]/g, digit => String(easternDigits.indexOf(digit)))
    .replace(/٫/g, ".")
    .trim().replace(/%$/, "").trim();
  const match = /^[+]?(\d+)(?:\.(\d+))?$/.exec(translated);
  if (!match) return false;
  return (match[2] ?? "").replace(/0+$/, "").length <= 2;
}

/** Exact hundredths of a literal share, Arabic/Eastern digits included;
 * null when the literal is not a storable share. */
export function shareHundredths(value: string): number | null {
  if (!shareLiteralIsStorable(value)) return null;
  const translated = value
    .replace(/[٠-٩]/g, digit => String(arabicDigits.indexOf(digit)))
    .replace(/[۰-۹]/g, digit => String(easternDigits.indexOf(digit)))
    .replace(/٫/g, ".")
    .trim().replace(/%$/, "").trim().replace(/^\+/, "");
  const [whole, decimals = ""] = translated.split(".");
  return Number(whole) * 100 + Number((decimals + "00").slice(0, 2));
}
