import type { CoreAnalystRecommendationInput, CoreAnalystRecommendationPreview } from "../../../server/core-adapter";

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


// Fixed-scale integers compare exact wire decimals regardless of JS Number rounding.
function exactUnits(value: string | number): bigint | null {
  const text = String(value);
  if (!/^[0-9]{1,24}(?:\.[0-9]{1,24})?$/.test(text)) return null;
  const [whole, fraction = ""] = text.split(".");
  return BigInt(whole + fraction.padEnd(24, "0"));
}
export function validMarketEntryBand(min: string, max: string) {
  const lo = exactUnits(min), hi = exactUnits(max);
  return lo !== null && hi !== null && lo > BigInt(0) && hi > lo;
}
export function exactMarketPriceDelta(entry: string, shown: string | null) {
  if (!shown) return null;
  const signed = exactUnits(entry), indicative = exactUnits(shown);
  if (signed === null || indicative === null) return null;
  const delta = signed - indicative;
  const digits = (delta < BigInt(0) ? -delta : delta).toString().padStart(25, "0");
  const decimal = digits.slice(-24).replace(/0+$/, "");
  return (delta < BigInt(0) ? "-" : delta > BigInt(0) ? "+" : "") + digits.slice(0,-24) + (decimal ? `.${decimal}` : "");
}

type ReviewTerms = Omit<CoreAnalystRecommendationInput, "actorTelegramId">;
export function signedMarketReviewProblem(preview: CoreAnalystRecommendationPreview, submitted: ReviewTerms, now: number) {
  const expiry = Date.parse(preview.market_review_expires_at ?? "");
  if (!Number.isFinite(expiry) || expiry <= now) return "EXPIRED";
  const band = submitted.marketEntryBand;
  if (!band || !validMarketEntryBand(band.min, band.max)) return "TERMS";
  const lo = exactUnits(band.min)!, hi = exactUnits(band.max)!, price = exactUnits(preview.entry);
  if (price === null || price <= lo || price >= hi) return "OUTSIDE";
  const eq = (a: string | number, b: string | number) => exactUnits(a) !== null && exactUnits(a) === exactUnits(b);
  const cardBounds = preview.market_entry_band;
  const targets = submitted.targetsRaw.split(/\s+/).map(t => t.split("@"));
  const channels = preview.publication?.channels;
  if (!preview.preview_token || preview.order_type !== "MARKET" || preview.asset !== submitted.asset ||
      preview.side !== submitted.side || preview.market !== submitted.market || !cardBounds ||
      !eq(cardBounds.min, band.min) || !eq(cardBounds.max, band.max) || !eq(preview.stop_loss, submitted.stopLoss) ||
      !Array.isArray(preview.targets) || targets.length !== preview.targets.length ||
      targets.some(([p,w],i) => !eq(p, preview.targets[i].price) || !eq(w, preview.targets[i].close_percent)) ||
      !Array.isArray(channels) || preview.publication.eligible_channel_count !== channels.length ||
      channels.length !== submitted.channelIds.length ||
      new Set(channels.map(x => x.id)).size !== channels.length ||
      channels.some(x => !submitted.channelIds.includes(x.id)) ||
      (preview.notes ?? "").trim() !== (submitted.notes ?? "").trim() ||
      (preview.leverage_x ?? null) !== (submitted.leverage ? Number(submitted.leverage) : null)) return "TERMS";
  return null;
}
