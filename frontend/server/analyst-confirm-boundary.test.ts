import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import express from "express";
import type { AddressInfo } from "node:net";
import type { Server } from "node:http";
import superjson from "superjson";
import { createExpressMiddleware } from "@trpc/server/adapters/express";
import { appRouter } from "./routers";

vi.hoisted(() => { process.env.NODE_ENV = "production"; });
const nativeFetch = globalThis.fetch;
const core = "https://core.example/api/webapp/recommendations/confirm";
let server: Server;
let url: string;
const actor = { id: 23, openId: "telegram:123456", email: null, name: "Lab", loginMethod: "telegram", role: "analyst" as const, createdAt: new Date(), updatedAt: new Date(), lastSignedIn: new Date() };
const input = { previewToken: "isolated-signed-token", reviewedMarketEntry: "45866.22", asset: "BTCUSDT", market: "Spot", side: "LONG", orderType: "MARKET", entry: 0, stopLoss: 45483.50, targetsRaw: "45987.60@40 46147.99@60", channelIds: [-10001], marketSlippagePct: "0.10" };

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

async function confirm(payload: unknown, coreStatus = 200) {
  const upstream = vi.fn(async (_request: string | URL | Request, _init?: RequestInit) => Response.json(payload, { status: coreStatus }));
  vi.stubGlobal("fetch", upstream);
  const response = await nativeFetch(`${url}/api/trpc/capitalguard.analyst.confirmRecommendation?batch=1`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ 0: superjson.serialize(input) }),
  });
  const responseBody = await response.text();
  expect(upstream).toHaveBeenCalledTimes(1);
  expect(String(upstream.mock.calls[0][0])).toBe(core);
  expect(JSON.parse(String(upstream.mock.calls[0][1]?.body))).toMatchObject({ order_type: "MARKET", market_slippage_pct: input.marketSlippagePct, reviewed_market_entry: input.reviewedMarketEntry, preview_token: input.previewToken });
  expect(JSON.parse(String(upstream.mock.calls[0][1]?.body))).not.toHaveProperty("market_entry_band");
  return { status: response.status, result: JSON.parse(responseBody)[0], responseBody };
}

describe("Analyst signed confirmation HTTP boundary", () => {
  it.each(["MARKET_REVIEW_CHANGED", "MARKET_PREVIEW_ALREADY_USED", "PREVIEW_REQUIRED", "VALIDATION_ERROR", "COMMAND_REJECTED", "INVALID_TARGETS", "UNSUPPORTED_VENUE_SYMBOL", "VENUE_SYMBOL_CATALOG_UNAVAILABLE"])(
    "maps an explicit Core business refusal %s to HTTP 400 with structured safe cause", async reason => {
      const privateMessage = "synthetic-private-confirm-detail";
      const { status, result, responseBody } = await confirm({ ok: false, error: { code: reason, message: privateMessage } });
      expect(status).toBe(400);
      expect(result.error.json).toMatchObject({ data: { code: "BAD_REQUEST", httpStatus: 400, analystConfirmReason: reason } });
      expect(result.error.json.message).toMatch(/[A-Za-z]{3,}/);
      expect(result.error.json.message).not.toBe(reason);
      expect(result.result).toBeUndefined();
      expect(responseBody).not.toContain(privateMessage);
      expect(responseBody).not.toContain(input.previewToken);
      expect(responseBody).not.toContain("stack");
    });

  it.each([
    ["سعر الدخول لأمر LIMIT في الجهة الخاطئة من السعر الحالي (1557.25): شراء LONG ينتظر عند السعر أو دونه، وبيع SHORT عند السعر أو فوقه. استخدم STOP_MARKET للاختراق أو MARKET للدخول الفوري.", "LIMIT_ENTRY_WRONG_SIDE"],
    ["سعر الدخول لأمر STOP_MARKET في الجهة الخاطئة من السعر الحالي، وسيُفعَّل فوراً. استخدم MARKET.", "STOP_ENTRY_ALREADY_REACHED"],
  ])("names the wrong-side entry rule crossed between preview and confirm as %s", async (message, expected) => {
    const { status, result, responseBody } = await confirm({ ok: false, error: { code: "VALIDATION_ERROR", message } });
    expect(status).toBe(400);
    expect(result.error.json).toMatchObject({ data: { code: "BAD_REQUEST", httpStatus: 400, analystConfirmReason: expected } });
    expect(result.result).toBeUndefined();
    expect(responseBody).not.toContain(message);
    expect(responseBody).not.toContain("1557.25");
  });

  it.each(["CONFIRMATION_PENDING", "INTERNAL_ERROR", "NOT_A_RECOGNIZED_REJECTION"])(
    "keeps %s out of the definitive refusal lane", async reason => {
      const { status, result, responseBody } = await confirm({ ok: false, error: { code: reason, message: "synthetic-private-confirm-detail" } });
      expect(status).toBe(500);
      expect(result.error.json.data).toMatchObject({ code: "INTERNAL_SERVER_ERROR", httpStatus: 500 });
      expect(result.error.json.data.analystConfirmReason).toBeUndefined();
      expect(responseBody).not.toContain("synthetic-private-confirm-detail");
      expect(result.result).toBeUndefined();
    });

  it("preserves the signed confirmation receipt as HTTP 200 with exact review and venue prices", async () => {
    const receipt = { ok: true, entity_type: "RECOMMENDATION", public_ref: "REC-SYNTHETIC", publication: { state: "QUEUED", queued_delivery_count: 1 }, replayed: false,
      market_confirmation: { reviewed_entry: "45866.22", venue_price: "45866.23", delta_from_reviewed_entry: "0.01", venue_observed_at: "2026-12-17T12:37:26.152000+00:00" } };
    const { status, result } = await confirm(receipt);
    expect(status).toBe(200);
    expect(result.result.data.json).toEqual(receipt);
  });
});
