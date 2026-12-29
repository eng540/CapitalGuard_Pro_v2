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

it("does not hold the composer quote behind unrelated boot reads", async () => {
  const calls: string[] = [];
  let finish: (result: Response) => void = () => {};
  const blocked = new Promise<Response>(resolve => { finish = resolve; });
  const envelope = { result: { data: { json: { ok: true } } } };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const pathname = new URL(String(input), "https://test.invalid").pathname;
    calls.push(pathname);
    if (pathname.includes("capitalguard.analyst.dashboard")) return blocked;
    return Response.json(envelope);
  }));
  const client = createTRPCClient<AppRouter>({ links: webRpcLinks() });
  const slow = client.capitalguard.analyst.dashboard.query().catch(() => {});
  const market = client.capitalguard.core.price.query({ symbol: "BTCUSDT", market: "Futures" },
    { context: { authorMarketQuote: true } }).catch(() => {});
  try {
    await vi.waitFor(() => expect(calls).toContain("/api/trpc/capitalguard.core.price"), { timeout: 300 });
    expect(await market).toEqual({ ok: true });
  } finally {
    finish(Response.json([envelope]));
    await Promise.all([slow, market]);
  }
});

it("sends only the current launch hash to the application's own RPC origin", async () => {
  const { createHash, webcrypto } = await import("node:crypto");
  const { TELEGRAM_LAUNCH_HEADER } = await import("@shared/telegram-launch");
  const launch = "fixture-current-launch-not-a-real-telegram-proof";
  const windowFixture = { location: new URL("https://same.fixture/app"), Telegram: { WebApp: { initData: launch } }, crypto: webcrypto };
  vi.stubGlobal("window", windowFixture);
  const network = vi.fn(async () => Response.json([{ result: { data: { json: { ok: true } } } }]));
  vi.stubGlobal("fetch", network);
  const local = createTRPCClient<AppRouter>({ links: webRpcLinks() });
  const other = createTRPCClient<AppRouter>({ links: webRpcLinks("https://other.fixture/api/trpc") });
  await local.auth.me.query();
  await other.auth.me.query();
  windowFixture.Telegram.WebApp.initData = "";
  await local.auth.me.query();
  const headers = network.mock.calls.map(args => (args as unknown as [string, RequestInit])[1].headers as Headers);
  expect(headers[0].get(TELEGRAM_LAUNCH_HEADER)).toBe(createHash("sha256").update(launch).digest("hex"));
  expect(headers[0].get(TELEGRAM_LAUNCH_HEADER)).not.toBe(launch);
  expect(headers[1].get(TELEGRAM_LAUNCH_HEADER)).toBeNull();
  expect(headers[2].get(TELEGRAM_LAUNCH_HEADER)).toBeNull();
});

it("runs analyst creation preview standalone, never behind a batch sibling", async () => {
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    calls.push(new URL(String(input), "https://test.invalid").pathname);
    return Response.json({ result: { data: { json: { ok: true } } } });
  }));
  const client = createTRPCClient<AppRouter>({ links: webRpcLinks() });
  await Promise.all([
    client.capitalguard.analyst.previewRecommendation.mutate({
      asset: "BTCUSDT", side: "LONG", market: "Futures", orderType: "MARKET",
      entry: 0, stopLoss: 90000, targetsRaw: "110000@100", notes: "",
      marketSlippagePct: "0.10", channelIds: [1],
    } as never).catch(() => {}),
    client.auth.me.query().catch(() => {}),
  ]);
  expect(calls).toContain("/api/trpc/capitalguard.analyst.previewRecommendation");
  expect(calls.some(path => path.includes(","))).toBe(false);
});

it("aborts a hung analyst creation request at the named timeout", async () => {
  vi.useFakeTimers();
  try {
    vi.stubGlobal("fetch", vi.fn((_input: RequestInfo | URL, init?: RequestInit) =>
      new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => reject(init.signal?.reason));
      })));
    const client = createTRPCClient<AppRouter>({ links: webRpcLinks() });
    const pending = client.capitalguard.analyst.confirmRecommendation.mutate({
      asset: "BTCUSDT", side: "LONG", market: "Futures", orderType: "LIMIT",
      entry: 100, stopLoss: 90, targetsRaw: "110@100", notes: "",
      channelIds: [1], previewToken: "fixture-token",
    } as never);
    const assertion = expect(pending).rejects.toThrow(/ANALYST_CREATION_TIMEOUT/);
    await vi.advanceTimersByTimeAsync(20_000);
    await assertion;
  } finally {
    vi.useRealTimers();
  }
});
