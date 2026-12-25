import { describe, expect, it, vi } from "vitest";
import { coreCloseUserTrade, coreConfirmAnalystRecommendation, coreCorrectHistoricalItem, coreCreateHistoricalIntake, coreGetAnalystAssets, coreGetAnalystRecommendationPublication, coreGetAnalysts, coreGetHistoricalTrustReadiness, coreGetApprovedSignalDiscovery, coreGetSignalDiscovery, coreGetOperationsFeed, coreGetPrice, coreGetR5Readiness, coreGetTraderHistorical, coreGetTraderReadModel, coreGetTraderRecommendationDetail, coreGetTraderRecommendations, coreMoveUserTradeStopToBreakeven, corePartialCloseUserTrade, corePreviewAnalystRecommendation, coreReadOnlyFetch, coreReplayReviewedBatchFromBinance, coreReviewHistoricalBatch, coreUpdatePendingUserTradeEntry, coreVerifyTelegramInitData, getCoreConfig, HISTORICAL_INTAKE_KEY_REQUIRED, probeCoreHealth } from "./core-adapter";

describe("CapitalGuard Core adapter", () => {
  it("opts in to saved link evidence on the existing actor-owned publication GET only", async () => {
    const response = {ok:true, public_ref:"REC-42", publication:{link_evidence:{matched:[],conflicting_channel_ids:[]}}};
    const mock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json(response));
    const env = {CAPITALGUARD_CORE_BASE_URL:"https://core.example",CAPITALGUARD_CORE_API_KEY:"fixture-only"};
    await coreGetAnalystRecommendationPublication(71, "REC-42", mock as typeof fetch, env);
    await coreGetAnalystRecommendationPublication(71, "REC-42", mock as typeof fetch, env, true);
    await coreGetAnalystRecommendationPublication(71, "REC-42", mock as typeof fetch, env, true, true);
    expect(mock.mock.calls.map(([url]) => new URL(url).searchParams.toString())).toEqual([
      "actor_telegram_id=71", "actor_telegram_id=71&include_link_evidence=true",
      "actor_telegram_id=71&include_link_evidence=true&include_post_audit=true",
    ]);
    for (const [url, init] of mock.mock.calls) {
      expect(new URL(url).pathname).toBe("/api/webapp/recommendations/REC-42/publication");
      expect(init?.method ?? "GET").toBe("GET");
      expect(init?.body).toBeUndefined();
    }
  });

  it("only carries the typed recorded outcome on the exact owned trade detail", async () => {
    const env = {CAPITALGUARD_CORE_BASE_URL:"https://core.example",CAPITALGUARD_CORE_API_KEY:"fixture-only"};
    const returned = {
      closed:{value:"0.0000",basis:"WEIGHTED_EXITS",coverage:"WEIGHTED_COMPLETE",reason:null, raw_text:"ignore me"},
      partial_exit:{share_pct:"22",value:"15",time:"2026-12-18T12:00:00Z",event_id:250},
      target_exits:[{target_number:1,share_pct:"42",time:"2026-12-18T12:00:00Z",event_id:251}],
    };
    const reply = (public_ref: string, recorded_result: unknown, entity_type = "USER_TRADE") =>
      vi.fn(async () => Response.json({ok:true,schema_version:"fixture",item:{entity_type,public_ref,recorded_result}}));
    const good = await coreGetTraderRecommendationDetail(71,"TR-11",reply("TR-11",returned) as typeof fetch,env);
    expect(good.item.recorded_result).toEqual({closed:{value:"0.0000",basis:"WEIGHTED_EXITS",coverage:"WEIGHTED_COMPLETE",reason:null},
      partial_exit:{share_pct:"22",value:"15",time:"2026-12-18T12:00:00Z"}, target_exits:[{target_number:1,share_pct:"42",time:"2026-12-18T12:00:00Z"}]});
    const invalid = await coreGetTraderRecommendationDetail(71,"TR-11",reply("TR-11",{...returned,
      closed:{...returned.closed,basis:"LEGACY_LAST_EXIT"},partial_exit:{...returned.partial_exit,share_pct:"120"},
      target_exits:[returned.target_exits[0],returned.target_exits[0]],
    }) as typeof fetch,env);
    expect(invalid.item.recorded_result).toEqual({closed:null,partial_exit:null,target_exits:[]});
    for (const req of [reply("TR-12",returned),reply("TR-11",returned,"RECOMMENDATION")])
      expect((await coreGetTraderRecommendationDetail(71,"TR-11",req as typeof fetch,env)).item.recorded_result).toBeUndefined();
  });

  it("rejects a missing or insecure Core configuration", () => {
    expect(() => getCoreConfig({})).toThrow("CAPITALGUARD_CORE_NOT_CONFIGURED");
    expect(() => getCoreConfig({ CAPITALGUARD_CORE_BASE_URL: "http://core.local", CAPITALGUARD_CORE_API_KEY: "safe-key" })).toThrow("CAPITALGUARD_CORE_URL_MUST_USE_HTTPS");
  });

  it("validates the configured Core service through a lightweight authenticated health request", async () => {
    let authorization = "";
    const fakeFetch = async (_input: string | URL | Request, init?: RequestInit) => {
      authorization = String((init?.headers as Record<string, string>).Authorization);
      return new Response(JSON.stringify({ status: "ok" }), { status: 200 });
    };
    const health = await probeCoreHealth(fakeFetch as typeof fetch, {
      CAPITALGUARD_CORE_BASE_URL: "https://core.example",
      CAPITALGUARD_CORE_API_KEY: "private-service-key",
    });
    expect(health.status).toBe("ok");
    expect(health.baseUrl).toBe("https://core.example");
    expect(authorization).toBe("Bearer private-service-key");
  });

  it("forwards a supplied intake key unchanged and refuses keyless calls before Core", async () => {
    const requests: Array<{url: string; body: Record<string, unknown>}> = [];
    const fakeFetch = async (url: string | URL | Request, init?: RequestInit) => {
      requests.push({ url: String(url), body: JSON.parse(String(init?.body)) });
      return new Response(JSON.stringify({ ok: true, batch: { id: 7, items: [] } }), { status: 200 });
    };
    const input = { actorTelegramId: 123456, sourceKind: "MANUAL_ADMIN_IMPORT" as const,
      inputMode: "PASTE" as const, items: [{ rawText: "fixture" }] };
    const env = { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "fixture-service-key" };
    const key = "1a000000-0000-4000-8000-000000000001";
    await coreCreateHistoricalIntake({ ...input, idempotencyKey: key }, fakeFetch as typeof fetch, env);
    await expect(coreCreateHistoricalIntake({ ...input, idempotencyKey: "" }, fakeFetch as typeof fetch, env)).rejects.toThrow(HISTORICAL_INTAKE_KEY_REQUIRED);
    expect(requests).toHaveLength(1);
    expect(requests[0].url).toBe("https://core.example/api/webapp/historical/intake");
    expect(requests[0].body).toMatchObject({ actor_telegram_id: 123456, idempotency_key: key });
  });

  it("proxies a historical correction only to the Core command boundary", async () => {
    let requestUrl = "";
    let requestBody = "";
    const fakeFetch = async (input: string | URL | Request, init?: RequestInit) => {
      requestUrl = String(input);
      requestBody = String(init?.body ?? "");
      return new Response(JSON.stringify({ ok: true, batch: { id: 7, items: [] } }), { status: 200 });
    };
    await coreCorrectHistoricalItem({ actorTelegramId: 123456, batchId: 7, itemId: 9, fields: { asset: "BTCUSDT", entry: 100, stop_loss: 90, targets: [{ price: 110 }] }, idempotencyKey: "correction-key-123456" }, fakeFetch as typeof fetch, { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key" });
    expect(requestUrl).toBe("https://core.example/api/webapp/historical/intake/7/items/9/correction");
    expect(JSON.parse(requestBody)).toMatchObject({ actor_telegram_id: 123456, item_id: 9, fields: { asset: "BTCUSDT", entry: 100, stop_loss: 90 } });
  });

  it("proxies only a documented read request and keeps the service key server-side", async () => {
    let requestUrl = "";
    let authorization = "";
    const fakeFetch = async (input: string | URL | Request, init?: RequestInit) => {
      requestUrl = String(input);
      authorization = String((init?.headers as Record<string, string>).Authorization);
      return new Response(JSON.stringify({ symbol: "BTCUSDT", price: 70000 }), { status: 200 });
    };
    const payload = await coreGetPrice("BTCUSDT", fakeFetch as typeof fetch, { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key" });
    expect(requestUrl).toBe("https://core.example/api/webapp/price?symbol=BTCUSDT");
    expect(authorization).toBe("Bearer private-service-key");
    expect(payload).toMatchObject({ symbol: "BTCUSDT" });
  });

  it("uses the existing price URL with an explicit market for the analyst workspace", async () => {
    let requestUrl = "";
    const fakeFetch = async (input: string | URL | Request) => {
      requestUrl = String(input);
      return new Response(JSON.stringify({ status: "display_only", price: null, display_price: 104 }), { status: 200 });
    };
    const env = { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "synthetic-service-key" };
    const result = await coreGetPrice("BTCUSDT", fakeFetch as typeof fetch, env, "Spot");
    expect(requestUrl).toBe("https://core.example/api/webapp/price?symbol=BTCUSDT&market=Spot&quote_scope=venue");
    expect(result).toMatchObject({ status: "display_only", price: null });
  });

  it("carries the reviewed price to the existing confirm path and preserves the re-preview code", async () => {
    const calls: {url: string; body: Record<string, unknown>}[] = [];
    const fakeFetch = async (input: string | URL | Request, init?: RequestInit) => {
      calls.push({ url: String(input), body: JSON.parse(String(init?.body)) });
      return new Response(JSON.stringify({ ok: false, error: { code: "MARKET_REVIEW_CHANGED" } }), { status: 200 });
    };
    const env = { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "synthetic-service-key" };
    await expect(coreConfirmAnalystRecommendation({ actorTelegramId: 45, asset: "BTCUSDT", market: "Spot", side: "LONG",
      orderType: "MARKET", entry: 0, stopLoss: 90, targetsRaw: "120@100", channelIds: [], reviewedMarketEntry: "100.001",
      idempotencyKey: "market-fixture-confirm" }, fakeFetch as typeof fetch, env)).rejects.toMatchObject({ reason: "MARKET_REVIEW_CHANGED", message: "The venue quote or reviewed terms no longer qualify. Recheck the terms and request a new preview." });
    expect(calls[0].url).toBe("https://core.example/api/webapp/recommendations/confirm");
    expect(calls[0].body).toMatchObject({ entry: 0, reviewed_market_entry: "100.001", targets_raw: "120@100" });
  });

  it("keeps a normal 5,000-item intake but does not send an oversized aggregate to Core", async () => {
    const calls = vi.fn(async (_url: unknown, _init: unknown) => Response.json({ ok: true, batch: { items: [] } }));
    const env = { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "fixture-service-key" };
    const input = {
      actorTelegramId: 43, sourceKind: "TELEGRAM_EXPORT" as const, inputMode: "TELEGRAM_EXPORT" as const,
      isPartial: false, idempotencyKey: "historical-size-fixture", items: Array.from({ length: 5000 }, (_, index) => ({
        itemKey: `row-${index}`, rawText: "Fixture text", sourceMessageId: index + 1,
      })),
    };
    await expect(coreCreateHistoricalIntake(input, calls as typeof fetch, env)).resolves.toMatchObject({ batch: { items: [] } });
    const options = calls.mock.calls[0]?.[1] as RequestInit;
    expect(JSON.parse(String(options.body)).items).toHaveLength(5000);
    const large = { ...input, items: Array.from({length: 100}, () => ({ rawText: "x".repeat(50_000) })) };
    await expect(coreCreateHistoricalIntake(large, calls as typeof fetch, env)).rejects.toThrow("حجم الدفعة");
    expect(calls).toHaveBeenCalledTimes(1);
  });

  it("returns stable timeout and unavailable errors for Core read calls", async () => {
    const env = { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key", CAPITALGUARD_CORE_TIMEOUT_MS: "100" };
    const hangingFetch = async (_input: string | URL | Request, init?: RequestInit) => {
      if (init?.signal?.aborted) throw new Error("aborted");
      return new Promise<Response>(() => undefined);
    };
    const unavailableFetch = async () => { throw new Error("socket closed"); };
    const cancelled = new AbortController();
    cancelled.abort();

    await expect(coreReadOnlyFetch("/api/webapp/price?symbol=BTCUSDT", { signal: cancelled.signal }, hangingFetch as typeof fetch, env)).rejects.toThrow("CAPITALGUARD_CORE_CANCELLED");
    await expect(coreReadOnlyFetch("/api/webapp/price?symbol=BTCUSDT", {}, unavailableFetch as typeof fetch, env)).rejects.toThrow("CAPITALGUARD_CORE_UNAVAILABLE");
  });

  it("accepts Telegram data only when the Core verifier confirms it", async () => {
    const rejectedFetch = async () => new Response(JSON.stringify({ ok: false, error: "invalid initData" }), { status: 200 });
    await expect(coreVerifyTelegramInitData("auth_date=1&user=%7B%7D", rejectedFetch as typeof fetch, {
      CAPITALGUARD_CORE_BASE_URL: "https://core.example",
      CAPITALGUARD_CORE_API_KEY: "private-service-key",
    })).rejects.toThrow("CAPITALGUARD_TMA_VERIFY_CONTRACT_INVALID");

    // An invalid upstream identity is a contract failure, never a user denial.
    const invalidIdentityFetch = async () => new Response(JSON.stringify({ ok: true }), { status: 200 });
    await expect(coreVerifyTelegramInitData("auth_date=1&user=%7B%7D", invalidIdentityFetch as typeof fetch, {
      CAPITALGUARD_CORE_BASE_URL: "https://core.example",
      CAPITALGUARD_CORE_API_KEY: "private-service-key",
    })).rejects.toThrow("CAPITALGUARD_TMA_VERIFY_CONTRACT_INVALID");

    let requestUrl = "";
    let requestBody = "";
    const acceptedFetch = async (input: string | URL | Request, init?: RequestInit) => {
      requestUrl = String(input);
      requestBody = String(init?.body);
      return new Response(JSON.stringify({ ok: true, telegram_id: 123456 }), { status: 200 });
    };
    await expect(coreVerifyTelegramInitData("auth_date=1&user=%7B%7D", acceptedFetch as typeof fetch, {
      CAPITALGUARD_CORE_BASE_URL: "https://core.example",
      CAPITALGUARD_CORE_API_KEY: "private-service-key",
    })).resolves.toMatchObject({ ok: true, telegram_id: 123456 });
    expect(requestUrl).toBe("https://core.example/api/webapp/telegram/verify");
    expect(JSON.parse(requestBody)).toEqual({ init_data: "auth_date=1&user=%7B%7D" });
  });

  it("maps only the Core verifier's own auth denials to a fixed rejection code", async () => {
    const env = { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key" };
    const deniedFetch = async () => new Response(JSON.stringify({ detail: "Authentication Failed" }), { status: 403 });
    const invalidIdentityFetch = async () => new Response(JSON.stringify({ detail: "Telegram identity is invalid" }), { status: 403 });
    const rejectedServiceKeyFetch = async () => new Response(JSON.stringify({ detail: "Core service authorization rejected" }), { status: 403 });
    const outageFetch = async () => new Response(JSON.stringify({ detail: "Internal Server Error" }), { status: 500 });

    await expect(coreVerifyTelegramInitData("auth_date=1&user=%7B%7D", deniedFetch as typeof fetch, env)).rejects.toThrow("CAPITALGUARD_TMA_AUTH_DENIED");
    await expect(coreVerifyTelegramInitData("auth_date=1&user=%7B%7D", invalidIdentityFetch as typeof fetch, env)).rejects.toThrow("CAPITALGUARD_TMA_AUTH_DENIED");
    // A rejected service key or an upstream outage is never an auth rejection.
    await expect(coreVerifyTelegramInitData("auth_date=1&user=%7B%7D", rejectedServiceKeyFetch as typeof fetch, env)).rejects.toThrow("CAPITALGUARD_CORE_API_403:Core service authorization rejected");
    await expect(coreVerifyTelegramInitData("auth_date=1&user=%7B%7D", outageFetch as typeof fetch, env)).rejects.toThrow("CAPITALGUARD_CORE_API_500:Internal Server Error");
  });

  it("requests a trader read model only through the server-side Core adapter", async () => {
    let requestUrl = "";
    let authorization = "";
    const fakeFetch = async (input: string | URL | Request, init?: RequestInit) => {
      requestUrl = String(input);
      authorization = String((init?.headers as Record<string, string>).Authorization);
      return new Response(JSON.stringify({
        ok: true,
        schema_version: "2026-08-20.1",
        as_of: "2026-08-20T00:00:00Z",
        user: { telegram_id: 123456, role: "TRADER" },
        portfolio: { open_position_count: 0, positions: [] },
        performance: {},
        funnel: {},
      }), { status: 200 });
    };
    const result = await coreGetTraderReadModel(123456, fakeFetch as typeof fetch, {
      CAPITALGUARD_CORE_BASE_URL: "https://core.example",
      CAPITALGUARD_CORE_API_KEY: "private-service-key",
    });
    expect(requestUrl).toBe("https://core.example/api/webapp/read-models/trader/123456");
    expect(authorization).toBe("Bearer private-service-key");
    expect(result.portfolio.open_position_count).toBe(0);
    await expect(coreGetTraderReadModel(0, fakeFetch as typeof fetch)).rejects.toThrow("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  });

  it("sends owner review commands server-to-server with an idempotency key", async () => {
    let requestUrl = "";
    let requestBody = "";
    const fakeFetch = async (input: string | URL | Request, init?: RequestInit) => {
      requestUrl = String(input);
      requestBody = String(init?.body);
      return new Response(JSON.stringify({ ok: true, batch_id: 9, status: "VALIDATED" }), { status: 200 });
    };
    await coreReviewHistoricalBatch({ actorTelegramId: 123456, batchId: 9, approved: true, note: "Evidence reviewed", idempotencyKey: "command-key-123456" }, fakeFetch as typeof fetch, {
      CAPITALGUARD_CORE_BASE_URL: "https://core.example",
      CAPITALGUARD_CORE_API_KEY: "private-service-key",
    });
    expect(requestUrl).toBe("https://core.example/api/webapp/owner/review-batches");
    expect(JSON.parse(requestBody)).toMatchObject({ actor_telegram_id: 123456, batch_id: 9, approved: true, idempotency_key: "command-key-123456" });
  });

  it("runs reviewed batch Binance replay only through the server-side owner adapter", async () => {
    let requestUrl = "";
    let requestBody = "";
    const fakeFetch = async (input: string | URL | Request, init?: RequestInit) => {
      requestUrl = String(input);
      requestBody = String(init?.body);
      return new Response(JSON.stringify({ ok: true, batch_id: 9, signal_ids: [31], event_count: 3, window: "SOURCE_TIMESTAMP_MINUS_24H", replayed: true, commercial_enabled: false }), { status: 200 });
    };
    const result = await coreReplayReviewedBatchFromBinance({ actorTelegramId: 123456, batchId: 9, idempotencyKey: "binance-batch-replay-key-0001" }, fakeFetch as typeof fetch, { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key" });
    expect(requestUrl).toBe("https://core.example/api/webapp/owner/review-batches/9/replay-binance");
    expect(JSON.parse(requestBody)).toEqual({ actor_telegram_id: 123456, batch_id: 9, idempotency_key: "binance-batch-replay-key-0001" });
    expect(result).toMatchObject({ batch_id: 9, signal_ids: [31], event_count: 3, replayed: true, commercial_enabled: false });
  });

  it("sends analyst preview and confirmation only through the authenticated Core adapter", async () => {
    const calls: Array<{ url: string; body: Record<string, unknown>; authorization: string }> = [];
    const fakeFetch = async (input: string | URL | Request, init?: RequestInit) => {
      const url = String(input);
      calls.push({ url, body: JSON.parse(String(init?.body)), authorization: String((init?.headers as Record<string, string>).Authorization) });
      const payload = url.endsWith("/preview")
        ? { ok: true, preview_token: "issued-preview", attempt_ref: `preview-v1-${"a".repeat(64)}`, preview: { schema_version: 1, mode: "PREVIEW", asset: "BTCUSDT", side: "LONG", market: "Futures", order_type: "LIMIT", entry: "100", stop_loss: "95", targets: [{ price: "110", close_percent: 100 }], live_price: null, publication: { state: "NOT_QUEUED", eligible_channel_count: 1 } } }
        : { ok: true, entity_type: "RECOMMENDATION", public_ref: "AN-000001/R-0001", publication: { state: "QUEUED", queued_delivery_count: 1 }, replayed: false };
      return new Response(JSON.stringify(payload), { status: 200 });
    };
    const env = { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key" };
    const input = { actorTelegramId: 123456, asset: "BTCUSDT", side: "LONG" as const, market: "Futures", orderType: "LIMIT" as const, entry: 100, stopLoss: 95, targetsRaw: "110", channelIds: [-10001], validUntil: "2999-12-24T09:04:00.000Z" };
    await expect(corePreviewAnalystRecommendation(input, fakeFetch as typeof fetch, env)).resolves.toMatchObject({ mode: "PREVIEW" });
    await expect(coreConfirmAnalystRecommendation({ ...input, previewToken: "issued-preview" }, fakeFetch as typeof fetch, env)).resolves.toMatchObject({ public_ref: "AN-000001/R-0001" });
    expect(calls.map(call => call.url)).toEqual(["https://core.example/api/webapp/recommendations/preview", "https://core.example/api/webapp/recommendations/confirm"]);
    expect(calls.map(call => call.body)).toEqual([
      expect.objectContaining({ actor_telegram_id: 123456, asset: "BTCUSDT", channel_ids: [-10001], valid_until: "2999-12-24T09:04:00.000Z" }),
      expect.objectContaining({ actor_telegram_id: 123456, preview_token: "issued-preview", valid_until: "2999-12-24T09:04:00.000Z" }),
    ]);
    expect(calls.every(call => call.authorization === "Bearer private-service-key")).toBe(true);
  });

  it("carries zone and weighted entry plans to Core unchanged", async () => {
    const bodies: Array<Record<string, unknown>> = [];
    const fakeFetch = async (_input: string | URL | Request, init?: RequestInit) => {
      bodies.push(JSON.parse(String(init?.body)));
      return new Response(JSON.stringify({ ok: true, preview_token: "issued-preview", attempt_ref: `preview-v1-${"a".repeat(64)}`, preview: { schema_version: 1, mode: "PREVIEW" } }), { status: 200 });
    };
    const env = { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key" };
    const base = { actorTelegramId: 123456, asset: "ETHUSDT", side: "LONG" as const, market: "Futures", orderType: "LIMIT" as const, entry: 1495, stopLoss: 1400, targetsRaw: "1600@50 1700@50", channelIds: [-10001] };
    await corePreviewAnalystRecommendation({ ...base, entryPlan: { mode: "zone", price: "1495", priceTo: "1480" } }, fakeFetch as typeof fetch, env);
    await corePreviewAnalystRecommendation({ ...base, entryPlan: { mode: "weighted", rows: [{ price: "1495", share: "40" }, { price: "1480", share: "35" }, { price: "1460", share: "10" }] } }, fakeFetch as typeof fetch, env);
    expect(bodies[0].entry_plan).toEqual({ mode: "zone", price: "1495", price_to: "1480" });
    expect(bodies[1].entry_plan).toEqual({ mode: "weighted", rows: [{ price: "1495", share: "40" }, { price: "1480", share: "35" }, { price: "1460", share: "10" }] });
  });

  it("retrieves analyst asset suggestions from the Core catalog for the selected market", async () => {
    let requestUrl = "";
    const fakeFetch = async (input: string | URL | Request) => {
      requestUrl = String(input);
      return new Response(JSON.stringify({ ok: true, market: "Futures", items: [{ symbol: "BTCUSDT", venue: "binance", provider_symbol: "BTCUSDT", market: "Futures-USD-M" }] }), { status: 200 });
    };
    const assets = await coreGetAnalystAssets("Futures", fakeFetch as typeof fetch, { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key" });
    expect(requestUrl).toBe("https://core.example/api/webapp/recommendations/assets?market=Futures");
    expect(assets).toEqual([{ symbol: "BTCUSDT", venue: "binance", provider_symbol: "BTCUSDT", market: "Futures-USD-M" }]);
  });

  it("retrieves operations telemetry only through the server-side Core adapter", async () => {
    let requestUrl = "";
    const fakeFetch = async (input: string | URL | Request) => {
      requestUrl = String(input);
      return new Response(JSON.stringify({ ok: true, events: [], summary: { critical: 0, warning: 0, total: 0 } }), { status: 200 });
    };
    const result = await coreGetOperationsFeed(123456, fakeFetch as typeof fetch, { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key" });
    expect(requestUrl).toBe("https://core.example/api/webapp/owner/operations-feed?actor_telegram_id=123456");
    expect(result.summary.total).toBe(0);
  });

  it("retrieves the historical trust release gate only through the server-side Core adapter", async () => {
    let requestUrl = "";
    const fakeFetch = async (input: string | URL | Request) => {
      requestUrl = String(input);
      return new Response(JSON.stringify({ ok: true, status: "HOLD", reasons: ["PUBLIC_RANKING_DISABLED"], public_ranking_enabled: false, commercial_enabled: false, snapshot: { sample_size: 0, replay_coverage_percent: 0, reviewed_attributions: 0, pending_attributions: 0 } }), { status: 200 });
    };
    const result = await coreGetHistoricalTrustReadiness(123456, fakeFetch as typeof fetch, { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key" });
    expect(requestUrl).toBe("https://core.example/api/webapp/owner/historical-trust-readiness?actor_telegram_id=123456");
    expect(result).toMatchObject({ status: "HOLD", public_ranking_enabled: false, commercial_enabled: false });
  });

  it("retrieves public signal discovery with server-side filters", async () => {
    let requestUrl = "";
    const fakeFetch = async (input: string | URL | Request) => {
      requestUrl = String(input);
      return new Response(JSON.stringify({ ok: true, as_of: "2026-08-24T00:00:00Z", window_days: 30, items: [] }), { status: 200 });
    };
    const result = await coreGetSignalDiscovery({ asset: "btc", windowDays: 30, minPnlPct: 2 }, fakeFetch as typeof fetch, { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key" });
    expect(requestUrl).toBe("https://core.example/api/webapp/read-models/signals?window_days=30&asset=BTC&min_pnl_pct=2");
    expect(result.items).toEqual([]);
  });

  it("uses the explicit no-store approved signal read and rejects a legacy response without coverage", async () => {
    const env = { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "fixture-key" };
    const payload = { ok:true, as_of:"2026-12-18T00:00:00Z",window_days:30, items:[] };
    const scoped = {...payload,coverage:{scope:"UNAVAILABLE",examined_count:null,limit:200}};
    const fetcher = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify(scoped)))
      .mockResolvedValueOnce(new Response(JSON.stringify(payload)));
    expect(await coreGetApprovedSignalDiscovery({asset:"btc",windowDays:30},fetcher,env)).toEqual(scoped);
    expect(String(fetcher.mock.calls[0][0])).toBe("https://core.example/api/webapp/read-models/signals?window_days=30&approved_scope_only=true&asset=BTC");
    expect(fetcher.mock.calls[0][1]).toMatchObject({cache:"no-store"});
    await expect(coreGetApprovedSignalDiscovery({windowDays:30},fetcher,env)).rejects.toThrow("CAPITALGUARD_CORE_APPROVED_SIGNAL_DISCOVERY_INVALID");
  });

  it("keeps trader and analyst read models behind the Core service adapter", async () => {
    const urls: string[] = [];
    const fakeFetch = async (input: string | URL | Request) => {
      urls.push(String(input));
      return new Response(JSON.stringify({ ok: true, schema_version: "2026-08-21.2", as_of: "2026-08-20T00:00:00Z", items: [] }), { status: 200 });
    };
    const env = { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key" };
    await coreGetTraderRecommendations(123456, fakeFetch as typeof fetch, env);
    await coreGetTraderHistorical(123456, fakeFetch as typeof fetch, env);
    await coreGetAnalysts(123456, fakeFetch as typeof fetch, env);
    expect(urls).toEqual([
      "https://core.example/api/webapp/read-models/trader/123456/recommendations",
      "https://core.example/api/webapp/read-models/trader/123456/historical",
      "https://core.example/api/webapp/read-models/analysts?actor_telegram_id=123456",
    ]);
  });

  it("retrieves one owned recommendation only through an encoded public reference", async () => {
    let requestUrl = "";
    const fakeFetch = async (input: string | URL | Request) => {
      requestUrl = String(input);
      return new Response(JSON.stringify({ ok: true, schema_version: "2026-08-21.2", as_of: "2026-08-21T00:00:00Z", item: { id: 1, entity_type: "USER_TRADE", public_ref: "USR-000012/T-0003", display_ref: "USR-000012/T-0003", asset: "BTCUSDT", side: "LONG", market: "Futures", entry: 1, stop_loss: 1, targets: [], status: "WATCHLIST", source_type: "TRACKED_RECOMMENDATION", source: null, created_at: null, activated_at: null, closed_at: null, timeline: [] } }), { status: 200 });
    };
    const env = { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key" };
    const result = await coreGetTraderRecommendationDetail(123456, "USR-000012/T-0003", fakeFetch as typeof fetch, env);
    expect(requestUrl).toBe("https://core.example/api/webapp/read-models/trader/123456/recommendations/USR-000012%2FT-0003");
    expect(result.item.public_ref).toBe("USR-000012/T-0003");
  });

  it("closes a UserTrade only through its owned public reference and a server-side idempotency key", async () => {
    let requestUrl = "";
    let requestBody = "";
    let authorization = "";
    const fakeFetch = async (input: string | URL | Request, init?: RequestInit) => {
      requestUrl = String(input);
      requestBody = String(init?.body);
      authorization = String((init?.headers as Record<string, string>).Authorization);
      return new Response(JSON.stringify({ ok: true, entity_type: "USER_TRADE", public_ref: "USR-000012/T-0003", status: "CLOSED", close_price: 70123.45, replayed: false }), { status: 200 });
    };
    const result = await coreCloseUserTrade({ actorTelegramId: 123456, publicRef: "USR-000012/T-0003", idempotencyKey: "close-command-key-0001" }, fakeFetch as typeof fetch, {
      CAPITALGUARD_CORE_BASE_URL: "https://core.example",
      CAPITALGUARD_CORE_API_KEY: "private-service-key",
    });
    expect(requestUrl).toBe("https://core.example/api/webapp/read-models/trader/123456/recommendations/USR-000012%2FT-0003/commands/close");
    expect(JSON.parse(requestBody)).toEqual({ actor_telegram_id: 123456, idempotency_key: "close-command-key-0001" });
    expect(authorization).toBe("Bearer private-service-key");
    expect(result).toMatchObject({ public_ref: "USR-000012/T-0003", status: "CLOSED" });
  });

  it("partially closes a UserTrade through an owned public reference, percentage, and server-side idempotency key", async () => {
    let requestUrl = "";
    let requestBody = "";
    const fakeFetch = async (input: string | URL | Request, init?: RequestInit) => {
      requestUrl = String(input);
      requestBody = String(init?.body);
      return new Response(JSON.stringify({ ok: true, entity_type: "USER_TRADE", public_ref: "USR-000012/T-0003", status: "ACTIVATED", closed_percent: 25, remaining_open_size_percent: 75, partial_close_price: 70123.45, replayed: false }), { status: 200 });
    };
    const result = await corePartialCloseUserTrade({ actorTelegramId: 123456, publicRef: "USR-000012/T-0003", closePercent: 25, idempotencyKey: "partial-command-key-001" }, fakeFetch as typeof fetch, {
      CAPITALGUARD_CORE_BASE_URL: "https://core.example",
      CAPITALGUARD_CORE_API_KEY: "private-service-key",
    });
    expect(requestUrl).toBe("https://core.example/api/webapp/read-models/trader/123456/recommendations/USR-000012%2FT-0003/commands/partial-close");
    expect(JSON.parse(requestBody)).toEqual({ actor_telegram_id: 123456, close_percent: 25, idempotency_key: "partial-command-key-001" });
    expect(result).toMatchObject({ public_ref: "USR-000012/T-0003", closed_percent: 25, remaining_open_size_percent: 75 });
  });

  it("moves a UserTrade stop to breakeven through the owned reference without a browser-supplied price", async () => {
    let requestUrl = "";
    let requestBody = "";
    const fakeFetch = async (input: string | URL | Request, init?: RequestInit) => {
      requestUrl = String(input);
      requestBody = String(init?.body);
      return new Response(JSON.stringify({ ok: true, entity_type: "USER_TRADE", public_ref: "USR-000012/T-0003", status: "ACTIVATED", stop_loss: 70000, replayed: false }), { status: 200 });
    };
    const result = await coreMoveUserTradeStopToBreakeven({ actorTelegramId: 123456, publicRef: "USR-000012/T-0003", idempotencyKey: "breakeven-command-01" }, fakeFetch as typeof fetch, { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key" });
    expect(requestUrl).toBe("https://core.example/api/webapp/read-models/trader/123456/recommendations/USR-000012%2FT-0003/commands/move-stop-to-breakeven");
    expect(JSON.parse(requestBody)).toEqual({ actor_telegram_id: 123456, idempotency_key: "breakeven-command-01" });
    expect(result).toMatchObject({ public_ref: "USR-000012/T-0003", stop_loss: 70000 });
  });

  it("updates a pending UserTrade entry through the owned reference, positive entry, and idempotency key", async () => {
    let requestUrl = "";
    let requestBody = "";
    const fakeFetch = async (input: string | URL | Request, init?: RequestInit) => {
      requestUrl = String(input);
      requestBody = String(init?.body);
      return new Response(JSON.stringify({ ok: true, entity_type: "USER_TRADE", public_ref: "USR-000012/T-0003", status: "PENDING_ACTIVATION", entry: 70125, replayed: false }), { status: 200 });
    };
    const result = await coreUpdatePendingUserTradeEntry({ actorTelegramId: 123456, publicRef: "USR-000012/T-0003", entry: 70125, idempotencyKey: "entry-update-key-0001" }, fakeFetch as typeof fetch, { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key" });
    expect(requestUrl).toBe("https://core.example/api/webapp/read-models/trader/123456/recommendations/USR-000012%2FT-0003/commands/update-entry");
    expect(JSON.parse(requestBody)).toEqual({ actor_telegram_id: 123456, entry: 70125, idempotency_key: "entry-update-key-0001" });
    expect(result).toMatchObject({ public_ref: "USR-000012/T-0003", status: "PENDING_ACTIVATION", entry: 70125 });
  });

  it("reports R5 as a server-controlled noncommercial hold", async () => {
    const fakeFetch = async () => new Response(JSON.stringify({ ok: true, status: "HOLD", reasons: ["RESTORE_DRILL_DEFERRED"], commercial_enabled: false, copy_trading_enabled: false, execution_controls: { auto_trade_enabled: false, trade_live_enabled: false }, observation: { started_at: null, required_hours: 168, elapsed_hours: 0, remaining_hours: 168, complete: false }, snapshot: { outbox_backlog: 0, owner_review_backlog: 0, replay_backlog: 0 }, as_of: "2026-08-21T00:00:00Z" }), { status: 200 });
    const result = await coreGetR5Readiness(123456, fakeFetch as typeof fetch, { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key" });
    expect(result.status).toBe("HOLD");
    expect(result.commercial_enabled).toBe(false);
    expect(result.copy_trading_enabled).toBe(false);
    expect(result.execution_controls).toEqual({ auto_trade_enabled: false, trade_live_enabled: false });
    expect(result.observation).toMatchObject({ required_hours: 168, complete: false });
  });
  it("preserves a safe Core replay rejection code for the web UI", async () => {
    const rejectedFetch = async () => new Response(JSON.stringify({
      detail: { code: "HISTORICAL_REPLAY_NOT_READY", message: "Historical batch replay is not currently eligible" },
    }), { status: 409, headers: { "Content-Type": "application/json" } });
    await expect(coreReplayReviewedBatchFromBinance({ actorTelegramId: 123456, batchId: 52, idempotencyKey: "binance-batch-replay-key-0052" }, rejectedFetch as typeof fetch, {
      CAPITALGUARD_CORE_BASE_URL: "https://core.example",
      CAPITALGUARD_CORE_API_KEY: "private-service-key",
    })).rejects.toThrow("CAPITALGUARD_CORE_API_409:HISTORICAL_REPLAY_NOT_READY");
  });

  it("uses the configured timeout ceiling for slow but valid Core reads", async () => {
    const env = { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "private-service-key", CAPITALGUARD_CORE_TIMEOUT_MS: "15000" };
    const response = await coreReadOnlyFetch("/api/webapp/owner/review-batches?actor_telegram_id=123456", {}, async () => new Response(JSON.stringify({ ok: true, batches: [] }), { status: 200 }) as Response, env);
    expect(response).toEqual({ ok: true, batches: [] });
  });
});
