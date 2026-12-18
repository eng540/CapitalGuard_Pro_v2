import { createHash, randomUUID } from "node:crypto";
import { SignJWT } from "jose";
import { TELEGRAM_LAUNCH_HEADER } from "../shared/telegram-launch";
import { createContext } from "./_core/context";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Request } from "express";
import { COOKIE_NAME } from "@shared/const";
import { appRouter } from "./routers";
import type { TrpcContext } from "./_core/context";
import { ENV, requireWebSigningKey } from "./_core/env";
import { sdk, SESSION_TTL_MS } from "./_core/sdk";

const fixture = vi.hoisted(() => ({
  row: { openId: "telegram:1234", name: "Fixture Owner", role: "admin" },
  analyst: { openId: "telegram:2002", name: "Second Fixture", role: "analyst" },
  inactive: { openId:"telegram:3003", name:"Unassigned Fixture", role:"user" },
  upsert: vi.fn(),
  sessions: new Map<string, { openId: string; appId: string; expiresAt: Date }>(),
}));
vi.mock("./db", async importOriginal => ({
  ...await importOriginal<typeof import("./db")>(),
  upsertUser: fixture.upsert,
  async getUserByOpenId(openId: string) { return [fixture.row, fixture.analyst, fixture.inactive].find(row => row.openId === openId); },
  async insertSession(row: { id: string; openId: string; appId: string; expiresAt: Date }) { fixture.sessions.set(row.id, row); },
  async hasActiveSession(id: string, appId: string, openId: string) {
    const row = fixture.sessions.get(id);
    return row?.appId === appId && row?.openId === openId && row.expiresAt.getTime() > Date.now();
  },
  async deleteSession(id: string, appId: string, openId: string) {
    const row = fixture.sessions.get(id);
    if (row?.appId === appId && row?.openId === openId) fixture.sessions.delete(id);
  },
}));

const launchA = "verified-fixture-launch-owner";
const launchB = "verified-fixture-launch-analyst";
const digest = (launch: string) => createHash("sha256").update(launch).digest("hex");
const req = (token: string, launch: string | null = launchA) => ({ headers: {
  cookie: `${COOKIE_NAME}=${token}`, ...(launch ? { [TELEGRAM_LAUNCH_HEADER]: digest(launch) } : {}),
} } as Request);
const config = { ...ENV };
beforeEach(() => {
  ENV.appId = "fixture-app";
  ENV.cookieSecret = "fixture-signing-key-not-used-outside-tests";
  fixture.sessions.clear();
  fixture.upsert.mockClear();
});
afterEach(() => { Object.assign(ENV, config); vi.useRealTimers(); vi.unstubAllEnvs(); vi.unstubAllGlobals(); });

describe("Web session invariants", () => {
  it("retains the persisted name and role and only touches activity", async () => {
    const token = await sdk.createSessionToken(fixture.row.openId, launchA);
    for (let n = 0; n < 2; n++) {
      await expect(sdk.authenticateRequest(req(token))).resolves.toMatchObject(fixture.row);
      expect(fixture.upsert).toHaveBeenLastCalledWith({ openId: fixture.row.openId, lastSignedIn: expect.any(Date) });
    }
  });

  it("removes the current session at logout without ending a different session", async () => {
    const current = await sdk.createSessionToken(fixture.row.openId, launchA);
    const other = await sdk.createSessionToken(fixture.row.openId, launchA);
    const res = { clearCookie: vi.fn() } as unknown as TrpcContext["res"];
    const caller = appRouter.createCaller({ req: req(current), res, user: null });
    await expect(caller.auth.logout()).resolves.toEqual({ success: true });
    expect(res.clearCookie).toHaveBeenCalledWith(COOKIE_NAME, expect.any(Object));
    await expect(sdk.authenticateRequest(req(current))).rejects.toThrow("Invalid session");
    await expect(sdk.authenticateRequest(req(other))).resolves.toMatchObject(fixture.row);
  });

  it("binds a session to one app and caps its lifetime", async () => {
    vi.useFakeTimers();
    const token = await sdk.createSessionToken(fixture.row.openId, launchA);
    expect([...fixture.sessions.values()][0]?.expiresAt.getTime()).toBeLessThanOrEqual(Date.now() + SESSION_TTL_MS);
    ENV.appId = "other-app";
    await expect(sdk.authenticateRequest(req(token))).rejects.toThrow("Invalid session");
    ENV.appId = "fixture-app";
    vi.setSystemTime(Date.now() + SESSION_TTL_MS + 1);
    await expect(sdk.authenticateRequest(req(token))).rejects.toThrow("Invalid session");
  });

  it("refuses blank or short keys and empty app IDs", () => {
    for (const cookieSecret of ["", " ".repeat(40), "short-key"]) {
      expect(() => requireWebSigningKey({ ...ENV, cookieSecret })).toThrow("JWT_SECRET");
    }
    expect(() => requireWebSigningKey({ ...ENV, appId: "" })).toThrow("CAPITALGUARD_WEB_APP_ID");
  });
});


it("rejects a previous unbound session without touching identity or modifying its stored session", async () => {
  const id = randomUUID();
  const expiry = new Date(Date.now() + 60_000);
  fixture.sessions.set(id, { openId: fixture.row.openId, appId: ENV.appId, expiresAt: expiry });
  const unbound = await new SignJWT({}).setProtectedHeader({ alg:"HS256", typ:"JWT" }).setSubject(fixture.row.openId)
    .setIssuer(ENV.appId).setAudience(ENV.appId).setJti(id).setIssuedAt().setExpirationTime(expiry.getTime() / 1000).sign(requireWebSigningKey());
  await expect(sdk.authenticateRequest(req(unbound))).rejects.toThrow("Invalid session");
  expect(fixture.sessions.has(id)).toBe(true);
  expect(fixture.upsert).not.toHaveBeenCalled();
});

it("binds private procedure reads to the currently launched owner or analyst in one browser session", async () => {
  const owner = await sdk.createSessionToken(fixture.row.openId, launchA);
  const analyst = await sdk.createSessionToken(fixture.analyst.openId, launchB);
  vi.stubEnv("CAPITALGUARD_CORE_BASE_URL", "https://core.fixture.invalid");
  vi.stubEnv("CAPITALGUARD_CORE_API_KEY", "isolated-test-key");
  const core = vi.fn(async (input: string) => {
    const id = /trader\/(\d+)/.exec(input)?.[1];
    return Response.json({ ok: true, schema_version:"fixture-v1", items: [{ public_ref: `Fixture-account-${id}` }], user: { telegram_id: Number(id) } });
  });
  vi.stubGlobal("fetch", core);
  const getCaller = async (cookie: string, proof: string | null) => appRouter.createCaller(await createContext({
    req: req(cookie, proof), res: { setHeader: vi.fn() } as unknown as TrpcContext["res"],
  }));
  const first = await getCaller(owner, launchA);
  expect((await first.capitalguard.core.traderSnapshot()).user.telegram_id).toBe(1234);
  expect((await first.capitalguard.recommendations()).items[0].public_ref).toBe("Fixture-account-1234");
  core.mockClear();
  for (const proof of [null, launchB]) {
    const denied = await getCaller(owner, proof);
    await expect(denied.capitalguard.core.traderSnapshot()).rejects.toMatchObject({ code:"UNAUTHORIZED" });
    await expect(denied.capitalguard.recommendations()).rejects.toMatchObject({ code:"UNAUTHORIZED" });
  }
  expect(core).not.toHaveBeenCalled();
  const second = await getCaller(analyst, launchB);
  expect((await second.capitalguard.core.traderSnapshot()).user.telegram_id).toBe(2002);
  expect((await second.capitalguard.recommendations()).items[0].public_ref).toBe("Fixture-account-2002");
  expect(core.mock.calls.every(([url]) => url.includes("/2002"))).toBe(true);
});

it("lets only the matched authorized account reach the existing channel list and confirmation transport", async () => {
  const owner = await sdk.createSessionToken(fixture.row.openId, launchA);
  const analyst = await sdk.createSessionToken(fixture.analyst.openId, launchB);
  const launchC = "fixture-no-authority";
  const inactive = await sdk.createSessionToken(fixture.inactive.openId, launchC);
  vi.stubEnv("CAPITALGUARD_CORE_BASE_URL", "https://core.fixture.invalid");
  vi.stubEnv("CAPITALGUARD_CORE_API_KEY", "isolated-test-key");
  const core = vi.fn(async (input: string, init?: RequestInit) => {
    const url = new URL(input);
    if (url.pathname.endsWith("/channels")) {
      const scope = Number(url.searchParams.get("actor_telegram_id"));
      return Response.json({ ok:true, items:[{id:-scope, title:`Fixture ${scope}`}] });
    }
    expect(url.pathname.endsWith("/confirm")).toBe(true);
    const payload = JSON.parse(String(init?.body));
    return Response.json({ ok:true, entity_type:"RECOMMENDATION", public_ref:`FIXTURE-${payload.actor_telegram_id}`,
      publication:{state:"QUEUED",queued_delivery_count:1}, replayed:false });
  });
  vi.stubGlobal("fetch", core);
  const caller = async (token: string, proof: string | null) => appRouter.createCaller(await createContext({
    req:req(token, proof), res:{setHeader:vi.fn()} as unknown as TrpcContext["res"],
  }));
  const input = { asset:"BTCUSDT", side:"LONG" as const, market:"Futures", orderType:"LIMIT" as const,
    entry:100, stopLoss:90, targetsRaw:"110@100", channelIds:[-2002], previewToken:"fixture-preview-never-executed" };
  for (const [token, proof] of [[owner, launchB], [owner, null], [inactive, launchC]] as const) {
    const denied = await caller(token, proof);
    await expect(denied.capitalguard.analyst.publicationChannels()).rejects.toMatchObject({ code:"UNAUTHORIZED" });
    await expect(denied.capitalguard.analyst.confirmRecommendation(input)).rejects.toMatchObject({ code:"UNAUTHORIZED" });
  }
  expect(core).not.toHaveBeenCalled();
  for (const [token, proof, actor] of [[owner, launchA, 1234], [analyst, launchB, 2002]] as const) {
    const allowed = await caller(token, proof);
    expect(await allowed.capitalguard.analyst.publicationChannels()).toEqual([{ id:-actor, title:`Fixture ${actor}` }]);
    const response = await allowed.capitalguard.analyst.confirmRecommendation({ ...input, channelIds:[-actor] });
    expect(response.public_ref).toBe(`FIXTURE-${actor}`);
    expect(JSON.parse(String(core.mock.calls.at(-1)?.[1]?.body))).toMatchObject({ actor_telegram_id:actor, channel_ids:[-actor] });
  }
});

it("clears an unmatched browser cookie without revoking another bound session or reading its profile", async () => {
  const token = await sdk.createSessionToken(fixture.row.openId, launchA);
  const res = { clearCookie: vi.fn(), setHeader: vi.fn() } as unknown as TrpcContext["res"];
  for (const proof of [launchB, null]) {
    const caller = appRouter.createCaller(await createContext({ req: req(token, proof), res }));
    expect(await caller.auth.me()).toBeNull();
    expect(await caller.auth.logout()).toEqual({ success:true });
  }
  expect(res.clearCookie).toHaveBeenCalledTimes(2);
  expect(fixture.sessions.size).toBe(1);
  expect(fixture.upsert).not.toHaveBeenCalled();
  await expect(sdk.authenticateRequest(req(token, launchA))).resolves.toMatchObject(fixture.row);
});
