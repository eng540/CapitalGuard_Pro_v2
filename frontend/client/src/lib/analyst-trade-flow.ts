export type AnalystMarket = "Spot" | "Futures";
export type AnalystSide = "LONG" | "SHORT";
export type AnalystOrderType = "MARKET" | "LIMIT" | "STOP_MARKET";

export function getAnalystTradeFlow(market: AnalystMarket, orderType: AnalystOrderType) {
  const isMarket = orderType === "MARKET";
  const allowedSides: AnalystSide[] = market === "Spot" ? ["LONG"] : ["LONG", "SHORT"];
  return {
    allowedSides,
    manualEntryRequired: !isMarket,
    entryLabel: orderType === "STOP_MARKET" ? "سعر التفعيل" : "سعر الدخول",
    entryMode: isMarket ? "CORE_LIVE_PRICE" : orderType === "STOP_MARKET" ? "STOP_TRIGGER" : "LIMIT_PRICE",
  };
}


// A receipt can explain the display, never open MARKET. The local window must not outlive either the
// returned remaining time or the original timestamp. Wrong-scope/non-finite responses fail closed.
export function analystVenueView(raw: unknown, symbol: string, market: AnalystMarket, fetchedAt: number, now: number) {
  if (!raw || typeof raw !== "object" || !fetchedAt || fetchedAt > now) return null;
  const q = raw as Record<string, unknown>;
  if (q.source !== "venue_only" || q.symbol !== symbol || q.market !== market ||
      typeof q.remaining_ms !== "number" || !Number.isInteger(q.remaining_ms) || q.remaining_ms <= 0 || q.remaining_ms > 10_000) return null;
  const timed = q.status === "available" && q.clock_basis === "venue";
  const receipt = market === "Spot" && q.status === "display_only" && q.clock_basis === "local_receipt" && q.price === null;
  if (!timed && !receipt) return null;
  const value = timed ? q.price : q.display_price;
  const rawStamp = timed ? q.observed_at : q.received_at;
  const stamp = typeof rawStamp === "string" ? Date.parse(rawStamp) : Number.NaN;
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0 || !Number.isFinite(stamp) || stamp > now) return null;
  const expires = Math.min(stamp + 10_000, fetchedAt + q.remaining_ms);
  const exact = timed && typeof q.price_exact === "string" && /^[0-9]+(?:\.[0-9]+)?$/.test(q.price_exact) &&
    Number(q.price_exact) === value ? q.price_exact : null;
  return expires > now ? { value, timed, stamp, expires, exact } : null;
}

export function analystMarketQuoteRefreshDelay(raw: unknown, symbol: string, market: AnalystMarket, fetchedAt: number, now: number) {
  const view = analystVenueView(raw, symbol, market, fetchedAt, now);
  // Renewal gets a real transport margin inside the unchanged 10s trust limit. Missing and display-only
  // quotes use a bounded cadence; neither the start of a refresh nor its failure extends a quote's life.
  if (!view?.timed) return 4000;
  return Math.max(1200, Math.min(4000, view.expires - now - 3000));
}
