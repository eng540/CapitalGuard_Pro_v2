import type { RecommendationChartMarket, RecommendationChartPlan } from "@shared/recommendation-chart";

export const exampleChartPlan: RecommendationChartPlan = {
  levels: [
    {kind: "entry", number: null, price: "100", share_pct: null, distance_pct: "0", reward_risk: null},
    {kind: "stop", number: null, price: "95", share_pct: null, distance_pct: "-5", reward_risk: null},
    {kind: "target", number: 1, price: "110", share_pct: "60", distance_pct: "10", reward_risk: "2"},
    {kind: "target", number: 2, price: "125", share_pct: "40", distance_pct: "25", reward_risk: "5"},
  ],
  events: [{ event_type: "ACTIVATED", event_timestamp: "2026-12-18T08:24:00Z" }],
};

export const exampleMarket: RecommendationChartMarket = {
  ok: true, schema_version: "recommendation-chart-market.1", market: "Futures", asset: "BTCUSDT",
  interval: "1h", window_hours: 72, window_start: "2026-12-15T12:00:00Z", window_end: "2026-12-18T12:00:00Z",
  as_of: "2026-12-18T12:10:05Z", candle_source: {id: "FIXTURE_CANDLES", name: "Example venue candles"},
  candles: { status: "available", rows: Array.from({length: 72}, (_, i) => {
    const open = 96 + i * 0.2 + Math.sin(i / 2) * 1.1;
    const close = open + Math.sin(i * 1.5) * 1.2 + 0.15;
    return {time: Date.parse("2026-12-15T12:00:00Z") / 1000 + i * 3600,
      open: open.toFixed(2), high: (Math.max(open, close) + 0.6).toFixed(2),
      close: close.toFixed(2), low: (Math.min(open, close) - 0.45).toFixed(2)};
  }).filter((_, i) => i !== 33 && i !== 34) },
  quote: { status: "available", price: "109.8", source: {id: "FIXTURE_TRADES", name: "Example venue trade feed"},
    observed_at: "2026-12-18T12:10:04Z", expires_at: "2026-12-18T12:10:14Z", remaining_ms: 9_000 },
};

export const unavailableMarket: RecommendationChartMarket = {
  ...exampleMarket, candles: {status: "unavailable", rows: []}, quote: {status: "unavailable"},
};
