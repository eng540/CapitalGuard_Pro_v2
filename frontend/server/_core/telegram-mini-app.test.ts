import express from "express";
import { createServer, type Server } from "node:http";
import { afterEach, describe, expect, it, vi } from "vitest";
import { registerTelegramMiniAppForwarding } from "./telegram-mini-app";
import { inputErrorHandler } from "./request-boundary";
import { createWebResourceLimits, MINIAPP_RESPONSE_BYTES, ORDINARY_JSON_BYTES } from "./resource-limits";

const env = { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "must-not-forward" };
let server: Server | undefined;
afterEach(async () => {
  if (!server) return;
  const s = server;
  server = undefined;
  await new Promise<void>(resolve => s.close(() => resolve()));
});

async function local(send: typeof fetch, settings = env, limits = createWebResourceLimits(() => 0)) {
  const app = express();
  registerTelegramMiniAppForwarding(app, settings, send, limits);
  app.use(inputErrorHandler);
  app.get("/portfolio", (_, res) => res.send("existing workspace"));
  const s = createServer(app);
  server = s;
  await new Promise<void>(resolve => s.listen(0, "127.0.0.1", resolve));
  const addr = s.address();
  if (!addr || typeof addr === "string") throw new Error("unavailable loopback");
  return `http://127.0.0.1:${addr.port}`;
}

describe("same-origin existing Telegram Mini App entry", () => {
  it("keeps the existing signed editor, suffix and safety headers on Web", async () => {
    const send = vi.fn(async (_url: unknown, _opts: unknown) => new Response("editor", {headers:{
      "Content-Type":"text/html", "Content-Security-Policy":"default-src 'none'", "Set-Cookie":"never-copy-this-value",
    }}));
    const base = await local(send);
    const result = await fetch(`${base}/preview/values?draft=example&unused=no`, {headers:{Cookie:"client-test", Authorization:"Bearer not-for-core"}});
    expect(await result.text()).toBe("editor");
    expect(result.headers.get("content-security-policy")).toBe("default-src 'none'");
    expect(result.headers.get("cache-control")).toBe("no-store");
    expect(result.headers.get("set-cookie")).toBeNull();
    expect(String(send.mock.calls[0][0])).toBe("https://core.example/preview/values?draft=example");
    expect(send.mock.calls[0][1]).toMatchObject({method:"GET", redirect:"error"});
    expect(send.mock.calls[0][1]).not.toHaveProperty("headers");
  });

  it("does not rewrite or bypass the existing Core Telegram authentication response", async () => {
    const send = vi.fn(async (_url: unknown, _opts: unknown) => Response.json({detail:"Authentication Failed"}, {status:403}));
    const base = await local(send);
    const body = JSON.stringify({initData:"test-fixture-signed-input", draft:"example", fields:{entry:"100"}});
    const result = await fetch(`${base}/api/webapp/preview-values`, {method:"PUT", headers:{"Content-Type":"application/json", Authorization:"Bearer not-for-core"}, body});
    expect(result.status).toBe(403);
    expect(await result.json()).toEqual({detail:"Authentication Failed"});
    expect(String(send.mock.calls[0][0])).toBe("https://core.example/api/webapp/preview-values");
    expect(send.mock.calls[0][1]).toMatchObject({method:"PUT", headers:{"Content-Type":"application/json"}, body});
    expect(send.mock.calls[0][1]).not.toHaveProperty("headers.Authorization");
  });

  it("bounds Mini App input and upstream response on the existing paths", async () => {
    const send = vi.fn(async () => new Response(new Uint8Array(MINIAPP_RESPONSE_BYTES + 1)));
    const base = await local(send);
    const result = await fetch(`${base}/api/webapp/preview-values`, {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text: "x".repeat(ORDINARY_JSON_BYTES) }),
    });
    expect(result.status).toBe(413);
    expect(send).not.toHaveBeenCalled();
    expect((await fetch(`${base}/new`)).status).toBe(502);
    expect(send).toHaveBeenCalledTimes(1);
  });

  it("limits forwarding admission without disturbing liveness or the editor entry", async () => {
    const limits = createWebResourceLimits(() => 0);
    const send = vi.fn(async () => new Response("ok"));
    const base = await local(send, env, limits);
    for (let n = 0; n < 30; n++) {
      const permit = limits.enter("miniWrite", "127.0.0.1");
      if ("release" in permit) permit.release();
    }
    const response = await fetch(`${base}/api/webapp/recommendations/preview`, {
      method: "POST", headers: { "Content-Type":"application/json" }, body: JSON.stringify({ draft: "fixture" }),
    });
    expect(response.status).toBe(429);
    expect(response.headers.get("retry-after")).toBe("60");
    expect(send).not.toHaveBeenCalled();
    expect((await fetch(`${base}/new`)).status).toBe(200);
  });

  it("does not forward unlisted routes, wrong methods or the existing Web portfolio", async () => {
    const send = vi.fn(async () => Response.json({}));
    const base = await local(send);
    expect(await (await fetch(`${base}/portfolio`)).text()).toBe("existing workspace");
    expect((await fetch(`${base}/api/webapp/read-models/trader/1/recommendations`)).status).toBe(404);
    expect((await fetch(`${base}/api/webapp/recommendations/confirm`)).status).toBe(405);
    expect((await fetch(`${base}/preview/values?draft=x&draft=y`)).status).toBe(400);
    expect(send).not.toHaveBeenCalled();
  });
});
