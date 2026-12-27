import { createHash } from "node:crypto";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { COOKIE_NAME } from "@shared/const";
import { TELEGRAM_LAUNCH_HEADER, TELEGRAM_LAUNCH_REQUIRED } from "../shared/telegram-launch";
import { createPagesHandler, type PagesEnv } from "./_core/fetch-app";
import { ENV } from "./_core/env";
import { createWebResourceLimits, LEGACY_PUBLIC_RESPONSE_BYTES } from "./_core/resource-limits";

// In-memory Web identity store: the network boundary double for the Web DB.
const fixture = vi.hoisted(() => ({
  users: new Map<string, Record<string, unknown>>(),
  sessions: new Map<string, { openId: string; appId: string; expiresAt: Date }>(),
}));
vi.mock("./db", async importOriginal => ({
  ...await importOriginal<typeof import("./db")>(),
  async upsertUser(user: Record<string, unknown>) {
    const existing = fixture.users.get(String(user.openId));
    fixture.users.set(String(user.openId), { id: fixture.users.size + 1, email: null, ...existing, ...user });
  },
  async getUserByOpenId(openId: string) { return fixture.users.get(openId); },
  async insertSession(row: { id: string; openId: string; appId: string; expiresAt: Date }) {
    fixture.sessions.set(row.id, row);
  },
  async hasActiveSession(id: string, appId: string, openId: string) {
    const row = fixture.sessions.get(id);
    return row?.appId === appId && row?.openId === openId && row.expiresAt.getTime() > Date.now();
  },
  async deleteSession(id: string, appId: string, openId: string) {
    const row = fixture.sessions.get(id);
    if (row?.appId === appId && row?.openId === openId) fixture.sessions.delete(id);
  },
}));

const ORIGIN = "https://capitalguard-web.pages.dev";
const coreCalls: Array<{ url: string; method: string; authorization: string | null; cookie: string | null; body: unknown }> = [];
const roles: Record<number, string> = { 111: "trader", 222: "analyst" };

function coreFetch(input: string | URL | Request, init: RequestInit = {}): Promise<Response> {
  const url = new URL(String(input));
  const headers = new Headers(init.headers);
  const body = typeof init.body === "string" ? JSON.parse(init.body) : null;
  coreCalls.push({
    url: url.toString(), method: init.method ?? "GET",
    authorization: headers.get("authorization"), cookie: headers.get("cookie"), body,
  });
  if (url.pathname === "/api/webapp/telegram/verify") {
    const params = new URLSearchParams(body.init_data);
    const user = JSON.parse(params.get("user") ?? "{}");
    if (!user.id) {
      return Promise.resolve(Response.json({ detail: { code: "Telegram identity is invalid" } }, { status: 403 }));
    }
    return Promise.resolve(Response.json({ ok: true, telegram_id: user.id, role: roles[user.id] ?? "user" }));
  }
  if (url.pathname === "/api/webapp/identity/workspace-role") {
    const actor = Number(url.searchParams.get("actor_telegram_id"));
    return Promise.resolve(Response.json({ role: roles[actor] ?? "user", can_create_recommendation: actor === 222 }));
  }
  if (url.pathname === "/api/webapp/price") {
    return Promise.resolve(Response.json({ ok: true, symbol: url.searchParams.get("symbol"), price: 100000 }));
  }
  if (url.pathname.startsWith("/api/webapp/channel-following/")) {
    return Promise.resolve(Response.json({ ok: true, item: { watch_id: 7, following: body.following, actor: body.actor_telegram_id } }));
  }
  if (url.pathname === "/ready") return Promise.resolve(Response.json({ status: "ready" }));
  return Promise.resolve(Response.json({ detail: "not found" }, { status: 404 }));
}

const env: PagesEnv = {
  JWT_SECRET: "fixture-signing-key-not-used-outside-tests",
  CAPITALGUARD_WEB_APP_ID: "fixture-app",
  CAPITALGUARD_CORE_BASE_URL: "https://core.fixture",
  CAPITALGUARD_CORE_API_KEY: "fixture-core-key",
  ASSETS: {
    async fetch(request: Request) {
      const path = new URL(request.url).pathname;
      if (path === "/index.html") return new Response("<html>app</html>", { headers: { "Content-Type": "text/html" } });
      if (path === "/assets/app-abc.js") return new Response("js", { headers: { "Content-Type": "text/javascript" } });
      return new Response("missing", { status: 404 });
    },
  },
};

const handler = createPagesHandler(undefined, coreFetch as typeof fetch);
const config = { ...ENV };
const savedEnv = { ...process.env };

function initData(id: number, name: string) {
  const user = encodeURIComponent(JSON.stringify({ id, first_name: name }));
  return `user=${user}&auth_date=${Math.floor(Date.now() / 1000)}&hash=fixturehash`;
}
const digest = (launch: string) => createHash("sha256").update(launch).digest("hex");

async function login(id: number, name: string) {
  const launch = initData(id, name);
  const response = await handler(new Request(`${ORIGIN}/api/trpc/auth.telegram`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Origin: ORIGIN },
    body: JSON.stringify({ json: { initData: launch } }),
  }), env);
  const setCookie = response.headers.get("set-cookie") ?? "";
  const cookie = setCookie.split(";")[0];
  return { launch, response, setCookie, cookie };
}

beforeEach(() => {
  fixture.users.clear();
  fixture.sessions.clear();
  coreCalls.length = 0;
  vi.stubGlobal("fetch", coreFetch);
});
afterEach(() => {
  Object.assign(ENV, config);
  process.env = { ...savedEnv };
  vi.unstubAllGlobals();
});

describe("Cloudflare Pages host", () => {
  it("logs in with proven Telegram identity and sets the bound session cookie", async () => {
    const { response, setCookie } = await login(111, "Trader One");
    expect(response.status).toBe(200);
    const payload = await response.json();
    expect(payload.result.data.json.openId).toBe("telegram:111");
    expect(setCookie).toContain(`${COOKIE_NAME}=`);
    expect(setCookie).toContain("HttpOnly");
    expect(setCookie).toContain("Secure");
    expect(setCookie).toContain("SameSite=None");
    const verify = coreCalls.find(call => call.url.includes("/telegram/verify"));
    expect(verify?.authorization).toBe("Bearer fixture-core-key");
  });

  it("serves auth.me and a protected read only with cookie plus matching launch", async () => {
    const { launch, cookie } = await login(111, "Trader One");
    const me = await handler(new Request(`${ORIGIN}/api/trpc/auth.me`, {
      headers: { Cookie: cookie, [TELEGRAM_LAUNCH_HEADER]: digest(launch) },
    }), env);
    expect(me.status).toBe(200);
    expect((await me.json()).result.data.json).toMatchObject({ openId: "telegram:111", role: "trader" });

    const input = encodeURIComponent(JSON.stringify({ json: { symbol: "BTCUSDT", market: "Futures" } }));
    const price = await handler(new Request(`${ORIGIN}/api/trpc/capitalguard.core.price?input=${input}`, {
      headers: { Cookie: cookie, [TELEGRAM_LAUNCH_HEADER]: digest(launch) },
    }), env);
    expect(price.status).toBe(200);
    expect((await price.json()).result.data.json).toMatchObject({ symbol: "BTCUSDT", price: 100000 });

    // Same cookie, no launch proof: identity is not proven, no silent fallback.
    const unbound = await handler(new Request(`${ORIGIN}/api/trpc/auth.me`, {
      headers: { Cookie: cookie },
    }), env);
    expect((await unbound.json()).result.data.json).toBeNull();
  });

  it("refuses protected procedures without identity, in Arabic", async () => {
    const input = encodeURIComponent(JSON.stringify({ json: { symbol: "BTCUSDT" } }));
    const response = await handler(new Request(`${ORIGIN}/api/trpc/capitalguard.core.price?input=${input}`), env);
    expect(response.status).toBe(401);
    const payload = await response.json();
    expect(payload.error.json.message).toBe(TELEGRAM_LAUNCH_REQUIRED);
  });

  it("isolates users: a write carries its own actor, never another session's", async () => {
    const first = await login(111, "Trader One");
    const second = await login(222, "Analyst Two");
    const write = await handler(new Request(`${ORIGIN}/api/trpc/capitalguard.setChannelFollowing`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json", Origin: ORIGIN,
        Cookie: second.cookie, [TELEGRAM_LAUNCH_HEADER]: digest(second.launch),
      },
      body: JSON.stringify({ json: { watchId: 7, following: true, expectedVersion: "v1" } }),
    }), env);
    expect(write.status).toBe(200);
    const command = coreCalls.find(call => call.url.includes("/channel-following/"));
    expect((command?.body as { actor_telegram_id: number }).actor_telegram_id).toBe(222);

    // First user's cookie with second user's launch proves nobody.
    const crossed = await handler(new Request(`${ORIGIN}/api/trpc/auth.me`, {
      headers: { Cookie: first.cookie, [TELEGRAM_LAUNCH_HEADER]: digest(second.launch) },
    }), env);
    expect((await crossed.json()).result.data.json).toBeNull();
  });

  it("keeps the request boundary: CSRF, batch cap, JSON-only mutations", async () => {
    const csrf = await handler(new Request(`${ORIGIN}/api/trpc/auth.logout`, {
      method: "POST", headers: { "Content-Type": "application/json", Origin: "https://evil.example" },
      body: JSON.stringify({ json: null }),
    }), env);
    expect(csrf.status).toBe(403);
    expect((await csrf.json()).error.message).toContain("رُفض الطلب");

    const batch = Array.from({ length: 17 }, () => "auth.me").join(",");
    const tooBig = await handler(new Request(`${ORIGIN}/api/trpc/${batch}?batch=1`), env);
    expect(tooBig.status).toBe(413);

    const wrongType = await handler(new Request(`${ORIGIN}/api/trpc/auth.logout`, {
      method: "POST", headers: { "Content-Type": "text/plain", Origin: ORIGIN }, body: "x",
    }), env);
    expect(wrongType.status).toBe(415);
  });

  it("serves health, static assets, SPA fallback and honest 404s", async () => {
    const health = await handler(new Request(`${ORIGIN}/health`), env);
    expect(health.status).toBe(200);
    expect((await health.json()).service).toBe("capitalguard-web");
    expect(health.headers.get("content-security-policy")).toContain("frame-ancestors");

    const asset = await handler(new Request(`${ORIGIN}/assets/app-abc.js`), env);
    expect(asset.status).toBe(200);
    expect(asset.headers.get("cache-control")).toContain("immutable");

    const known = await handler(new Request(`${ORIGIN}/portfolio`), env);
    expect(known.status).toBe(200);
    expect(await known.text()).toContain("app");

    const unknown = await handler(new Request(`${ORIGIN}/no-such-page`), env);
    expect(unknown.status).toBe(404);

    const apiUnknown = await handler(new Request(`${ORIGIN}/api/nope`), env);
    expect(apiUnknown.status).toBe(404);
    expect((await apiUnknown.json()).error.code).toBe("NOT_FOUND");
  });

  it("forwards Mini App routes to Core without forwarding cookies", async () => {
    const ready = await handler(new Request(`${ORIGIN}/ready`, {
      headers: { Cookie: `${COOKIE_NAME}=secret` },
    }), env);
    expect(ready.status).toBe(200);
    expect((await ready.json()).status).toBe("ready");
    const forwarded = coreCalls.find(call => call.url.endsWith("/ready"));
    expect(forwarded?.cookie).toBeNull();
    expect(forwarded?.authorization).toBeNull();
  });
});

describe("legacy public-record proxy guards", () => {
  const legacyEnv: PagesEnv = { ...env, CAPITALGUARD_WEB_LEGACY_ORIGIN: "https://legacy.fixture" };

  it("serves methodology natively on Pages, without legacy proxy or archive surface", async () => {
    const send = vi.fn(async () => new Response("x")) as unknown as typeof fetch;
    const pages = createPagesHandler(createWebResourceLimits(), send);
    for (const candidate of [env, legacyEnv]) {
      const response = await pages(new Request(`${ORIGIN}/methodology?lang=ar`, {
        headers: { cookie: "arbitrary=private" },
      }), candidate);
      const html = await response.text();
      expect(response.status).toBe(200);
      expect(response.headers.get("content-type")).toContain("text/html");
      expect(response.headers.get("cache-control")).toContain("s-maxage=3600");
      expect(response.headers.get("content-security-policy")).toContain("script-src 'none'");
      expect(response.headers.get("set-cookie")).toBeNull();
      expect(html).toContain('lang="ar" dir="rtl"');
      expect(html).toContain("ما الذي يثبته السجل؟");
      expect(html).toContain("لا يدخل في المقام أو في R");
      expect(html).not.toContain("/archive");
      expect(html).not.toContain("arbitrary=private");
      expect(html).not.toContain("<script");
    }
    expect(send).not.toHaveBeenCalled();
    const head = await pages(new Request(`${ORIGIN}/methodology`, { method: "HEAD" }), env);
    expect(head.status).toBe(200);
    expect(await head.text()).toBe("");
    const post = await pages(new Request(`${ORIGIN}/methodology`, { method: "POST" }), env);
    expect(post.status).toBe(405);
    expect(post.headers.get("allow")).toBe("GET, HEAD");
  });

  it("forwards a normal legacy page, preserves path+query, and strips set-cookie", async () => {
    const seen: string[] = [];
    const send = (async (input: string | URL | Request) => {
      seen.push(String(input));
      return new Response("<html>privacy</html>", {
        headers: { "Content-Type": "text/html", "Set-Cookie": "session=secret" },
      });
    }) as typeof fetch;
    const pages = createPagesHandler(createWebResourceLimits(), send);
    const response = await pages(new Request(`${ORIGIN}/privacy?lang=ar`), legacyEnv);
    expect(response.status).toBe(200);
    expect(await response.text()).toContain("privacy");
    expect(response.headers.get("set-cookie")).toBeNull();
    expect(seen).toEqual(["https://legacy.fixture/privacy?lang=ar"]);
  });

  it("answers the neutral 404 without a legacy origin and never calls upstream", async () => {
    delete process.env.CAPITALGUARD_WEB_LEGACY_ORIGIN;
    const send = vi.fn(async () => new Response("x")) as unknown as typeof fetch;
    const pages = createPagesHandler(createWebResourceLimits(), send);
    const response = await pages(new Request(`${ORIGIN}/archive/2026`), env);
    expect(response.status).toBe(404);
    expect(send).not.toHaveBeenCalled();
  });

  it("rejects over-rate clients with 429 + Retry-After before upstream", async () => {
    const limits = createWebResourceLimits(() => 0);
    for (let n = 0; n < 60; n++) {
      const permit = limits.enter("legacyPublic", "peer-unknown");
      if ("release" in permit) permit.release();
    }
    const send = vi.fn(async () => new Response("x")) as unknown as typeof fetch;
    const pages = createPagesHandler(limits, send);
    const response = await pages(new Request(`${ORIGIN}/archive/2026`), legacyEnv);
    expect(response.status).toBe(429);
    expect(response.headers.get("retry-after")).toBe("60");
    expect(send).not.toHaveBeenCalled();
  });

  it("rejects an oversized query with 414 before upstream", async () => {
    const send = vi.fn(async () => new Response("x")) as unknown as typeof fetch;
    const pages = createPagesHandler(createWebResourceLimits(), send);
    const response = await pages(
      new Request(`${ORIGIN}/evidence/rec-1?q=${"a".repeat(5000)}`), legacyEnv,
    );
    expect(response.status).toBe(414);
    expect(send).not.toHaveBeenCalled();
  });

  it("bounds the upstream response body instead of streaming it raw", async () => {
    const send = (async () => new Response(
      new Uint8Array(LEGACY_PUBLIC_RESPONSE_BYTES + 1),
      { headers: { "Content-Type": "text/html" } },
    )) as typeof fetch;
    const pages = createPagesHandler(createWebResourceLimits(), send);
    const response = await pages(new Request(`${ORIGIN}/privacy`), legacyEnv);
    expect(response.status).toBe(502);
  });
});
