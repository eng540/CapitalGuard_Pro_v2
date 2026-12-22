import { once } from "node:events";
import { createServer } from "node:http";
import type { AddressInfo } from "node:net";
import { afterAll, describe, expect, it } from "vitest";

const previousKey = process.env.JWT_SECRET;
process.env.JWT_SECRET = "fixture-signing-key-not-used-outside-tests";
const previousVercel = process.env.VERCEL;
process.env.VERCEL = "1";
const modulePromise = import("./_core/index");

afterAll(() => {
  if (previousKey === undefined) delete process.env.JWT_SECRET;
  else process.env.JWT_SECRET = previousKey;
  if (previousVercel === undefined) delete process.env.VERCEL;
  else process.env.VERCEL = previousVercel;
});

describe("Web healthcheck", () => {
  it("returns a public liveness response without requiring an authenticated session", async () => {
    const { createCapitalGuardApp } = await modulePromise;
    const server = createServer(createCapitalGuardApp());
    server.listen(0, "127.0.0.1");
    await once(server, "listening");

    try {
      process.env.RAILWAY_GIT_COMMIT_SHA = "a".repeat(40);
      const { port } = server.address() as AddressInfo;
      const response = await fetch(`http://127.0.0.1:${port}/health`);
      await expect(response.json()).resolves.toEqual({
        status: "ok",
        service: "capitalguard-web",
        build_commit: "a".repeat(40),
        build_commit_state: "declared",
      });
      expect(response.status).toBe(200);
    } finally {
      delete process.env.RAILWAY_GIT_COMMIT_SHA;
      server.close();
      await once(server, "close");
    }
  });
});
