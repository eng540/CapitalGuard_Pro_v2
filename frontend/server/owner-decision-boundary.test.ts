import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import express from "express";
import type { AddressInfo } from "node:net";
import type { Server } from "node:http";
import { createExpressMiddleware } from "@trpc/server/adapters/express";
import { appRouter } from "./routers";

vi.hoisted(() => { process.env.NODE_ENV = "production"; });
const nativeFetch = globalThis.fetch;
let server: Server;
let url: string;
const actor = { id: 101, openId: "telegram:123456", email: null, name: "Lab", loginMethod: "telegram", role: "trader" as const, createdAt: new Date(), updatedAt: new Date(), lastSignedIn: new Date() };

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

async function snapshot(corePayload: unknown, coreStatus: number) {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json(corePayload, { status: coreStatus })));
  const input = encodeURIComponent(JSON.stringify({ 0: { json: { accountId: 101 } } }));
  const response = await nativeFetch(
    `${url}/api/trpc/capitalguard.core.traderSnapshot?batch=1&input=${input}`);
  const body = await response.text();
  return { status: response.status, result: JSON.parse(body)[0], body,
    cacheControl: response.headers.get("cache-control") };
}

describe("owner restriction reason HTTP boundary", () => {
  it("an owner decision reaches the browser verbatim, marked ownerDecision, with no stack", async () => {
    const reason = "عرض بيانات الحساب الخاصة مقيد حالياً بقرار المالك: صيانة مجدولة";
    const { status, result, body, cacheControl } = await snapshot(
      { detail: { code: "WEB_PERSONAL_READS_PAUSED", message: reason } }, 503);
    expect(status).toBe(403);
    expect(result.error.json.message).toBe(reason);
    expect(result.error.json.data).toMatchObject({ code: "FORBIDDEN", httpStatus: 403, ownerDecision: true });
    expect(body).not.toContain("stack");
    expect(cacheControl).toContain("no-store");
  });

  it("a policy-read failure reaches the browser unmarked, never as an owner decision", async () => {
    const reason = "تعذرت قراءة قيد المالك المحفوظ الآن؛ لم يُفترض فتح أو تقييد. أعد المحاولة.";
    const { status, result } = await snapshot(
      { detail: { code: "OWNER_CONTROL_UNAVAILABLE", surface: "web_personal_reads", message: reason } }, 503);
    expect(status).toBe(503);
    expect(result.error.json.message).toBe(reason);
    expect(result.error.json.data.code).toBe("SERVICE_UNAVAILABLE");
    expect(result.error.json.data.ownerDecision).toBeUndefined();
  });
});
