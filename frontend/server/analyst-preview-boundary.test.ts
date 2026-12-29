import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import express from "express";
import type { AddressInfo } from "node:net";
import type { Server } from "node:http";
import superjson from "superjson";
import { createExpressMiddleware } from "@trpc/server/adapters/express";
import { appRouter } from "./routers";

vi.hoisted(() => { process.env.NODE_ENV = "production"; });
const nativeFetch = globalThis.fetch;
const core = "https://core.example/api/webapp/recommendations/preview";
let server: Server;
let url: string;
const actor = { id: 23, openId: "telegram:123456", email: null, name: "Lab", loginMethod: "telegram", role: "analyst" as const, createdAt: new Date(), updatedAt: new Date(), lastSignedIn: new Date() };
const input = { asset: "BTCUSDT", market: "Spot", side: "LONG", orderType: "MARKET", entry: 0, stopLoss: 45483.50, targetsRaw: "45987.60@40 46147.99@60", channelIds: [-10001], marketSlippagePct: "0.10" };

beforeAll(async () => {
  vi.stubEnv("CAPITALGUARD_CORE_BASE_URL", "https://core.example");
  vi.stubEnv("CAPITALGUARD_CORE_API_KEY", "test-core-key");
  const app = express();
  app.use("/api/trpc", createExpressMiddleware({ router: appRouter, createContext: ({ req, res }) => ({ req, res, user: actor }) }));
  await new Promise<void>(resolve => { server = app.listen(0, "127.0.0.1", resolve); });
  url = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
});
afterEach(() => vi.unstubAllGlobals());
afterAll(async () => {
  vi.unstubAllEnvs();
  await new Promise<void>((resolve, reject) => server.close(error => error ? reject(error) : resolve()));
});

async function preview(payload: unknown, coreStatus = 200) {
  const upstream = vi.fn(async (_request: string | URL | Request, _init?: RequestInit) => Response.json(payload, { status: coreStatus }));
  vi.stubGlobal("fetch", upstream);
  const response = await nativeFetch(`${url}/api/trpc/capitalguard.analyst.previewRecommendation?batch=1`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ 0: superjson.serialize(input) }),
  });
  const responseBody = await response.text();
  expect(upstream).toHaveBeenCalledTimes(1);
  expect(String(upstream.mock.calls[0][0])).toBe(core);
  expect(JSON.parse(String(upstream.mock.calls[0][1]?.body))).toMatchObject({ order_type: "MARKET", market_slippage_pct: input.marketSlippagePct });
  expect(JSON.parse(String(upstream.mock.calls[0][1]?.body))).not.toHaveProperty("market_entry_band");
  return { status: response.status, result: JSON.parse(responseBody)[0], responseBody };
}

describe("Analyst MARKET signed preview HTTP boundary", () => {
  it.each([
    ["VALIDATION_ERROR", "Signed entry must be strictly inside the approved MARKET band.", "MARKET_PREVIEW_OUTSIDE_BAND"],
    ["VALIDATION_ERROR", "A fresh venue-timed price is required. Refresh the form price.", "MARKET_PREVIEW_QUOTE_STALE"],
    ["VALIDATION_ERROR", "The MARKET entry band must be strictly between the stop and first target.", "MARKET_PREVIEW_INVALID_BAND"],
    ["VALIDATION_ERROR", "لا يوجد سعر سوق موثّق وحديث. حدّث السعر ثم اطلب معاينة.", "MARKET_PREVIEW_QUOTE_STALE"],
    ["VALIDATION_ERROR", "نطاق الانزلاق يتجاوز الوقف أو أقرب هدف. عدّل الانزلاق أو مستويات الأسعار.", "MARKET_PREVIEW_INVALID_BAND"],
    ["INVALID_TARGETS", "At least one valid target is required", "INVALID_TARGETS"],
    ["UNSUPPORTED_VENUE_SYMBOL", "private-symbol-error", "UNSUPPORTED_VENUE_SYMBOL"],
    ["VENUE_SYMBOL_CATALOG_UNAVAILABLE", "private-catalog-error", "VENUE_SYMBOL_CATALOG_UNAVAILABLE"],
    ["VALIDATION_ERROR", "سعر الدخول لأمر LIMIT في الجهة الخاطئة من السعر الحالي (1557.25): شراء LONG ينتظر عند السعر أو دونه، وبيع SHORT عند السعر أو فوقه. استخدم STOP_MARKET للاختراق أو MARKET للدخول الفوري.", "LIMIT_ENTRY_WRONG_SIDE"],
    ["VALIDATION_ERROR", "سعر الدخول لأمر STOP_MARKET في الجهة الخاطئة من السعر الحالي، وسيُفعَّل فوراً. استخدم MARKET.", "STOP_ENTRY_ALREADY_REACHED"],
    ["VALIDATION_ERROR", "synthetic-private-canary", "VALIDATION_ERROR"],
  ])("maps a signed-preview business rejection %s (%s) to a safe explicit HTTP 400", async (code, message, expected) => {
    const { status, result, responseBody } = await preview({ ok: false, error: { code, message } });
    expect(status).toBe(400);
    expect(result.error.json).toMatchObject({ data: { code: "BAD_REQUEST", httpStatus: 400, analystPreviewReason: expected } });
    expect(result.error.json.message).toEqual(expect.stringMatching(/[A-Za-z]{3,}/));
    expect(result.error.json.message).not.toBe(expected);
    expect(result.result).toBeUndefined();
    expect(responseBody).not.toContain(message);
    expect(responseBody).not.toContain("stack");
  });

  it.each([200, 500])("keeps a real Core internal failure as HTTP 500 (upstream HTTP %s)", async coreStatus => {
    const { status, result, responseBody } = await preview({ ok: false, error: { code: "INTERNAL_ERROR", message: "internal-private-diagnostic" } }, coreStatus);
    expect(status).toBe(500);
    expect(result.error.json.data.code).toBe("INTERNAL_SERVER_ERROR");
    expect(result.error.json.data.analystPreviewReason).toBeUndefined();
    expect(responseBody).not.toContain("internal-private-diagnostic");
    expect(result.result).toBeUndefined();
  });

  it("preserves the token, exact band, signed price and expiry on successful HTTP 200", async () => {
    const card = { schema_version: 1, mode: "PREVIEW", asset: "BTCUSDT", market: "Spot", order_type: "MARKET", entry: "45866.22", market_slippage_pct: input.marketSlippagePct, market_entry_band:{min:"45820.35378",max:"45912.08622"}, market_review_observed_at:"2026-12-17T12:34:11+00:00", market_review_expires_at: "2026-12-17T12:44:11+00:00" };
    const ref = `preview-v1-${"a".repeat(64)}`;
    const { status, result } = await preview({ ok: true, preview: card, preview_token: "isolation-token", attempt_ref: ref });
    expect(status).toBe(200);
    expect(result.result.data.json).toEqual({ ...card, preview_token: "isolation-token", attempt_ref: ref });
  });
});
