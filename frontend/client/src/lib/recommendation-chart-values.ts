import type { RecommendationChartMarket, RecommendationChartPlan } from "@shared/recommendation-chart";

export const CHART_HOUR = 3_600;

export function recordedCandleWindow(snapshot: RecommendationChartMarket | null) {
  if (!snapshot?.candles.rows.length || snapshot.candles.status === "unavailable") return null;
  const start = Date.parse(snapshot.window_start) / 1000;
  const end = Date.parse(snapshot.window_end) / 1000;
  if (!Number.isFinite(start) || end - start !== snapshot.window_hours * CHART_HOUR) return null;
  const slots = new Map(snapshot.candles.rows.filter(row => row.time >= start && row.time < end
    && (row.time - start) % CHART_HOUR === 0).map(row => [row.time, row]));
  return slots.size > 0 ? { start, end, slots } : null;
}

/** A recorded instant is UTC or carries an offset. Do not infer a timezone or mix bidi marks with digits. */
export function recordedUtcTimestamp(value: unknown): string | null {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(value)) return null;
  const date = value.slice(0, 10);
  const day = Date.parse(`${date}T00:00:00Z`);
  if (!Number.isFinite(day) || new Date(day).toISOString().slice(0, 10) !== date) return null;
  const stamp = Date.parse(value);
  return Number.isFinite(stamp) ? `${new Date(stamp).toISOString().slice(0, 19).replace("T", " ")} UTC` : null;
}

/** Preserve a recorded decimal as text. Number conversion only validates it and allows plotting. */
export function recordedDecimal(value: unknown): string | null {
  const text = typeof value === "string" ? value.trim() : typeof value === "number" ? String(value) : "";
  return text.length <= 512 && /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(text) && Number.isFinite(Number(text)) ? text : null;
}

export function recordedPrice(value: unknown): string | null {
  const text = recordedDecimal(value);
  return text !== null && Number(text) > 0 ? text : null;
}

export function recordedShare(value: unknown): string | null {
  const text = recordedDecimal(value);
  return text !== null && Number(text) >= 0 && Number(text) <= 100 ? text : null;
}

/** Legacy copies provide prices and sometimes recorded shares, not derived metrics. */
export function recordedChartPlan(record: {
  entry: unknown;
  stop_loss: unknown;
  targets: unknown;
  timeline: RecommendationChartPlan["events"];
}): RecommendationChartPlan {
  return {
    levels: [
      { kind: "entry", number: null, price: recordedPrice(record.entry), share_pct: null, distance_pct: null, reward_risk: null },
      { kind: "stop", number: null, price: recordedPrice(record.stop_loss), share_pct: null, distance_pct: null, reward_risk: null },
      ...Array.from(Array.isArray(record.targets) ? record.targets : [], (target, index) => {
        const fields = target !== null && typeof target === "object" ? target as Record<string, unknown> : null;
        const rawShare = fields && (Object.hasOwn(fields, "close_percent") ? fields.close_percent : fields.percent);
        return { kind: "target" as const, number: index + 1, price: recordedPrice(fields ? fields.price : target),
          share_pct: recordedShare(rawShare), distance_pct: null, reward_risk: null };
      }),
    ],
    events: record.timeline,
  };
}
