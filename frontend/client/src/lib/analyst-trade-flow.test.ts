import { describe, expect, it } from "vitest";
import { analystVenueView, getAnalystTradeFlow } from "./analyst-trade-flow";

describe("analyst trade flow", () => {
  it("restricts Spot to Long", () => {
    expect(getAnalystTradeFlow("Spot", "LIMIT").allowedSides).toEqual(["LONG"]);
  });

  it("allows both Futures directions", () => {
    expect(getAnalystTradeFlow("Futures", "LIMIT").allowedSides).toEqual(["LONG", "SHORT"]);
  });

  it("uses Core live price for Market but demands an entry for Limit and Stop Market", () => {
    expect(getAnalystTradeFlow("Futures", "MARKET")).toMatchObject({ manualEntryRequired: false, entryMode: "CORE_LIVE_PRICE" });
    expect(getAnalystTradeFlow("Futures", "LIMIT")).toMatchObject({ manualEntryRequired: true, entryMode: "LIMIT_PRICE", entryLabel: "سعر الدخول" });
    expect(getAnalystTradeFlow("Futures", "STOP_MARKET")).toMatchObject({ manualEntryRequired: true, entryMode: "STOP_TRIGGER", entryLabel: "سعر التفعيل" });
  });
});

it("uses venue time for MARKET and never treats a fresh local receipt as a trade price", () => {
  const stamp = Date.parse("2026-01-01T00:00:00Z");
  const matching = { symbol: "BTCUSDT", market: "Spot", source: "venue_only", remaining_ms: 8000 };
  const timed = { ...matching, status: "available", clock_basis: "venue", price: 104, observed_at: new Date(stamp).toISOString() };
  const receipt = { ...matching, status: "display_only", clock_basis: "local_receipt", price: null, display_price: 106, received_at: new Date(stamp).toISOString() };
  expect(analystVenueView(timed, "BTCUSDT", "Spot", stamp + 2000, stamp + 4000)).toMatchObject({ timed: true, value: 104 });
  expect(analystVenueView(receipt, "BTCUSDT", "Spot", stamp + 2000, stamp + 4000)).toMatchObject({ timed: false, value: 106 });
  expect(analystVenueView(timed, "BTCUSDT", "Spot", stamp + 10_000, stamp + 10_000)).toBeNull();
  expect(analystVenueView(receipt, "BTCUSDT", "Spot", stamp + 2000, stamp + 10_000)).toBeNull();
  expect(analystVenueView(timed, "BTCUSDT", "Futures", stamp + 2000, stamp + 4000)).toBeNull();
  expect(analystVenueView({ ...timed, observed_at: null }, "BTCUSDT", "Spot", stamp + 2000, stamp + 4000)).toBeNull();
});


it("carries the exact venue decimal for human review instead of rounding a small price to zero", () => {
  const stamp = Date.parse("2026-01-01T00:00:00Z");
  const exact = "0.00012345";
  const result = analystVenueView({ symbol: "BTCUSDT", market: "Spot", source: "venue_only", remaining_ms: 9000,
    status: "available", clock_basis: "venue", price: Number(exact), price_exact: exact,
    observed_at: new Date(stamp).toISOString() }, "BTCUSDT", "Spot", stamp + 1000, stamp + 1000);
  expect(result).toMatchObject({ timed: true, exact });
});
