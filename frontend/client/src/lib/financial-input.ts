const arabicDigits = "٠١٢٣٤٥٦٧٨٩";
const easternDigits = "۰۱۲۳۴۵۶۷۸۹";

export function normalizeSymbol(value: string): string {
  return value.trim().toUpperCase().replace(/^#/, "").replace(/[\s_\-/]+/g, "");
}

export function normalizeFinancialNumber(value: string): number {
  const translated = value
    .replace(/[٠-٩]/g, digit => String(arabicDigits.indexOf(digit)))
    .replace(/[۰-۹]/g, digit => String(easternDigits.indexOf(digit)))
    .replace(/٫/g, ".")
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

/** Declared remainder percent for explicit shares only, from exact
 * hundredths: 25% leaves 75, 99.95% leaves 0.05. Null when any share
 * is unstated (the remainder closes at the final target, D rule) or
 * not storable. */
export function declaredRemainderPercent(values: string[]): number | null {
  if (!values.length || values.some(value => !value.trim())) return null;
  let total = 0;
  for (const value of values) {
    const hundredths = shareHundredths(value);
    if (hundredths === null) return null;
    total += hundredths;
  }
  return total < 10000 ? (10000 - total) / 100 : 0;
}

/** Exact decimal literal canonicalization for signed plan terms: Arabic/
 * Eastern digits and the Arabic decimal separator translate, trailing
 * zeros carry no precision (40.250 -> 40.25), and the value is never
 * routed through a float. Ambiguous forms (comma grouping "1,23",
 * suffixes, signs) refuse as null instead of being silently rewritten. */
export function canonicalDecimalLiteral(value: string, maxDecimals = 24): string | null {
  const translated = value
    .replace(/[٠-٩]/g, digit => String(arabicDigits.indexOf(digit)))
    .replace(/[۰-۹]/g, digit => String(easternDigits.indexOf(digit)))
    .replace(/٫/g, ".")
    .trim().replace(/%$/, "").trim();
  const match = /^(\d+)(?:\.(\d+))?$/.exec(translated);
  if (!match) return null;
  const whole = match[1].replace(/^0+(?=\d)/, "");
  const decimals = (match[2] ?? "").replace(/0+$/, "");
  if (decimals.length > maxDecimals) return null;
  return decimals ? `${whole}.${decimals}` : whole;
}

export function canonicalShareLiteral(value: string): string | null {
  return canonicalDecimalLiteral(value, 2);
}

/** Exact comparison of canonical decimal literals via BigInt scaling;
 * never binary float geometry on signed levels. */
export function compareDecimalLiterals(a: string, b: string): number | null {
  const ca = canonicalDecimalLiteral(a), cb = canonicalDecimalLiteral(b);
  if (ca === null || cb === null) return null;
  const scale = (value: string, places: number) => {
    const [whole, decimals = ""] = value.split(".");
    return BigInt(whole + decimals.padEnd(places, "0"));
  };
  const places = Math.max(ca.split(".")[1]?.length ?? 0, cb.split(".")[1]?.length ?? 0);
  const left = scale(ca, places), right = scale(cb, places);
  return left < right ? -1 : left > right ? 1 : 0;
}
