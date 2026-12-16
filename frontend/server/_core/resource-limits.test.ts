import type { Request } from "express";
import { describe, expect, it } from "vitest";
import { clientNetworkKey, createWebResourceLimits, readBoundedBody } from "./resource-limits";

describe("per-process resource admission", () => {
  it("keeps per-identity and per-worker analysis budgets, and releases in-flight slots", () => {
    let time = 0;
    const limits = createWebResourceLimits(() => time);
    const active = limits.enter("analysis", "fixture-a");
    expect(active).toHaveProperty("release");
    expect(limits.enter("analysis", "fixture-a")).toEqual({ retryAfter: 3 });
    const others = ["b", "c", "d"].map(key => limits.enter("analysis", key));
    expect(others.every(permit => "release" in permit)).toBe(true);
    expect(limits.enter("analysis", "fixture-e")).toEqual({ retryAfter: 3 });
    for (const permit of [active, ...others]) if ("release" in permit) { permit.release(); permit.release(); }
    for (let n = 0; n < 5; n++) {
      const permit = limits.enter("analysis", "fixture-a");
      expect(permit).toHaveProperty("release");
      if ("release" in permit) permit.release();
    }
    expect(limits.enter("analysis", "fixture-a")).toEqual({ retryAfter: 60 });
    expect(limits.enter("intake", "fixture-a")).toHaveProperty("release");
    time = 60_001;
    expect(limits.enter("analysis", "fixture-a")).toHaveProperty("release");
  });

  it("has a worker-wide login budget even across distinct addresses", () => {
    const limits = createWebResourceLimits(() => 0);
    for (let n = 0; n < 120; n++) {
      const permit = limits.enter("login", `fixture-${n}`);
      expect(permit).toHaveProperty("release");
      if ("release" in permit) permit.release();
    }
    expect(limits.enter("login", "another-fixture")).toEqual({ retryAfter: 60 });
  });

  it("only uses a valid Railway edge address on the configured Railway host", () => {
    const env = { RAILWAY_ENVIRONMENT_ID: "fixture", RAILWAY_PUBLIC_DOMAIN: "web.example" };
    const req = { hostname:"web.example", headers: { "x-real-ip":"192.0.2.9", "x-forwarded-for":"192.0.2.10" }, socket: { remoteAddress: "192.0.2.11" } } as unknown as Request;
    expect(clientNetworkKey(req, {})).toBe("192.0.2.11");
    expect(clientNetworkKey(req, env)).toBe("192.0.2.9");
    expect(clientNetworkKey({ ...req, hostname:"other.example" } as Request, env)).toBe("192.0.2.11");
  });

  it("rejects an oversized upstream body without waiting for a complete response", async () => {
    let cancelled = false;
    const over = new ReadableStream<Uint8Array>({
      start(stream) { stream.enqueue(new Uint8Array(9)); },
      cancel() { cancelled = true; },
    });
    await expect(readBoundedBody(new Response(over), 8)).rejects.toThrow("UPSTREAM_BODY_LIMIT");
    expect(cancelled).toBe(true);
    await expect(readBoundedBody(new Response("normal"), 8)).resolves.toEqual(Buffer.from("normal"));
  });
});
