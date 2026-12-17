import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import express from "express";
import type { AddressInfo } from "node:net";
import type { Server } from "node:http";
import superjson from "superjson";
import { createExpressMiddleware } from "@trpc/server/adapters/express";
import { appRouter } from "./routers";
import { TELEGRAM_AUTH_SERVICE_MESSAGE } from "./telegram-auth";

const CANARY = "CANARYSECRET-initdata-fragment-0001";

const fixture = vi.hoisted(() => ({
  verify: vi.fn(),
  upsertUser: vi.fn(),
}));
vi.mock("./core-adapter", async importOriginal => ({
  ...await importOriginal<typeof import("./core-adapter")>(),
  coreVerifyTelegramInitData: fixture.verify,
}));
vi.mock("./db", async importOriginal => ({
  ...await importOriginal<typeof import("./db")>(),
  upsertUser: fixture.upsertUser,
}));

// Mirror the production server ("start": "NODE_ENV=production") so the error
// envelope is the one real clients receive: no stack traces. Hoisted so it
// applies before the tRPC modules are imported.
vi.hoisted(() => { process.env.NODE_ENV = "production"; });

let server: Server;
let url = "";

function errorOf(body: string) {
  const parsed = JSON.parse(body);
  return (parsed.error?.json ?? parsed.error) as { message?: string; data?: { code?: string; httpStatus?: number } };
}

function signed(overrides: Record<string, string> = {}) {
  return new URLSearchParams({
    user: JSON.stringify({ id: 123456, first_name: "Capital" }),
    auth_date: String(Math.floor(Date.now() / 1000) - 30),
    hash: "telegram-signature-validated-by-core",
    ...overrides,
  }).toString();
}

async function callTelegramAuth(initData: string) {
  const response = await fetch(`${url}/api/trpc/auth.telegram`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(superjson.serialize({ initData })),
  });
  return { status: response.status, body: await response.text() };
}

beforeAll(async () => {
  const app = express();
  app.use("/api/trpc", createExpressMiddleware({ router: appRouter, createContext: ({ req, res }) => ({ req, res, user: null }) }));
  await new Promise<void>(resolve => {
    server = app.listen(0, "127.0.0.1", resolve);
  });
  url = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
});
afterAll(() => server?.close());

describe("auth.telegram HTTP boundary", () => {
  it("answers a proven Core auth denial with HTTP 403, not a server error, and leaks no initData", async () => {
    fixture.verify.mockRejectedValueOnce(new Error("CAPITALGUARD_TMA_AUTH_DENIED"));
    const initData = `${signed()}&canary=${CANARY}`;
    const { status, body } = await callTelegramAuth(initData);
    expect(status).toBe(403);
    const error = errorOf(body);
    expect(error.data?.code).toBe("FORBIDDEN");
    expect(error.data?.httpStatus).toBe(403);
    expect(error.message).toBe("CAPITALGUARD_TMA_AUTH_DENIED");
    expect(body).not.toContain(CANARY);
    expect(body).not.toContain("stack");
  });

  it("answers a local freshness/format rejection with HTTP 403", async () => {
    // Core accepts the signature but the identity does not match the payload.
    fixture.verify.mockResolvedValueOnce({ telegram_id: 999 });
    const { status, body } = await callTelegramAuth(signed());
    expect(status).toBe(403);
    expect(errorOf(body).data?.code).toBe("FORBIDDEN");
    expect(errorOf(body).message).toBe("TELEGRAM_AUTH_INVALID");
  });

  it("keeps an upstream outage as a server error with fixed public copy, never an auth rejection", async () => {
    fixture.verify.mockRejectedValueOnce(new Error("CAPITALGUARD_CORE_UNAVAILABLE"));
    const { status, body } = await callTelegramAuth(signed());
    expect(status).toBe(500);
    expect(errorOf(body).data?.code).toBe("INTERNAL_SERVER_ERROR");
    expect(errorOf(body).message).toBe(TELEGRAM_AUTH_SERVICE_MESSAGE);
  });

  it("keeps a rejected Web-to-Core service key as a server error, not a user auth failure", async () => {
    fixture.verify.mockRejectedValueOnce(new Error("CAPITALGUARD_CORE_API_403:Core service authorization rejected"));
    const { status, body } = await callTelegramAuth(signed());
    expect(status).toBe(500);
    expect(errorOf(body).data?.code).toBe("INTERNAL_SERVER_ERROR");
    expect(errorOf(body).message).toBe(TELEGRAM_AUTH_SERVICE_MESSAGE);
  });

  it("treats an invalid upstream success envelope or identity as a 500 contract failure, not a user denial", async () => {
    fixture.verify.mockRejectedValueOnce(new Error("CAPITALGUARD_TMA_VERIFY_CONTRACT_INVALID"));
    const { status, body } = await callTelegramAuth(signed());
    expect(status).toBe(500);
    expect(errorOf(body).data?.code).toBe("INTERNAL_SERVER_ERROR");
    expect(errorOf(body).message).toBe(TELEGRAM_AUTH_SERVICE_MESSAGE);
  });

  it("never leaks raw upstream or internal error text in a 5xx, and logs only the bounded class", async () => {
    const log = vi.spyOn(console, "error").mockImplementation(() => undefined);
    try {
      fixture.verify.mockRejectedValueOnce(new Error("socket closed at core.internal:8080"));
      const { status, body } = await callTelegramAuth(signed());
      expect(status).toBe(500);
      expect(errorOf(body).message).toBe(TELEGRAM_AUTH_SERVICE_MESSAGE);
      expect(body).not.toContain("socket");
      expect(body).not.toContain("core.internal");
      expect(body).not.toContain("stack");
      expect(log).toHaveBeenCalledWith("Telegram auth failure (%s)", "unexpected");
      expect(log.mock.calls.flat().join(" ")).not.toContain("socket");
    } finally {
      log.mockRestore();
    }
  });

  it("keeps a persistence failure a fixed 500 without raw error text", async () => {
    fixture.verify.mockResolvedValueOnce({ telegram_id: 123456 });
    fixture.upsertUser.mockRejectedValueOnce(new Error("ETIMEDOUT db.internal:5432"));
    const { status, body } = await callTelegramAuth(signed());
    expect(status).toBe(500);
    expect(errorOf(body).message).toBe(TELEGRAM_AUTH_SERVICE_MESSAGE);
    expect(body).not.toContain("db.internal");
    expect(body).not.toContain("ETIMEDOUT");
  });

  it("keeps a downstream error a 500 even when its text equals a verifier deny code", async () => {
    fixture.verify.mockResolvedValueOnce({ telegram_id: 123456 });
    fixture.upsertUser.mockRejectedValueOnce(new Error("TELEGRAM_AUTH_INVALID"));
    const { status, body } = await callTelegramAuth(signed());
    expect(status).toBe(500);
    expect(errorOf(body).data?.code).toBe("INTERNAL_SERVER_ERROR");
    expect(errorOf(body).message).toBe(TELEGRAM_AUTH_SERVICE_MESSAGE);
  });
});
