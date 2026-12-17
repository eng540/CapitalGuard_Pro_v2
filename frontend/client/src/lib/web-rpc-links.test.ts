import { createTRPCClient } from "@trpc/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AppRouter } from "../../../server/routers";
import { webRpcLinks } from "./web-rpc-links";

afterEach(() => vi.unstubAllGlobals());

describe("Web client transport", () => {
  it("keeps standalone intake separate while ordinary mutations still batch with cookies included", async () => {
    const mockFetch = vi.fn(async (_url: string, _init?: RequestInit) =>
      Response.json({ result: { data: { json: { fixture: true } } } }));
    vi.stubGlobal("fetch", mockFetch);
    const client = createTRPCClient<AppRouter>({ links: webRpcLinks("https://fixture.example/api/trpc") });
    await Promise.all([
      client.capitalguard.historicalIntake.mutate({
        idempotencyKey: "1a000000-0000-4000-8000-000000000001",
        sourceKind: "MANUAL_ADMIN_IMPORT", inputMode: "PASTE", items: [{ rawText: "Fixture intake" }],
      }),
      client.capitalguard.trader.cancelPendingUserTrade.mutate({ publicRef: "T-001", idempotencyKey: "1a000000-0000-4000-8000-000000000002" }),
      client.auth.logout.mutate(),
    ]);
    expect(mockFetch).toHaveBeenCalledTimes(2);
    const [intake, ordinary] = mockFetch.mock.calls;
    expect(intake[0]).toBe("https://fixture.example/api/trpc/capitalguard.historicalIntake");
    expect(ordinary[0]).toBe("https://fixture.example/api/trpc/capitalguard.trader.cancelPendingUserTrade,auth.logout?batch=1");
    expect(mockFetch.mock.calls.every(([, init]) => init?.credentials === "include")).toBe(true);
  });
});
