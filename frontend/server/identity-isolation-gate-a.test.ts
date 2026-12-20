import { createHash } from "node:crypto";
import type { Server } from "node:http";
import type { AddressInfo } from "node:net";
import { COOKIE_NAME } from "@shared/const";
import superjson from "superjson";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TELEGRAM_LAUNCH_HEADER } from "../shared/telegram-launch";
import { ENV } from "./_core/env";
import { createWebResourceLimits } from "./_core/resource-limits";

vi.hoisted(() => { process.env.VERCEL = "1"; });
import { createCapitalGuardApp } from "./_core/index";

const store = vi.hoisted(() => ({
  users: new Map<string, Record<string, unknown>>(),
  sessions: new Map<string, { openId: string; appId: string; expiresAt: Date }>(),
}));
vi.mock("./db", async importOriginal => ({
  ...await importOriginal<typeof import("./db")>(),
  async upsertUser(row: { openId: string }) {
    store.users.set(row.openId, { id: store.users.size + 1, ...store.users.get(row.openId), ...row });
  },
  async getUserByOpenId(openId: string) { return store.users.get(openId); },
  async insertSession(row: { id: string; openId: string; appId: string; expiresAt: Date }) {
    store.sessions.set(row.id, row);
  },
  async hasActiveSession(id: string, appId: string, openId: string) {
    const row = store.sessions.get(id);
    return row?.appId === appId && row.openId === openId && row.expiresAt.getTime() > Date.now();
  },
  async deleteSession(id: string, appId: string, openId: string) {
    const row = store.sessions.get(id);
    if (row?.appId === appId && row.openId === openId) store.sessions.delete(id);
  },
}));

// Real Web HTTP, tRPC, cookie signing, launch binding, roles and Core adapter.
// Only Web storage and the upstream Core transport are doubled. No real data,
// credentials, provider, or Core feature-flag change is involved.
const owner = { id: 750001, role: "admin", ref: "TR-GATE-A-OWNER" };
const analyst = { id: 750002, role: "analyst", ref: "TR-GATE-A-ANALYST" };
const assign = { targetTelegramId: 750003, idempotencyKey: "e82110a8-2975-43fb-9a62-b3f49989e351" };
const cancel = (publicRef: string) => ({ publicRef, idempotencyKey: "synthetic-gate-a-cancel" });
const launch = (id: number, label: string) => new URLSearchParams({
  auth_date: String(Math.floor(Date.now() / 1000)),
  user: JSON.stringify({ id, first_name: label }),
  hash: `synthetic-${label}`,
}).toString();
const env = { ...ENV };
const clientFetch = globalThis.fetch;
const upstream = vi.fn<typeof fetch>();
let server: Server | undefined;
let origin: string;
let ownerLaunch: string;
let analystLaunch: string;

beforeEach(async () => {
  Object.assign(ENV, { appId: "gate-a-test", cookieSecret: "gate-a-synthetic-local-signing-key-only" });
  store.users.clear();
  store.sessions.clear();
  ownerLaunch = launch(owner.id, "Owner");
  analystLaunch = launch(analyst.id, "Analyst");
  vi.stubEnv("CAPITALGUARD_CORE_BASE_URL", "https://core-gate-a.invalid");
  vi.stubEnv("CAPITALGUARD_CORE_API_KEY", "gate-a-synthetic-core-key");
  upstream.mockReset().mockImplementation(async (request, init) => {
    const url = new URL(String(request));
    expect(url.origin).toBe("https://core-gate-a.invalid");
    expect(new Headers(init?.headers).get("authorization")).toBe("Bearer gate-a-synthetic-core-key");
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    if (url.pathname === "/api/webapp/telegram/verify") {
      const account = [owner, analyst].find(row => body.init_data === (row === owner ? ownerLaunch : analystLaunch));
      return account ? Response.json({ ok: true, telegram_id: account.id, role: account.role })
        : Response.json({ detail: "Authentication Failed" }, { status: 403 });
    }
    if (url.pathname === "/api/webapp/owner/operations-feed") {
      expect(url.searchParams.get("actor_telegram_id")).toBe(String(owner.id));
      return Response.json({ ok: true, events: [{ id: "OWNER-OPERATIONS-CANARY" }] });
    }
    if (url.pathname === "/api/webapp/identity/analyst-assignment") {
      expect(body.actor_telegram_id).toBe(owner.id);
      return Response.json({ ok: true, role: "analyst", changed: true });
    }
    for (const { id, ref, role } of [owner, analyst]) {
      const collection = `/api/webapp/read-models/trader/${id}/recommendations`;
      if (url.pathname === collection) {
        return Response.json({ ok: true, schema_version: "gate-a-fixture", items: [{ public_ref: ref }] });
      }
      if (url.pathname === `/api/webapp/read-models/trader/${id}/trade-command-outcome`) {
        expect(init?.method).toBe("POST");
        expect(body).toMatchObject({actor_telegram_id: id, public_ref: ref, action:"partial"});
        return Response.json({state:"CONFIRMED", action:"partial", receipt:{status:"ACTIVATED", closed_percent:25,
          remaining_open_size_percent:75, partial_close_price:110}});
      }
      if (url.pathname === `${collection}/${ref}/commands/cancel`) {
        expect(body.actor_telegram_id).toBe(id);
        return Response.json({ ok: true, entity_type: "USER_TRADE", public_ref: ref, status: "CANCELLED",
          close_price: null, pnl_percentage: null, replayed: false });
      }
      if (url.pathname === "/api/webapp/identity/workspace-role" && url.searchParams.get("actor_telegram_id") === String(id)) {
        return Response.json({ role, can_create_recommendation: true });
      }
    }
    throw new Error(`Unexpected fixture Core path: ${url.pathname}`);
  });
  vi.stubGlobal("fetch", upstream);
  await new Promise<void>(resolve => {
    server = createCapitalGuardApp(createWebResourceLimits()).listen(0, "127.0.0.1", resolve);
  });
  origin = `http://127.0.0.1:${(server!.address() as AddressInfo).port}`;
});

afterEach(async () => {
  if (server) await new Promise<void>(resolve => server!.close(() => resolve()));
  server = undefined;
  Object.assign(ENV, env);
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

async function rpc(name: string, options: { cookie?: string; proof?: string; input?: object; mutation?: boolean } = {}) {
  const { cookie, proof, input, mutation } = options;
  const wire = input && JSON.stringify(superjson.serialize(input));
  const path = `/api/trpc/${name}${!mutation && wire ? `?input=${encodeURIComponent(wire)}` : ""}`;
  const response = await clientFetch(origin + path, {
    method: mutation ? "POST" : "GET",
    headers: {
      ...(cookie ? { cookie } : {}),
      ...(proof !== undefined ? { [TELEGRAM_LAUNCH_HEADER]: proof } : {}),
      ...(mutation ? { "content-type": "application/json" } : {}),
    },
    body: mutation ? wire : undefined,
  });
  return { response, body: await response.json() };
}

const fingerprint = (value: string) => createHash("sha256").update(value).digest("hex");
async function signIn(initData: string, previousCookie?: string) {
  const result = await rpc("auth.telegram", {
    cookie: previousCookie, proof: fingerprint(initData), input: { initData }, mutation: true,
  });
  expect(result.response.status).toBe(200);
  const cookie = result.response.headers.get("set-cookie")?.split(";")[0];
  expect(cookie).toMatch(new RegExp(`^${COOKIE_NAME}=`));
  return cookie!;
}

function expectLaunchRefusal(result: Awaited<ReturnType<typeof rpc>>, status: number, code: string) {
  expect(result.response.status).toBe(status);
  expect(result.response.headers.get("cache-control")).toBe("private, no-store");
  expect(result.body.error.json).toMatchObject({
    message: expect.stringContaining("تعذر التحقق من حساب Telegram الحالي. أعد فتح التطبيق"),
    data: { code },
  });
  expect(result.body.result).toBeUndefined();
}

const scopedCalls = (session: {cookie: string; proof?: string}) => [
  rpc("capitalguard.recommendations", session),
  rpc("capitalguard.trader.cancelPendingUserTrade", { ...session, input: cancel(analyst.ref), mutation: true }),
  rpc("capitalguard.admin.operationsFeed", session),
  rpc("capitalguard.admin.assignAnalyst", { ...session, input: assign, mutation: true }),
];

describe("Gate A: one browser switches from owner to analyst", () => {
  it("blocks the old cookie on the analyst launch, then uses only the analyst's bound scope", async () => {
    const ownerCookie = await signIn(ownerLaunch);
    const old = { cookie: ownerCookie, proof: fingerprint(ownerLaunch) };
    const oldRead = await rpc("capitalguard.recommendations", old);
    expect(oldRead.body.result.data.json.items).toEqual([{ public_ref: owner.ref }]);
    const oldAdmin = await rpc("capitalguard.admin.operationsFeed", old);
    expect(oldAdmin.body.result.data.json.events).toEqual([{ id: "OWNER-OPERATIONS-CANARY" }]);
    const oldAdminAction = await rpc("capitalguard.admin.assignAnalyst", { ...old, input: assign, mutation: true });
    expect(oldAdminAction.body.result.data.json).toEqual({ changed: true });

    upstream.mockClear();
    const switched = { cookie: ownerCookie, proof: fingerprint(analystLaunch) };
    const denied = await Promise.all(scopedCalls(switched));
    for (const result of denied.slice(0, 2)) expectLaunchRefusal(result, 401, "UNAUTHORIZED");
    for (const result of denied.slice(2)) expectLaunchRefusal(result, 403, "FORBIDDEN");
    expect(upstream).not.toHaveBeenCalled();

    const analystCookie = await signIn(analystLaunch, ownerCookie);
    expect(analystCookie).not.toBe(ownerCookie);
    const current = { ...switched, cookie: analystCookie };
    const me = await rpc("auth.me", current);
    expect(me.body.result.data.json).toMatchObject({ openId: `telegram:${analyst.id}`, role: "analyst" });
    upstream.mockClear();
    const [read, action, adminRead, adminAction] = await Promise.all(scopedCalls(current));
    expect(read.response.status).toBe(200);
    expect(read.body.result.data.json.items).toEqual([{ public_ref: analyst.ref }]);
    expect(action.response.status).toBe(200);
    expect(action.body.result.data.json).toMatchObject({ public_ref: analyst.ref, status: "CANCELLED" });
    for (const result of [adminRead, adminAction]) {
      expect(result.response.status).toBe(403);
      expect(result.body.error.json.data.code).toBe("FORBIDDEN");
      expect(result.body.result).toBeUndefined();
    }
    const scope = `https://core-gate-a.invalid/api/webapp/read-models/trader/${analyst.id}/recommendations`;
    expect(upstream.mock.calls.map(([url]) => url).sort()).toEqual([scope, `${scope}/${analyst.ref}/commands/cancel`]);
    const call = upstream.mock.calls.find(([, init]) => init?.method === "POST");
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ actor_telegram_id: analyst.id, idempotency_key: "synthetic-gate-a-cancel" });
  });

  it("requires the current account and matching launch to read an attempt by POST", async () => {
    const ownerCookie = await signIn(ownerLaunch);
    const analystCookie = await signIn(analystLaunch, ownerCookie);
    const request = (cookie: string, proof: string, accountId: number, publicRef: string) => rpc("capitalguard.trader.userTradeCommandOutcome", {
      cookie, proof, input: {accountId,publicRef,action:"partial",reviewValue:25,idempotencyKey:"synthetic-gate-a-attempt"}, mutation:true,
    });
    upstream.mockClear();
    expectLaunchRefusal(await request(ownerCookie, fingerprint(analystLaunch), 1, owner.ref), 401, "UNAUTHORIZED");
    expectLaunchRefusal(await request(analystCookie, fingerprint(analystLaunch), 1, owner.ref), 403, "FORBIDDEN");
    expect(upstream).not.toHaveBeenCalled();
    const response = await request(analystCookie, fingerprint(analystLaunch), 2, analyst.ref);
    expect(response.response.status).toBe(200);
    expect(response.response.headers.get("cache-control")).toBe("private, no-store");
    expect(response.body.result.data.json).toEqual({state:"CONFIRMED",action:"partial",receipt:{status:"ACTIVATED",
      closed_percent:25,remaining_open_size_percent:75,partial_close_price:110}});
    expect(upstream.mock.calls.map(([url]) => url)).toEqual([
      `https://core-gate-a.invalid/api/webapp/read-models/trader/${analyst.id}/trade-command-outcome`,
    ]);
  });

  it("fails closed in Arabic with an absent launch or a refused identity, without recovering the previous owner", async () => {
    const ownerCookie = await signIn(ownerLaunch);
    upstream.mockClear();
    const missing = await Promise.all(scopedCalls({ cookie: ownerCookie }));
    for (const result of missing.slice(0, 2)) expectLaunchRefusal(result, 401, "UNAUTHORIZED");
    for (const result of missing.slice(2)) expectLaunchRefusal(result, 403, "FORBIDDEN");
    expect(upstream).not.toHaveBeenCalled();

    const rejectedLaunch = launch(analyst.id, "Refused");
    const current = { cookie: ownerCookie, proof: fingerprint(rejectedLaunch) };
    const login = await rpc("auth.telegram", { ...current, input: { initData: rejectedLaunch }, mutation: true });
    // Login's existing API reports a machine code. Protected calls carry the Arabic refusal.
    expect(login.response.status).toBe(403);
    expect(login.body.error.json.message).toBe("CAPITALGUARD_TMA_AUTH_DENIED");
    expect(login.response.headers.has("set-cookie")).toBe(false);
    const me = await rpc("auth.me", current);
    expect(me.body.result.data.json).toBeNull();
    const denied = await Promise.all(scopedCalls(current));
    for (const result of denied.slice(0, 2)) expectLaunchRefusal(result, 401, "UNAUTHORIZED");
    for (const result of denied.slice(2)) expectLaunchRefusal(result, 403, "FORBIDDEN");
    expect(upstream.mock.calls.map(([url]) => url)).toEqual(["https://core-gate-a.invalid/api/webapp/telegram/verify"]);
  });
});
