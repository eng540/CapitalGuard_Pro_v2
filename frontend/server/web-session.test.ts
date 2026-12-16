import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Request } from "express";
import { COOKIE_NAME } from "@shared/const";
import { appRouter } from "./routers";
import type { TrpcContext } from "./_core/context";
import { ENV, requireWebSigningKey } from "./_core/env";
import { sdk, SESSION_TTL_MS } from "./_core/sdk";

const fixture = vi.hoisted(() => ({
  row: { openId: "telegram:1234", name: "Fixture Analyst", role: "analyst" },
  upsert: vi.fn(),
  sessions: new Map<string, { openId: string; appId: string; expiresAt: Date }>(),
}));
vi.mock("./db", async importOriginal => ({
  ...await importOriginal<typeof import("./db")>(),
  upsertUser: fixture.upsert,
  async getUserByOpenId(openId: string) { return openId === fixture.row.openId ? fixture.row : undefined; },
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

const req = (token: string) => ({ headers: { cookie: `${COOKIE_NAME}=${token}` } } as Request);
const config = { ...ENV };
beforeEach(() => {
  ENV.appId = "fixture-app";
  ENV.cookieSecret = "fixture-signing-key-not-used-outside-tests";
  fixture.sessions.clear();
  fixture.upsert.mockClear();
});
afterEach(() => { Object.assign(ENV, config); vi.useRealTimers(); });

describe("Web session invariants", () => {
  it("retains the persisted name and role and only touches activity", async () => {
    const token = await sdk.createSessionToken(fixture.row.openId);
    for (let n = 0; n < 2; n++) {
      await expect(sdk.authenticateRequest(req(token))).resolves.toMatchObject(fixture.row);
      expect(fixture.upsert).toHaveBeenLastCalledWith({ openId: fixture.row.openId, lastSignedIn: expect.any(Date) });
    }
  });

  it("removes the current session at logout without ending a different session", async () => {
    const current = await sdk.createSessionToken(fixture.row.openId);
    const other = await sdk.createSessionToken(fixture.row.openId);
    const res = { clearCookie: vi.fn() } as unknown as TrpcContext["res"];
    const caller = appRouter.createCaller({ req: req(current), res, user: null });
    await expect(caller.auth.logout()).resolves.toEqual({ success: true });
    expect(res.clearCookie).toHaveBeenCalledWith(COOKIE_NAME, expect.any(Object));
    await expect(sdk.authenticateRequest(req(current))).rejects.toThrow("Invalid session");
    await expect(sdk.authenticateRequest(req(other))).resolves.toMatchObject(fixture.row);
  });

  it("binds a session to one app and caps its lifetime", async () => {
    vi.useFakeTimers();
    const token = await sdk.createSessionToken(fixture.row.openId);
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
