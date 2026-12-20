import { recordedUtcTimestamp } from "@/lib/recommendation-chart-values";
import { useEffect, useState } from "react";

export const POSITION_SNAPSHOT_REFRESH_MS = 15_000;

/** Freshness of the recorded account snapshot, never freshness of market data. */
export function usePositionSnapshotAge(asOf:unknown) {
  const [checkedAt,setCheckedAt] = useState(0);
  const stamp = typeof asOf === "string" && recordedUtcTimestamp(asOf) !== null ? Date.parse(asOf) : NaN;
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
