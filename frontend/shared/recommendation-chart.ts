import { z } from "zod";

const decimal = z.string().max(64).regex(/^-?\d+(?:\.\d+)?$/);
const price = decimal.refine(value => Number.isFinite(Number(value)) && Number(value) > 0);
const date = z.iso.datetime({ offset: true });
const source = z.object({id: z.string().min(1).max(48).regex(/^[A-Z0-9_-]+$/), name: z.string().trim().min(1).max(64)});
export const chartAsset = z.string().regex(/^[A-Z0-9]{3,24}$/);
export const chartMarket = z.enum(["Spot", "Futures"]);
export const recommendationChartMarketSchema = z.object({
  ok: z.literal(true), schema_version: z.literal("recommendation-chart-market.1"),
  asset: chartAsset, market: chartMarket, interval: z.literal("1h"), window_hours: z.literal(72),
  window_start: date, window_end: date, as_of: date,
  candle_source: source,
  candles: z.object({status: z.enum(["available", "stale", "unavailable"]), rows: z.array(z.object({
    time: z.number().int().positive(), open: price, high: price, low: price, close: price,
  })).max(72)}),
  quote: z.discriminatedUnion("status", [z.object({status: z.literal("unavailable")}), z.object({
    status: z.literal("available"), price, source,
    observed_at: date, expires_at: date, remaining_ms: z.number().int().positive().max(10_000),
  })]),
});
export type RecommendationChartMarket = z.infer<typeof recommendationChartMarketSchema>;
export type RecommendationChartLevel = {
  kind: "entry" | "stop" | "target";
  number: number | null;
  price: string | null;
  share_pct: string | null;
  label?: string | null;
  distance_pct: string | null;
  reward_risk: string | null;
};
export type RecommendationChartPlan = {
  levels: RecommendationChartLevel[];
  events: { event_type: string; event_timestamp: string }[];
};
