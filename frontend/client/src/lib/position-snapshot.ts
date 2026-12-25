import { recordedUtcTimestamp } from "@/lib/recommendation-chart-values";
import { useEffect, useState } from "react";

export const POSITION_SNAPSHOT_REFRESH_MS = 15_000;
/** Core's observed-quote max age (CARD_QUOTE_MAX_AGE): a price older
 * than this is never announced fresh, whatever the wrapper's age. */
export const OBSERVED_PRICE_MAX_AGE_MS = 10_000;

function stampMs(asOf: unknown): number {
  return typeof asOf === "string" && recordedUtcTimestamp(asOf) !== null ? Date.parse(asOf) : NaN;
}

/** Freshness of the recorded account snapshot, never freshness of market data. */
export function usePositionSnapshotAge(asOf:unknown) {
  const [checkedAt,setCheckedAt] = useState(0);
  const stamp = stampMs(asOf);
  const deadline = stamp + POSITION_SNAPSHOT_REFRESH_MS;
  useEffect(() => {
    const remaining = deadline - Date.now();
    if (!Number.isFinite(remaining) || remaining <= 0 || remaining > POSITION_SNAPSHOT_REFRESH_MS) return;
    const timer = window.setTimeout(() => setCheckedAt(Date.now()), remaining);
    return () => window.clearTimeout(timer);
  }, [deadline]);
  if (!Number.isFinite(stamp) || stamp > Date.now()) return "unknown";
  return deadline <= Math.max(checkedAt, Date.now()) ? "old" : "fresh";
}

/**
 * Freshness of one observed price, judged by that price's own stamp.
 * A fresh account-snapshot wrapper never rebases an old price: without
 * a per-price stamp, or past the refresh window, the price is
 * unavailable for proximity claims and live display.
 */
export function isObservedPriceFresh(asOf: unknown, now: number = Date.now()): boolean {
  const stamp = stampMs(asOf);
  return Number.isFinite(stamp) && stamp <= now
    && now - stamp <= OBSERVED_PRICE_MAX_AGE_MS;
}

const adenClock = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Aden", hour: "2-digit", minute: "2-digit",
  second: "2-digit", hour12: false, numberingSystem: "latn",
});

/** Declared stamp beside every displayed observed price: its own
 * observation clock (Aden) and age. No stamp, no silent freshness:
 * the age is declared unrecorded instead. */
export function observedPriceStamp(asOf: unknown, now: number = Date.now()): string {
  const stamp = stampMs(asOf);
  if (!Number.isFinite(stamp) || stamp > now) return "وقت رصد السعر غير مسجّل؛ عمره غير معلن";
  const ageSeconds = Math.floor((now - stamp) / 1000);
  const age = ageSeconds < 60 ? `عمره ${ageSeconds} ثانية`
    : `عمره ${Math.floor(ageSeconds / 60)} دقيقة`;
  return `رُصد ${adenClock.format(new Date(stamp))} بتوقيت عدن · ${age}`;
}

/** Re-render when the earliest still-fresh observed price ages out. */
export function useObservedPriceFreshnessTick(stamps: unknown[]) {
  const [, setCheckedAt] = useState(0);
  const deadlines = stamps.map(stampMs)
    .filter(stamp => Number.isFinite(stamp))
    .map(stamp => stamp + OBSERVED_PRICE_MAX_AGE_MS)
    .filter(deadline => deadline > Date.now())
    .sort((a, b) => a - b);
  const next = deadlines[0];
  useEffect(() => {
    if (next === undefined) return;
    const remaining = next - Date.now();
    if (remaining <= 0 || remaining > OBSERVED_PRICE_MAX_AGE_MS) return;
    const timer = window.setTimeout(() => setCheckedAt(Date.now()), remaining);
    return () => window.clearTimeout(timer);
  }, [next]);
}
