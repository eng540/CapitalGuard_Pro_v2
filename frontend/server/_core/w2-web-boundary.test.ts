import { once } from "node:events";
import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MAX_WEB_RPC_BATCH } from "@shared/web-intake";
import { createWebResourceLimits, INTAKE_JSON_BYTES, ORDINARY_JSON_BYTES } from "./resource-limits";
import { sdk } from "./sdk";
import { ENV } from "./env";

let server: Server | undefined;
let originalKey: string;
let originalVercel: string | undefined;
beforeEach(() => {
  originalKey = ENV.cookieSecret;
  ENV.cookieSecret = "fixture-signing-key-not-used-outside-tests";
  originalVercel = process.env.VERCEL;
  process.env.VERCEL = "1";
});
afterEach(async () => {
  ENV.cookieSecret = originalKey;
  if (originalVercel === undefined) delete process.env.VERCEL;
  else process.env.VERCEL = originalVercel;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  if (server) {
    server.close();
    await once(server, "close");
    server = undefined;
  }
});

async function start(limits = createWebResourceLimits(() => 0)) {
  const { createCapitalGuardApp } = await import("./index");
  server = createServer(createCapitalGuardApp(limits));
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  return `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
}
const headers = { "Content-Type": "application/json" };
const post = (base: string, path: string, bytes: number) => fetch(`${base}${path}`, {
  method: "POST", headers, body: JSON.stringify({ text: "x".repeat(bytes) }),
});

describe("W2 Web HTTP boundary", () => {
  it("retires both storage route shapes without a provider request, and keeps liveness available", async () => {
    const send = vi.spyOn(globalThis, "fetch");
    const base = await start();
    expect((await fetch(`${base}/manus-storage`)).status).toBe(404);
    expect((await fetch(`${base}/manus-storage/fixture`)).status).toBe(404);
    expect((await fetch(`${base}/api/oauth/callback`)).status).toBe(404);
    expect((await fetch(`${base}/health`)).status).toBe(200);
    expect(send.mock.calls.every(([resource]) => String(resource).startsWith(base))).toBe(true);
  });

  it("uses the larger JSON envelope only for historical intake and rejects an oversized batch before auth", async () => {
    const auth = vi.spyOn(sdk, "authenticateRequest").mockRejectedValue(new Error("anonymous fixture"));
    const base = await start();
    const normal = await post(base, "/api/trpc/capitalguard.trader.cancelPendingUserTrade", ORDINARY_JSON_BYTES);
    expect(normal.status).toBe(413);
    expect(await normal.json()).toMatchObject({ error: { json: { data: { code: "PAYLOAD_TOO_LARGE" } } } });
    const tooLarge = await post(base, "/api/trpc/capitalguard.historicalIntake", INTAKE_JSON_BYTES);
    expect(tooLarge.status).toBe(413);
    expect(auth).not.toHaveBeenCalled();
    const within = await post(base, "/api/trpc/capitalguard.historicalIntake", ORDINARY_JSON_BYTES + 1);
    expect(within.status).toBe(401);
    expect(auth).toHaveBeenCalledTimes(1);
  });

  it("does not give an ordinary mutation a larger envelope by batching it with intake", async () => {
    const auth = vi.spyOn(sdk, "authenticateRequest").mockRejectedValue(new Error("anonymous fixture"));
    const base = await start();
    const names = "capitalguard.historicalIntake,capitalguard.trader.cancelPendingUserTrade";
    const payload = { "0": { json: { items: [{ rawText: "fixture item" }] } }, "1": { json: { text: "x".repeat(ORDINARY_JSON_BYTES) } } };
    const response = await fetch(`${base}/api/trpc/${names}?batch=1`, { method: "POST", headers, body: JSON.stringify(payload) });
    expect(response.status).toBe(413);
    expect(auth).not.toHaveBeenCalled();
  });

  it("rejects non-JSON transports without letting them reach tRPC", async () => {
    const auth = vi.spyOn(sdk, "authenticateRequest").mockRejectedValue(new Error("anonymous fixture"));
    const base = await start();
    const response = await fetch(`${base}/api/trpc/capitalguard.historicalIntake`, {
      method: "POST", headers: { "Content-Type":"application/x-www-form-urlencoded" }, body: "text=fixture",
    });
    expect(response.status).toBe(415);
    expect(auth).not.toHaveBeenCalled();
  });

  it("enforces the separate login admission budget on the actual tRPC login handler", async () => {
    const limits = createWebResourceLimits(() => 0);
    for (let n = 0; n < 24; n++) {
      const issued = limits.enter("login", "127.0.0.1");
      if ("release" in issued) issued.release();
    }
    const base = await start(limits);
    const response = await fetch(`${base}/api/trpc/auth.telegram`, {
      method: "POST", headers, body: JSON.stringify({ json: { initData: "isolated-provider-fixture-only" } }),
    });
    expect(response.status).toBe(429);
    expect(response.headers.get("retry-after")).toBe("60");
    expect((await fetch(`${base}/api/trpc/auth.me`)).status).toBe(200);
  });

  it("rejects a too-wide tRPC batch before building context and keeps normal queries available", async () => {
    const auth = vi.spyOn(sdk, "authenticateRequest").mockRejectedValue(new Error("anonymous fixture"));
    const base = await start();
    const paths = Array.from({length: MAX_WEB_RPC_BATCH + 1}, () => "auth.me").join(",");
    expect((await fetch(`${base}/api/trpc/${paths}?batch=1`)).status).toBe(413);
    expect(auth).not.toHaveBeenCalled();
    expect((await fetch(`${base}/api/trpc/auth.me`)).status).toBe(200);
    expect(auth).toHaveBeenCalledTimes(1);
  });
});
