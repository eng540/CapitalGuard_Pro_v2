// Outputs E: one Web face. The 2k dictionary governs every surface —
// financial terms English, Arabic for actions and event phrases; one
// status dictionary, one aggregation-basis name, one percent sign, and
// record/detail times in Asia/Aden declared once per surface (the
// channel card face stays UTC by the owner's 2026-12-23 decision).

/** The working bot is the entry, support and draft-resume channel. An
 * operator can point the face at another bot without a code change. */
const botUsername = (import.meta.env.VITE_TELEGRAM_BOT_USERNAME as string | undefined)
  ?.replace(/^@/, "") || "cg_test_lab_540_bot";
export const telegramBotUrl = `https://t.me/${botUsername}`;

export const COSTS_LABEL_AR = "قبل الرسوم والتمويل والانزلاق — لم تُحتسب";
export const ADEN_TIME_LABEL_AR = "كل الأوقات هنا بتوقيت عدن";
export const AGGREGATION_BASIS_AR = "النتيجة السعرية على الكلي، من أسعار الخروج بحسب حصة كل جزء مغلق";

/** 2k status face: Pending / Active / Active · X% Realized / Closed / Cancelled / Expired. */
export function faceStatus(status: string | null | undefined, remainingPct?: number | null): string {
  const key = String(status ?? "").toUpperCase();
  if (key === "PENDING" || key === "PENDING_ACTIVATION" || key === "WATCHLIST") return "Pending";
  if (key === "ACTIVE" || key === "ACTIVATED") {
    if (typeof remainingPct === "number" && Number.isFinite(remainingPct) && remainingPct < 100) {
      const closed = Math.round((100 - remainingPct) * 100) / 100;
      return `Active · ${closed}% Realized`;
    }
    return "Active";
  }
  if (key === "CLOSED" || key === "CLOSE") return "Closed";
  if (key === "CANCELLED" || key === "CANCELED") return "Cancelled";
  if (key === "EXPIRED") return "Expired";
  if (key === "INVALIDATED") return "Cancelled";
  // Never invent a state: an unknown status is declared unavailable.
  return "غير متاح";
}

export function faceSide(side: string | null | undefined): string {
  const key = String(side ?? "").toUpperCase();
  return key === "SHORT" ? "SHORT" : key === "LONG" ? "LONG" : "غير متاح";
}

export function faceMarket(market: string | null | undefined): string {
  const key = String(market ?? "").toLowerCase();
  return key === "spot" ? "Spot" : key === "futures" ? "Futures" : "غير متاح";
}

/** Latin tabular digits, one % sign, sign always shown for results. */
export function facePct(value: number | string | null | undefined, signed = true): string | null {
  if (value === null || value === undefined || value === "") return null;
  const number = typeof value === "number" ? value : Number(String(value).replace("%", ""));
  if (!Number.isFinite(number)) return null;
  const body = Math.abs(number).toFixed(2);
  return `${signed ? (number < 0 ? "-" : "+") : ""}${body}%`;
}

export function facePrice(value: number | string | null | undefined): string | null {
  if (value === null || value === undefined || value === "") return null;
  const number = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(number)) return null;
  const decimals = Math.abs(number) >= 100 ? 2 : Math.abs(number) >= 1 ? 4 : 6;
  return number.toLocaleString("en-US", { minimumFractionDigits: 0, maximumFractionDigits: decimals });
}

const adenFormat = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Aden", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", hour12: false, numberingSystem: "latn",
});

/** Record/detail time in Asia/Aden; the surface declares the zone once. */
export function adenTime(value: unknown): string | null {
  if (typeof value !== "string" || !value) return null;
  const stamp = Date.parse(value);
  if (!Number.isFinite(stamp)) return null;
  const parts = Object.fromEntries(adenFormat.formatToParts(new Date(stamp)).map(part => [part.type, part.value]));
  return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}`;
}
