import { afterEach, describe, expect, it, vi } from "vitest";
import { telegramIdFromWebSession } from "./capitalguard";
import { HISTORICAL_INTAKE_KEY_REQUIRED } from "./core-adapter";
import { TELEGRAM_LAUNCH_REQUIRED } from "../shared/telegram-launch";
import { appRouter } from "./routers";
import type { TrpcContext } from "./_core/context";

process.env.CAPITALGUARD_CORE_BASE_URL = "https://core.example";
process.env.CAPITALGUARD_CORE_API_KEY = "private-service-key";

function coreContext(): TrpcContext {
  return {
    user: { id: 101, openId: "core-route-test", email: "test@example.com", name: "Core Route Test", loginMethod: "manus", role: "admin", createdAt: new Date(), updatedAt: new Date(), lastSignedIn: new Date() },
    req: { protocol: "https", headers: {} } as TrpcContext["req"],
    res: { clearCookie: () => undefined } as TrpcContext["res"],
  };
}

describe("CapitalGuard Core tRPC routes", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("proxies Core health only through the authenticated server route", async () => {
    vi.stubGlobal("fetch", async () => new Response(JSON.stringify({ status: "ok" }), { status: 200 }));
    const caller = appRouter.createCaller(coreContext());
    await expect(caller.capitalguard.core.health()).resolves.toMatchObject({ status: "ok" });
  });

  it("rejects malformed symbols before any request is sent to Core", async () => {
    const caller = appRouter.createCaller(coreContext());
    await expect(caller.capitalguard.core.price({ symbol: "BTC/USDT" })).rejects.toMatchObject({ code: "BAD_REQUEST" });
  });

  it("rejects a legacy Historical caller before Core and preserves the keyed caller identity", async () => {
    const fetch = vi.fn(async (_url: string | URL | Request, _init?: RequestInit) =>
      new Response(JSON.stringify({ ok: true, batch: { id: 7, items: [] } }), { status: 200 }));
    vi.stubGlobal("fetch", fetch);
    const context = coreContext();
    const caller = appRouter.createCaller({ ...context, user: { ...context.user!, openId: "telegram:123456" } });
    const input = { sourceKind: "MANUAL_ADMIN_IMPORT", inputMode: "PASTE", items: [{ rawText: "synthetic" }] } as const;
    // Old bundles compiled before the key was required can still make this call over the wire.
    const legacy = caller.capitalguard.historicalIntake as (payload: unknown) => Promise<unknown>;
    await expect(legacy(input)).rejects.toMatchObject({ code: "BAD_REQUEST" });
    await expect(legacy(input)).rejects.toThrow(HISTORICAL_INTAKE_KEY_REQUIRED);
    expect(fetch).not.toHaveBeenCalled();
    const key = "1a000000-0000-4000-8000-000000000001";
    await expect(caller.capitalguard.historicalIntake({ ...input, items: [...input.items], idempotencyKey: key })).resolves.toMatchObject({ batch: { id: 7 } });
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(String(fetch.mock.calls[0][0])).toBe("https://core.example/api/webapp/historical/intake");
    expect(JSON.parse(String(fetch.mock.calls[0][1]?.body))).toMatchObject({ actor_telegram_id: 123456, idempotency_key: key });
  });

  it("permits an owner session to assign an analyst through Core, with no browser actor", async () => {
    const upstream = vi.fn(async (_url: string | URL | Request, _init?: RequestInit) =>
      new Response(JSON.stringify({ ok: true, role: "analyst", changed: true })));
    vi.stubGlobal("fetch", upstream);
    const ctx = coreContext();
    const user = { ...ctx.user!, openId: "telegram:123456", loginMethod: "telegram_mini_app" };
    const input = { targetTelegramId: 99999, idempotencyKey: "1a000000-0000-4000-8000-000000000001" };
    const unauthorized = appRouter.createCaller({ ...ctx, user: { ...user, role: "analyst" } });
    await expect(unauthorized.capitalguard.admin.assignAnalyst(input)).rejects.toMatchObject({ code: "FORBIDDEN" });
    expect(upstream).not.toHaveBeenCalled();
    const owner = appRouter.createCaller({ ...ctx, user });
    await expect(owner.capitalguard.admin.assignAnalyst(input)).resolves.toEqual({ changed: true });
    expect(String(upstream.mock.calls[0][0])).toBe("https://core.example/api/webapp/identity/analyst-assignment");
    expect(JSON.parse(String(upstream.mock.calls[0][1]?.body))).toEqual({
      actor_telegram_id: 123456, target_telegram_id: 99999, idempotency_key: input.idempotencyKey,
    });
  });

  it("derives the Core identity only from a signed Telegram Web session", () => {
    expect(telegramIdFromWebSession("telegram:123456")).toBe(123456);
    expect(() => telegramIdFromWebSession("core-route-test")).toThrow("CAPITALGUARD_TMA_SESSION_REQUIRED");
  });

  it("forwards explicit paper proof in the existing signed detail route without caching or a browser actor", async () => {
    const ref = "REC-0123456789ABCDEF0123456789";
    const proof = { ok: true, schema_version: "paper-event-proof.1", public_ref: ref, status: "CLOSED",
      open_size_percent: "0", paper_proof: { stage: "UNAVAILABLE", unavailable_reason: "ORIGINAL_ACTIVATION_RECEIPT_MISSING_AFTER_EXIT" },
      committed_lifecycle: {latest_event: "FINAL_CLOSE", event_count: 1}, events: [{event_type: "FINAL_CLOSE"}] };
    const upstream = vi.fn(async (_url: string | URL | Request, _init?: RequestInit) => new Response(JSON.stringify(proof)));
    vi.stubGlobal("fetch", upstream);
    const context = coreContext();
    const setHeader = vi.fn();
    const caller = appRouter.createCaller({ ...context, res: { ...context.res, setHeader } as TrpcContext["res"],
      user: { ...context.user!, openId: "telegram:123456" } });
    await expect(caller.capitalguard.recommendationDetail({ publicRef: ref, paper_proof: true })).resolves.toEqual(proof);
    expect(String(upstream.mock.calls[0][0])).toBe(`https://core.example/api/webapp/read-models/trader/123456/recommendations/${ref}?paper_proof=true`);
    expect(upstream.mock.calls[0][1]).toMatchObject({ cache: "no-store", redirect: "error", headers: { Authorization: "Bearer private-service-key" } });
    expect(setHeader).toHaveBeenCalledWith("Cache-Control", "no-store");
    const raw = caller.capitalguard.recommendationDetail as (payload: unknown) => Promise<unknown>;
    await expect(raw({ publicRef: ref, paper_proof: true, telegramId: 111 })).rejects.toMatchObject({ code: "BAD_REQUEST" });
    await expect(raw({ publicRef: "USR-000012/T-0003", paper_proof: true })).rejects.toMatchObject({ code: "BAD_REQUEST" });
    await expect(appRouter.createCaller({ ...context, user: null }).capitalguard.recommendationDetail({ publicRef: ref, paper_proof: true })).rejects.toMatchObject({ code: "UNAUTHORIZED" });
    await expect(appRouter.createCaller(context).capitalguard.recommendationDetail({ publicRef: ref, paper_proof: true })).rejects.toThrow("CAPITALGUARD_TMA_SESSION_REQUIRED");
    expect(upstream).toHaveBeenCalledTimes(1);
    upstream.mockResolvedValueOnce(new Response(JSON.stringify({ detail: "Recommendation was not found" }), { status: 404 }));
    await expect(caller.capitalguard.recommendationDetail({ publicRef: ref, paper_proof: true })).rejects.toThrow("CAPITALGUARD_CORE_API_404");
    expect(upstream).toHaveBeenCalledTimes(2); // A denied proof is never retried as a different projection.
  });

  it("does not append paper proof by default or with an explicit false", async () => {
    const own = { ok: true, schema_version: "trader-recommendation.1", as_of: "2026-12-16T10:00:00Z", item: { public_ref: "USR-000012/T-0003" } };
    const upstream = vi.fn(async (_url: string | URL | Request) => new Response(JSON.stringify(own)));
    vi.stubGlobal("fetch", upstream);
    const context = coreContext();
    const caller = appRouter.createCaller({ ...context, user: { ...context.user!, openId: "telegram:123456" } });
    const ref = own.item.public_ref;
    await expect(caller.capitalguard.recommendationDetail({ publicRef: ref })).resolves.toEqual(own);
    await expect(caller.capitalguard.recommendationDetail({ publicRef: ref, paper_proof: false })).resolves.toEqual(own);
    for (const [url] of upstream.mock.calls) expect(String(url)).toBe("https://core.example/api/webapp/read-models/trader/123456/recommendations/USR-000012%2FT-0003");
  });

  it("does not broaden the separate trader-only portfolio route", async () => {
    const ctx = coreContext();
    const caller = appRouter.createCaller({ ...ctx, user: { ...ctx.user!, openId: "telegram:123456", role: "analyst" } });
    await expect(caller.capitalguard.trader.portfolio()).rejects.toMatchObject({ code: "FORBIDDEN" });
  });

  it.each(["trader", "analyst", "admin"] as const)("%s derives the UserTrade close actor from the Telegram session and forwards no client actor field", async (role) => {
    let requestUrl = "";
    let requestBody = "";
    vi.stubGlobal("fetch", async (input: string | URL | Request, init?: RequestInit) => {
      requestUrl = String(input);
      requestBody = String(init?.body);
      return new Response(JSON.stringify({ ok: true, entity_type: "USER_TRADE", public_ref: "USR-000012/T-0003", status: "CLOSED", close_price: 70123.45, replayed: false }), { status: 200 });
    });
    const caller = appRouter.createCaller({ ...coreContext(), user: { ...coreContext().user!, openId: "telegram:123456", role } });
    await expect(caller.capitalguard.trader.closeUserTrade({ publicRef: "USR-000012/T-0003", idempotencyKey: "close-command-key-0001" })).resolves.toMatchObject({ status: "CLOSED" });
    expect(requestUrl).toContain("/read-models/trader/123456/recommendations/USR-000012%2FT-0003/commands/close");
    expect(JSON.parse(requestBody)).toEqual({ actor_telegram_id: 123456, idempotency_key: "close-command-key-0001" });
  });

  it.each(["trader", "analyst", "admin"] as const)("%s derives the UserTrade partial-close actor from the Telegram session and forwards the percentage only", async (role) => {
    let requestUrl = "";
    let requestBody = "";
    vi.stubGlobal("fetch", async (input: string | URL | Request, init?: RequestInit) => {
      requestUrl = String(input);
      requestBody = String(init?.body);
      return new Response(JSON.stringify({ ok: true, entity_type: "USER_TRADE", public_ref: "USR-000012/T-0003", status: "ACTIVATED", closed_percent: 25, remaining_open_size_percent: 75, partial_close_price: 70123.45, replayed: false }), { status: 200 });
    });
    const caller = appRouter.createCaller({ ...coreContext(), user: { ...coreContext().user!, openId: "telegram:123456", role } });
    await expect(caller.capitalguard.trader.partialCloseUserTrade({ publicRef: "USR-000012/T-0003", closePercent: "25", idempotencyKey: "partial-command-key-001" })).resolves.toMatchObject({ status: "ACTIVATED", remaining_open_size_percent: 75 });
    expect(requestUrl).toContain("/read-models/trader/123456/recommendations/USR-000012%2FT-0003/commands/partial-close");
    expect(JSON.parse(requestBody)).toEqual({ actor_telegram_id: 123456, close_percent: 25, idempotency_key: "partial-command-key-001" });
  });

  it.each(["trader", "analyst", "admin"] as const)("%s derives the UserTrade breakeven actor from the Telegram session and forwards no price or stop", async (role) => {
    let requestUrl = "";
    let requestBody = "";
    vi.stubGlobal("fetch", async (input: string | URL | Request, init?: RequestInit) => {
      requestUrl = String(input);
      requestBody = String(init?.body);
      return new Response(JSON.stringify({ ok: true, entity_type: "USER_TRADE", public_ref: "USR-000012/T-0003", status: "ACTIVATED", stop_loss: 70000, replayed: false }), { status: 200 });
    });
    const caller = appRouter.createCaller({ ...coreContext(), user: { ...coreContext().user!, openId: "telegram:123456", role } });
    await expect(caller.capitalguard.trader.moveUserTradeStopToBreakeven({ publicRef: "USR-000012/T-0003", idempotencyKey: "breakeven-command-01" })).resolves.toMatchObject({ stop_loss: 70000 });
    expect(requestUrl).toContain("/read-models/trader/123456/recommendations/USR-000012%2FT-0003/commands/move-stop-to-breakeven");
    expect(JSON.parse(requestBody)).toEqual({ actor_telegram_id: 123456, idempotency_key: "breakeven-command-01" });
  });

  it.each(["trader", "analyst", "admin"] as const)("%s derives the pending UserTrade entry-update actor from the Telegram session", async (role) => {
    let requestUrl = "";
    let requestBody = "";
    vi.stubGlobal("fetch", async (input: string | URL | Request, init?: RequestInit) => {
      requestUrl = String(input);
      requestBody = String(init?.body);
      return new Response(JSON.stringify({ ok: true, entity_type: "USER_TRADE", public_ref: "USR-000012/T-0004", status: "PENDING_ACTIVATION", entry: 70125, replayed: false }), { status: 200 });
    });
    const caller = appRouter.createCaller({ ...coreContext(), user: { ...coreContext().user!, openId: "telegram:123456", role } });
    await expect(caller.capitalguard.trader.updatePendingUserTradeEntry({ publicRef: "USR-000012/T-0004", entry: 70125, idempotencyKey: "entry-update-key-0001" })).resolves.toMatchObject({ status: "PENDING_ACTIVATION", entry: 70125 });
    expect(requestUrl).toContain("/read-models/trader/123456/recommendations/USR-000012%2FT-0004/commands/update-entry");
    expect(JSON.parse(requestBody)).toEqual({ actor_telegram_id: 123456, entry: 70125, idempotency_key: "entry-update-key-0001" });
  });

  it.each(["trader", "analyst", "admin"] as const)("%s derives the UserTrade pending-cancel actor and forwards no market price", async (role) => {
    let requestUrl = "";
    let requestBody = "";
    vi.stubGlobal("fetch", async (input: string | URL | Request, init?: RequestInit) => {
      requestUrl = String(input);
      requestBody = String(init?.body);
      return new Response(JSON.stringify({ ok: true, entity_type: "USER_TRADE", public_ref: "USR-000012/T-0004", status: "CANCELLED", close_price: null, pnl_percentage: null, replayed: false }), { status: 200 });
    });
    const caller = appRouter.createCaller({ ...coreContext(), user: { ...coreContext().user!, openId: "telegram:123456", role } });
    await expect(caller.capitalguard.trader.cancelPendingUserTrade({ publicRef: "USR-000012/T-0004", idempotencyKey: "cancel-command-key-001" })).resolves.toMatchObject({ status: "CANCELLED", close_price: null });
    expect(requestUrl).toContain("/read-models/trader/123456/recommendations/USR-000012%2FT-0004/commands/cancel");
    expect(JSON.parse(requestBody)).toEqual({ actor_telegram_id: 123456, idempotency_key: "cancel-command-key-001" });
  });
});


describe("W4 request-time Web-only authority", () => {
  afterEach(() => vi.unstubAllGlobals());
  it("rejects operations overview for a cached admin whose current Core role is trader", async () => {
    const fetch = vi.fn(async (_url: string | URL | Request) => new Response(JSON.stringify({ ok: true, role: "trader", can_create_recommendation: false })));
    vi.stubGlobal("fetch", fetch);
    const caller = appRouter.createCaller({ ...coreContext(), user: { ...coreContext().user!, openId: "telegram:123456", role: "admin" } });
    await expect(caller.capitalguard.admin.overview()).rejects.toMatchObject({ code: "FORBIDDEN" });
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(String(fetch.mock.calls[0])).toContain("/identity/workspace-role");
  });
});


describe("Arabic refusal for an outdated analyst viewing scope", () => {
  afterEach(() => vi.unstubAllGlobals());

  it.each(["dossier", "proof", "comparison"] as const)("keeps a stale %s scope closed and explains the refusal in Arabic", async view => {
    const upstream = vi.fn<typeof fetch>();
    vi.stubGlobal("fetch", upstream);
    const ctx = coreContext();
    const caller = appRouter.createCaller({ ...ctx,
      user: { ...ctx.user!, openId: "telegram:123456", role: "analyst" },
    });
    const previousView = { accountId: 102, market: "Spot" as const };
    const result = view === "dossier"
      ? caller.capitalguard.analystDossier({ ...previousView, code: "AN-FIXTURE", days: 30 })
      : view === "proof"
        ? caller.capitalguard.analystProof({ ...previousView, code: "AN-FIXTURE", ref: "REC-FIXTURE" })
        : caller.capitalguard.compareAnalysts({ ...previousView, codes: ["AN-FIXTURE", "AN-SECOND"], days: 30 });
    const rejection = await result.then(() => null, error => error);
    expect(rejection).toMatchObject({ code: "FORBIDDEN" });
    expect(upstream).not.toHaveBeenCalled();
    expect(rejection).toMatchObject({ message: TELEGRAM_LAUNCH_REQUIRED });
  });
});

describe("channel audit start owner restriction", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("shows the owner's declared Arabic reason instead of a generic error", async () => {
    const reason = "تدقيق القناة مقيد حالياً بقرار المالك: صيانة مجدولة حتى الغد";
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({
      detail: { code: "SURFACE_RESTRICTED_BY_OWNER", surface: "channel_audit", message: reason },
    }), { status: 403 })));
    const context = coreContext();
    const caller = appRouter.createCaller({ ...context, user: { ...context.user!, openId: "telegram:123456", role: "trader" } });
    await expect(caller.capitalguard.channelAudit.start({ link: "https://t.me/example_channel" }))
      .rejects.toMatchObject({ code: "FORBIDDEN", message: reason });
  });

  it("declares the same reason on status, history, forwards and comparison", async () => {
    const reason = "تدقيق القناة مقيد حالياً بقرار المالك: صيانة مجدولة حتى الغد";
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({
      detail: { code: "SURFACE_RESTRICTED_BY_OWNER", surface: "channel_audit", message: reason },
    }), { status: 403 })));
    const context = coreContext();
    const caller = appRouter.createCaller({ ...context,
      res: { ...context.res, setHeader: vi.fn() } as TrpcContext["res"],
      user: { ...context.user!, openId: "telegram:123456", role: "trader" } });
    const audit = caller.capitalguard.channelAudit;
    await expect(audit.publicStatus({ scopeKey: "telegram:123456" }))
      .rejects.toMatchObject({ code: "FORBIDDEN", message: reason });
    await expect(audit.publicHistory({ scopeKey: "telegram:123456" }))
      .rejects.toMatchObject({ code: "FORBIDDEN", message: reason });
    await expect(audit.forwardList({ scopeKey: "telegram:123456" }))
      .rejects.toMatchObject({ code: "FORBIDDEN", message: reason });
    await expect(audit.forwardStatus({ scopeKey: "telegram:123456", receiptId: 7 }))
      .rejects.toMatchObject({ code: "FORBIDDEN", message: reason });
    // Saved-comparison re-read: the bound path must not mask the
    // restriction behind its generic re-read failure.
    await expect(audit.publicStatus({ scopeKey: "telegram:123456", auditId: 7, compareSaved: true }))
      .rejects.toMatchObject({ code: "FORBIDDEN", message: reason });
    await expect(audit.publicStatus({ scopeKey: "telegram:123456", auditId: 7, comparisonEvidence: true }))
      .rejects.toMatchObject({ code: "FORBIDDEN", message: reason });
  });

  it("declares the reason on historical intake reads and personal reads", async () => {
    const reason = "الاستقبال التاريخي مقيد حالياً بقرار المالك: مراجعة داخلية";
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({
      detail: { code: "SURFACE_RESTRICTED_BY_OWNER", surface: "historical_intake", message: reason },
    }), { status: 403 })));
    const context = coreContext();
    const caller = appRouter.createCaller({ ...context,
      res: { ...context.res, setHeader: vi.fn() } as TrpcContext["res"],
      user: { ...context.user!, openId: "telegram:123456", role: "trader" } });
    await expect(caller.capitalguard.historicalIntakeList())
      .rejects.toMatchObject({ code: "FORBIDDEN", message: reason });
    await expect(caller.capitalguard.historicalBatches())
      .rejects.toMatchObject({ code: "FORBIDDEN", message: reason });
    await expect(caller.capitalguard.privateLedgerSummary())
      .rejects.toMatchObject({ code: "FORBIDDEN", message: reason });
  });
});

describe("public audit status profile casing", () => {
  afterEach(() => vi.unstubAllGlobals());
  it("preserves an exact mixed-case stored public profile and item links in the authenticated read", async () => {
    const link = "https://t.me/CryptoBTCTestLab";
    const audit = {
      id: 91, link, kind: "PUBLIC_CHANNEL_PREVIEW", phase: "FINISHED", pages: 1, max_pages: 3, max_posts: 60, read_budget_seconds: 12, observed: 2,
      observed_at: null, scope_start: null, scope_end: null, limit_reached: false, scope_complete: true,
      window_hours: 24, min_sample: 30, min_coverage_percent: 80,
      report: { observed: 2, denominator: 1, excluded: 1, non_auditable: 0, fully_replayed: 1, pending: 0,
        coverage: { numerator: 1, denominator: 1 }, exclusion_reasons: { SUCCESS_CLAIM: 1 }, non_auditable_reasons: {}, sample_outcomes: null },
      price_sources: [], items: [
        { message_id: "70", state: "FULL_REPLAY", reason: "REPLAY_MEASURED", source_uri: `${link}/70` },
        { message_id: "71", state: "EXCLUDED", reason: "SUCCESS_CLAIM", linked_message_id: "70", source_uri: `${link}/71`, claim_vs_replay: "ORIGINAL_REPLAY_TP1_HIT" },
      ],
    };
    const upstream = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ audit }));
    vi.stubGlobal("fetch", upstream);
    const context = coreContext();
    const caller = appRouter.createCaller({ ...context, user: { ...context.user!, openId: "telegram:123456", role: "analyst" } });
    await expect(caller.capitalguard.channelAudit.publicStatus({ scopeKey: "fixture", auditId: 91 })).resolves.toEqual({ audit });
    expect(String(upstream.mock.calls[0][0])).toBe("https://core.example/api/webapp/historical/channel-audit/public?actor_telegram_id=123456&audit_id=91");
  });
});

describe("public audit recorded scope limits contract", () => {
  afterEach(() => vi.unstubAllGlobals());
  it("passes unknown (null) limits of an old receipt through unchanged", async () => {
    const audit = {
      id: 91, link: "https://t.me/CryptoBTCTestLab", kind: "PUBLIC_CHANNEL_PREVIEW", phase: "FINISHED",
      pages: 3, max_pages: null, max_posts: null, read_budget_seconds: null, observed: 60,
      observed_at: null, scope_start: null, scope_end: null, limit_reached: true, scope_complete: true,
      window_hours: 24, min_sample: 30, min_coverage_percent: 80,
      report: { observed: 60, denominator: 49, excluded: 11, non_auditable: 49, fully_replayed: 0, pending: 0,
        coverage: { numerator: 0, denominator: 49 }, exclusion_reasons: {}, non_auditable_reasons: {}, sample_outcomes: null },
      price_sources: [], items: [],
    };
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ audit })));
    const context = coreContext();
    const caller = appRouter.createCaller({ ...context, user: { ...context.user!, openId: "telegram:123456", role: "analyst" } });
    await expect(caller.capitalguard.channelAudit.publicStatus({ scopeKey: "fixture", auditId: 91 })).resolves.toEqual({ audit });
  });
});

describe("saved public audit receipt isolation", () => {
  afterEach(() => vi.unstubAllGlobals());
  it.each([91, 99999])("uses session actor and gives the same reply for another actor’s receipt or an unknown receipt (%s)", async auditId => {
    const upstream = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({detail: "CHANNEL_AUDIT_NOT_FOUND"}, {status: 404}));
    vi.stubGlobal("fetch", upstream);
    const context = coreContext();
    const caller = appRouter.createCaller({ ...context, user: { ...context.user!, openId: "telegram:123456", role: "analyst" } });
    await expect(caller.capitalguard.channelAudit.publicStatus({ scopeKey: "telegram:654321", auditId })).rejects.toMatchObject({
      code: "NOT_FOUND", message: "لم يُعثر على نتيجة التدقيق المطلوبة لهذا الحساب.",
    });
    expect(upstream).toHaveBeenCalledTimes(1);
    expect(String(upstream.mock.calls[0][0])).toBe(`https://core.example/api/webapp/historical/channel-audit/public?actor_telegram_id=123456&audit_id=${auditId}`);
    expect(upstream.mock.calls[0][1]?.method).toBeUndefined();
  });
});

describe("public audit history Web contract", () => {
  afterEach(() => vi.unstubAllGlobals());
  it("reads actor from session and exposes only the bounded Core summary", async () => {
    const entry = {id: 70, link: "https://t.me/saved_example", observed_at: null, phase: "FINISHED",
      coverage_denominator: 2, coverage: {numerator: 1, denominator: 2}};
    const backend = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({limit: 20, next_before_id: null,
      audits: [{...entry, raw_text: "not projected", requested_by_user_id: 555}]}));
    vi.stubGlobal("fetch", backend);
    const context = coreContext();
    const caller = appRouter.createCaller({ ...context, user: { ...context.user!, openId: "telegram:123456", role: "analyst" } });
    await expect(caller.capitalguard.channelAudit.publicHistory({scopeKey: "telegram:654321", beforeId: 91}))
      .resolves.toEqual({limit: 20, next_before_id: null, audits: [entry]});
    expect(backend).toHaveBeenCalledTimes(1);
    expect(backend.mock.calls[0][0]).toBe("https://core.example/api/webapp/historical/channel-audit/public/history?actor_telegram_id=123456&before_id=91");
    expect(backend.mock.calls[0][1]).toMatchObject({cache: "no-store"});
    expect(backend.mock.calls[0][1]?.method).toBeUndefined();
  });
});

describe("saved failure stage breakdown contract", () => {
  afterEach(() => vi.unstubAllGlobals());
  const breakdown = { total: 3, stages: {
    READER: { count: 1, reasons: { EXTRACTION_UNAVAILABLE: 1 } },
    SOURCE_OR_TERMS: { count: 0, reasons: {} },
    REPLAY: { count: 1, reasons: { REPLAY_NOT_FULLY_RESOLVED: 1 } },
    BUDGET: { count: 1, reasons: { AUDIT_TIME_BUDGET: 1 }, budget_evidence: {
      NO_SEND_PROVEN: 0, SAVED_RESPONSE: 1, SENT_NO_SAVED_RESPONSE: 0, EVIDENCE_INSUFFICIENT: 0 } },
    OTHER_OR_UNKNOWN: { count: 0, reasons: {} } } };
  const audit = {
    id: 91, link: "https://t.me/CryptoBTCTestLab", kind: "PUBLIC_CHANNEL_PREVIEW", phase: "FINISHED",
    pages: 1, max_pages: 3, max_posts: 60, read_budget_seconds: 12, observed: 3,
    observed_at: null, scope_start: null, scope_end: null, limit_reached: false, scope_complete: true,
    window_hours: 24, min_sample: 30, min_coverage_percent: 80,
    report: { observed: 3, denominator: 3, excluded: 0, non_auditable: 3, fully_replayed: 0, pending: 0,
      coverage: { numerator: 0, denominator: 3 }, exclusion_reasons: {},
      non_auditable_reasons: { EXTRACTION_UNAVAILABLE: 1, REPLAY_NOT_FULLY_RESOLVED: 1, AUDIT_TIME_BUDGET: 1 },
      failure_breakdown: breakdown, sample_outcomes: null },
    price_sources: [], items: [
      { message_id: "70", state: "NON_AUDITABLE", reason: "AUDIT_TIME_BUDGET",
        failure_stage: "BUDGET", budget_evidence: "SAVED_RESPONSE" },
      { message_id: "71", state: "NON_AUDITABLE", reason: "EXTRACTION_UNAVAILABLE", failure_stage: "READER" },
    ],
  };
  function caller() {
    const context = coreContext();
    return appRouter.createCaller({ ...context, user: { ...context.user!, openId: "telegram:123456", role: "analyst" } });
  }
  it("passes the breakdown and item stage fields through without dropping them", async () => {
    const upstream = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ audit }));
    vi.stubGlobal("fetch", upstream);
    await expect(caller().capitalguard.channelAudit.publicStatus({ scopeKey: "fixture", auditId: 91 }))
      .resolves.toEqual({ audit });
    expect(upstream.mock.calls[0][1]?.method).toBeUndefined();
  });
  it("passes a history breakdown (and a null one) through with internal consistency only", async () => {
    const entry = { id: 70, link: "https://t.me/saved_example", observed_at: null, phase: "FINISHED",
      coverage_denominator: 3, coverage: { numerator: 0, denominator: 3 }, failure_breakdown: breakdown };
    const queued = { ...entry, id: 73, phase: "QUEUED", coverage_denominator: null, coverage: null,
      failure_breakdown: null };
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ limit: 20, next_before_id: null,
      audits: [entry, queued] })));
    await expect(caller().capitalguard.channelAudit.publicHistory({ scopeKey: "fixture" }))
      .resolves.toEqual({ limit: 20, next_before_id: null, audits: [entry, queued] });
  });
  it.each([
    ["stages is malformed", { total: 3, stages: {} }],
    ["stage counts do not sum to total", { ...breakdown, total: 4 }],
    ["reason counts do not sum to the stage count",
      { ...breakdown, stages: { ...breakdown.stages, READER: { count: 1, reasons: { EXTRACTION_UNAVAILABLE: 2 } } } }],
    ["budget evidence does not sum to the BUDGET count",
      { ...breakdown, stages: { ...breakdown.stages, BUDGET: { ...breakdown.stages.BUDGET,
        budget_evidence: { ...breakdown.stages.BUDGET.budget_evidence, SAVED_RESPONSE: 0 } } } }],
  ])("drops only the report breakdown where %s and keeps the receipt and legacy reasons", async (_label, failure_breakdown) => {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ audit: {
      ...audit, report: { ...audit.report, failure_breakdown } } })));
    const result = await caller().capitalguard.channelAudit.publicStatus({ scopeKey: "fixture", auditId: 91 });
    expect(result.audit?.report.failure_breakdown).toBeUndefined();
    expect(result.audit?.report.non_auditable_reasons).toEqual(audit.report.non_auditable_reasons);
    expect(result.audit?.items).toEqual(audit.items);
  });
  it("drops only an internally consistent breakdown whose total (2) does not equal non_auditable (1)", async () => {
    const failure_breakdown = { ...breakdown, total: 2, stages: { ...breakdown.stages,
      BUDGET: { count: 0, reasons: {}, budget_evidence: {
        NO_SEND_PROVEN: 0, SAVED_RESPONSE: 0, SENT_NO_SAVED_RESPONSE: 0, EVIDENCE_INSUFFICIENT: 0 } } } };
    const oneNonAuditable = { ...audit, observed: 2,
      report: { observed: 2, denominator: 2, excluded: 0, non_auditable: 1, fully_replayed: 1, pending: 0,
        coverage: { numerator: 1, denominator: 2 }, exclusion_reasons: {},
        non_auditable_reasons: { EXTRACTION_UNAVAILABLE: 1 },
        failure_breakdown, sample_outcomes: null } };
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ audit: oneNonAuditable })));
    const result = await caller().capitalguard.channelAudit.publicStatus({ scopeKey: "fixture", auditId: 91 });
    // GET survives: receipt, counts, items and the original reasons list
    // (the display fallback) are intact; only the summary is gone.
    expect(result.audit?.report.failure_breakdown).toBeUndefined();
    expect(result.audit?.report.non_auditable).toBe(1);
    expect(result.audit?.report.non_auditable_reasons).toEqual({ EXTRACTION_UNAVAILABLE: 1 });
    expect(result.audit?.items).toEqual(audit.items);
  });
  it("drops only a malformed history breakdown and keeps the history page", async () => {
    const entry = { id: 70, link: "https://t.me/saved_example", observed_at: null, phase: "FINISHED",
      coverage_denominator: 3, coverage: { numerator: 0, denominator: 3 },
      failure_breakdown: { total: 3, stages: {} } };
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ limit: 20, next_before_id: null,
      audits: [entry] })));
    const result = await caller().capitalguard.channelAudit.publicHistory({ scopeKey: "fixture" });
    expect(result.audits).toHaveLength(1);
    expect(result.audits[0].failure_breakdown).toBeUndefined();
    expect(result.audits[0].coverage).toEqual({ numerator: 0, denominator: 3 });
  });
});

describe("saved audit item evidence contract", () => {
  afterEach(() => vi.unstubAllGlobals());
  const timestamp = "2026-12-16T08:00:00Z";
  const fullItem = { message_id: "70", state: "NON_AUDITABLE", reason: "REPLAY_NOT_FULLY_RESOLVED", asset: "BTCUSDT", side: "LONG",
    entry_zone: { first: "100", middle: "102", last: "104" }, market_coverage: { status: "GAPPED", ratio: 0.25, start: timestamp, end: null } };
  const audit = {
    id: 91, link: "https://t.me/CryptoBTCTestLab", kind: "PUBLIC_CHANNEL_PREVIEW", phase: "FINISHED", pages: 1, max_pages: 3, max_posts: 60, read_budget_seconds: 12, observed: 1,
    observed_at: null, scope_start: null, scope_end: null, limit_reached: false, scope_complete: true,
    window_hours: 24, min_sample: 30, min_coverage_percent: 80,
    report: { observed: 1, denominator: 1, excluded: 0, non_auditable: 1, fully_replayed: 0, pending: 0,
      coverage: { numerator: 0, denominator: 1 }, exclusion_reasons: {}, non_auditable_reasons: { REPLAY_NOT_FULLY_RESOLVED: 1 }, sample_outcomes: null }, price_sources: [],
  };
  function status(item: unknown) {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ audit: { ...audit, items: [item] } })));
    const context = coreContext();
    const caller = appRouter.createCaller({ ...context, user: { ...context.user!, openId: "telegram:123456", role: "analyst" } });
    return caller.capitalguard.channelAudit.publicStatus({ scopeKey: "fixture", auditId: 91 });
  }
  it("preserves only existing named per-post coverage, identity and written range fields", async () => {
    await expect(status({ ...fullItem, raw_text: "not part of the audit projection" })).resolves.toEqual({ audit: { ...audit, items: [fullItem] } });
  });

  it.each(["ORIGINAL_REPLY_NOT_OBSERVED", "ORIGINAL_REPLAY_INTRACANDLE_ORDER_NOT_PROVEN", "CLAIM_DUPLICATE_TEXT"])("keeps saved reason %s without passing private fields or free-form text", async reason => {
    const baseItem = {...fullItem, classification:"SUCCESS_CLAIM", claim_vs_replay:"ORIGINAL_NOT_VERIFIED"};
    await expect(status({...baseItem, claim_unresolved_reason:reason, raw_text:"private"}))
      .resolves.toEqual({audit:{...audit, items:[{...baseItem,claim_unresolved_reason:reason}]}});
    await expect(status({...baseItem, claim_unresolved_reason:"private unexpected text"}))
      .resolves.toEqual({audit:{...audit,items:[{...baseItem,claim_unresolved_reason:undefined}]}});
  });

  it("passes bounded audit explanations, strips raw reader output and leaves older rows unchanged", async () => {
    const saved = { ...fullItem, reason: "EXTRACTION_UNAVAILABLE" };
    await expect(status({ ...saved, audit_detail: "READER_OUTPUT_UNUSABLE", reader_output: "not contract data" }))
      .resolves.toEqual({ audit: { ...audit, items: [{ ...saved, audit_detail: "READER_OUTPUT_UNUSABLE" }] } });
    await expect(status({ ...saved, audit_detail: "unbounded provider reply" }))
      .resolves.toEqual({ audit: { ...audit, items: [saved] } });
    await expect(status(saved)).resolves.toEqual({ audit: { ...audit, items: [saved] } });
  });

  it("omits malformed or unknown optional evidence without losing the saved row, valid window bounds or counts", async () => {
    await expect(status({ ...fullItem, side: "UNKNOWN_SIDE", market_coverage: { status: "GAPPED", ratio: -1, start: timestamp, end: null } }))
      .resolves.toEqual({ audit: { ...audit, items: [{ ...fullItem, side: undefined, market_coverage: { status: "GAPPED", ratio: undefined, start: timestamp, end: null } }] } });
  });
});


describe("restricted proof refusal issued at every request", () => {
  afterEach(() => vi.unstubAllGlobals());
  it.each([403,404])("uses one Arabic non-disclosing response for Core %s", async status => {
    const upstream=vi.fn(async (_url: string | URL | Request, _init?: RequestInit) =>
      Response.json({detail:"PRIVATE-DETAIL", report:{asset:"PRIVATE-ASSET"}}, {status}));
    vi.stubGlobal("fetch", upstream);
    const ctx=coreContext();
    const caller=appRouter.createCaller({...ctx,res:{...ctx.res,setHeader:vi.fn()} as TrpcContext["res"],user:{...ctx.user!,openId:"telegram:123456",role:"trader"}});
    await expect(caller.capitalguard.analystProof({code:"AN-FIXTURE",ref:"REC-FIXTURE",market:"Spot",accountId:101}))
      .rejects.toMatchObject({code:"NOT_FOUND",message:"لا يمكنك فتح هذا الإثبات من هذا الحساب. قد لا يكون متاحًا أو لا تملك صلاحية عرضه."});
    expect(upstream.mock.calls[0][0]).toBe("https://core.example/api/webapp/read-models/analysts/AN-FIXTURE/proof/REC-FIXTURE?actor_telegram_id=123456&market=Spot");
    expect(upstream.mock.calls[0][1]).toMatchObject({cache:"no-store"});
  });
});

describe("authorized published analyst comparison evidence", () => {
  afterEach(() => vi.unstubAllGlobals());
  const through = "2026-12-20T10:00:00.123456+00:00", from = "2026-12-13T10:00:00.123456+00:00";
  const codes = ["AN-SECOND", "AN-FIRST", "AN-THIRD"];
  const token = "a".repeat(64), revision = "b".repeat(64);
  const input = {accountId:101,market:"Spot" as const,days:7 as const,codes,explanation:{code:codes[0],through,token}};
  const row = {ref:"REC-EXACT-ROW",proof_link:true,asset:"BTCUSDT",side:"LONG",state:"CLOSED",lifecycle_bucket:"closed_manual",
    created_at:"2026-12-15T00:00:00Z",closed_at:through,remaining_pct:null,result_pct:"1.25",basis:"WEIGHTED_EXITS",unavailable_reason:null};
  const response = {ok:true,comparison_frame:token,comparison_revision:revision,comparison_evidence:{code:codes[0],row},
    reports:codes.map((code,i) => ({analyst:{code,name:code},scope:{audience:"AUTHORIZED_PUBLISHED",market:"Spot",days:7,created_from_utc:from,created_through_utc:through},evidence_available:i===0}))};
  const caller = () => {
    const ctx = coreContext();
    return appRouter.createCaller({...ctx,user:{...ctx.user!,openId:"telegram:123456",role:"analyst"},
      res:{...ctx.res,setHeader:vi.fn()} as unknown as TrpcContext["res"]});
  };
  it("proxies the selected frame without a supplied row reference and derives the Core identity from the session", async () => {
    const upstream = vi.fn(async (_url:string,_init?:RequestInit) => Response.json(response));
    vi.stubGlobal("fetch",upstream);
    await expect(caller().capitalguard.compareAnalysts(input)).resolves.toEqual({...response,authorization:input});
    const [url,init] = upstream.mock.calls[0];
    const parsed = new URL(url);
    expect(parsed.pathname).toBe("/api/webapp/read-models/analyst-comparison");
    expect(Object.fromEntries(parsed.searchParams)).toEqual({actor_telegram_id:"123456",codes:codes.join(","), market:"Spot", days:"7",
      include_evidence:"true", explain_code:codes[0],frame_through:through,frame_token:token});
    expect(init).toMatchObject({cache:"no-store",headers:{Authorization:"Bearer private-service-key"}});
    expect(init?.method).toBeUndefined();
  });
  it("refuses stale and unselected identities before the Core read", async () => {
    const upstream = vi.fn(); vi.stubGlobal("fetch",upstream);
    await expect(caller().capitalguard.compareAnalysts({...input,accountId:102})).rejects.toMatchObject({code:"FORBIDDEN",message:TELEGRAM_LAUNCH_REQUIRED});
    await expect(caller().capitalguard.compareAnalysts({...input,explanation:{...input.explanation,code:"AN-OTHER"}})).rejects.toMatchObject({code:"NOT_FOUND"});
    expect(upstream).not.toHaveBeenCalled();
  });
  it.each([403,404,409,503])("returns a localized refusal with no record or upstream text on Core %s", async status => {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({detail:status === 409 ? "COMPARISON_FRAME_CHANGED" : "REC-PRIVATE-UPSTREAM",ref:"REC-PRIVATE-UPSTREAM"},{status})));
    const failure = await caller().capitalguard.compareAnalysts(input).then(() => null,error => error);
    expect(failure).toMatchObject({code:status === 409 ? "CONFLICT" : status === 503 ? "SERVICE_UNAVAILABLE" : "NOT_FOUND"});
    expect(failure.message).toMatch(/[\u0600-\u06ff]/);
    expect(JSON.stringify(failure)).not.toContain("REC-PRIVATE-UPSTREAM");
  });
  it.each([
    {...response,comparison_frame:"e".repeat(64)},
    {...response,comparison_evidence:{code:codes[1],row}},
    {...response,comparison_evidence:{code:codes[0],row:{...row,created_at:"2025-12-20T10:00:00Z"}}},
    {...response,comparison_evidence:{code:codes[0],row:{...row,state:"ACTIVE"}}},
    {...response,reports:response.reports.map(report => ({...report,scope:{...report.scope,audience:"OWN_AUTHORIZED"}}))},
  ])("rejects inconsistent Core evidence or audience instead of displaying it", async invalid => {
    vi.stubGlobal("fetch",vi.fn(async () => Response.json(invalid)));
    await expect(caller().capitalguard.compareAnalysts(input)).rejects.toMatchObject({code:"SERVICE_UNAVAILABLE",message:"تعذرت إعادة التحقق من دليل المقارنة."});
  });
});

describe("owned position snapshot for risk assumptions", () => {
  afterEach(() => vi.unstubAllGlobals());
  const context = () => {
    const ctx = coreContext();
    const setHeader = vi.fn();
    return {setHeader, caller:appRouter.createCaller({...ctx,user:{...ctx.user!,openId:"telegram:123456",role:"trader"},
      res:{...ctx.res,setHeader} as unknown as TrpcContext["res"]})};
  };
  it("rejects the previous Web account before reading Core", async () => {
    const fetch = vi.fn(); vi.stubGlobal("fetch",fetch);
    await expect(context().caller.capitalguard.core.traderSnapshot({accountId:102})).rejects.toMatchObject({code:"FORBIDDEN",message:TELEGRAM_LAUNCH_REQUIRED});
    expect(fetch).not.toHaveBeenCalled();
  });
  it.each([999999, undefined])("withholds the Core snapshot when the subject is wrong or missing (%s)", async telegram_id => {
    vi.stubGlobal("fetch",vi.fn(async () => Response.json({ok:true,user:{telegram_id},portfolio:{positions:[{asset:"PRIVATE-FIXTURE"}]}})));
    const error = await context().caller.capitalguard.core.traderSnapshot({accountId:101}).then(() => null, error => error);
    expect(error).toMatchObject({code:"SERVICE_UNAVAILABLE",message:"تعذّر التحقق من قراءة المراكز لهذا الحساب."});
    expect(JSON.stringify(error)).not.toContain("PRIVATE-FIXTURE");
  });
  it("uses the signed Telegram account and binds the read to the same Web account without a write", async () => {
    const fetch = vi.fn(async (_url:string,_init?:RequestInit) => Response.json({ok:true,user:{telegram_id:123456},portfolio:{positions:[]}}));
    vi.stubGlobal("fetch",fetch);
    const {caller,setHeader} = context();
    await expect(caller.capitalguard.core.traderSnapshot({accountId:101})).resolves.toMatchObject({ok:true,user:{telegram_id:123456},authorization:{accountId:101}});
    expect(fetch.mock.calls[0][0]).toBe("https://core.example/api/webapp/read-models/trader/123456");
    expect(fetch.mock.calls[0][1]).toMatchObject({cache:"no-store"});
    expect(fetch.mock.calls[0][1]?.method).toBeUndefined();
    expect(setHeader).toHaveBeenCalledWith("Cache-Control","private, no-store");
  });
  it("carries the owner's declared Arabic restriction reason verbatim, marked as an owner decision", async () => {
    const reason = "عرض بيانات الحساب الخاصة مقيد حالياً بقرار المالك: صيانة مجدولة";
    vi.stubGlobal("fetch",vi.fn(async () => Response.json(
      {detail:{code:"WEB_PERSONAL_READS_PAUSED",message:reason}},{status:503})));
    const error = await context().caller.capitalguard.core.traderSnapshot({accountId:101})
      .then(() => null, error => error);
    expect(error).toMatchObject({code:"FORBIDDEN",message:reason});
    expect(error.cause).toMatchObject({ownerDecision:true});
  });
  it.each([
    ["OWNER_CONTROL_UNAVAILABLE","تعذرت قراءة قيد المالك المحفوظ الآن؛ لم يُفترض فتح أو تقييد. أعد المحاولة."],
    ["OWNER_CONTROL_SCHEMA_INCOMPATIBLE","إصدار قاعدة البيانات غير متوافق مع قيود المالك في هذه النسخة؛ لن تُخدم الأسطح المقيدة حتى تُرقّى الهجرة. لم يُفترض فتح أي سطح."],
  ])("a policy-read failure (%s) is a read failure, never an owner restriction decision", async (code,message) => {
    vi.stubGlobal("fetch",vi.fn(async () => Response.json(
      {detail:{code,surface:"web_personal_reads",message}},{status:503})));
    const error = await context().caller.capitalguard.core.traderSnapshot({accountId:101})
      .then(() => null, error => error);
    expect(error).toMatchObject({code:"SERVICE_UNAVAILABLE",message});
    expect(error.cause?.ownerDecision).not.toBe(true);
  });
  it("does not present another surface's restriction envelope as this read's restriction", async () => {
    vi.stubGlobal("fetch",vi.fn(async () => Response.json(
      {detail:{code:"SURFACE_RESTRICTED_BY_OWNER",surface:"channel_audit",
        message:"تدقيق القنوات مقيد حالياً بقرار المالك: سبب سطح آخر"}},{status:403})));
    const error = await context().caller.capitalguard.core.traderSnapshot({accountId:101})
      .then(() => null, error => error);
    expect(error).toMatchObject({code:"FORBIDDEN",
      message:"قراءة المراكز غير متاحة لهذا الحساب."});
    expect(error.cause?.ownerDecision).not.toBe(true);
    expect(JSON.stringify(error)).not.toContain("سبب سطح آخر");
  });
  it.each([500,503])("a generic Core %s without a restriction code stays a generic failure", async status => {
    vi.stubGlobal("fetch",vi.fn(async () => Response.json({detail:"upstream private detail"},{status})));
    const error = await context().caller.capitalguard.core.traderSnapshot({accountId:101})
      .then(() => null, error => error);
    expect(error).toMatchObject({code:"SERVICE_UNAVAILABLE",
      message:"تعذّر التحقق من قراءة المراكز لهذا الحساب."});
    expect(JSON.stringify(error)).not.toContain("upstream private detail");
  });
  it("a transport failure stays a generic failure with no invented restriction", async () => {
    vi.stubGlobal("fetch",vi.fn(async () => { throw new TypeError("network down"); }));
    await expect(context().caller.capitalguard.core.traderSnapshot({accountId:101}))
      .rejects.toMatchObject({code:"SERVICE_UNAVAILABLE",
        message:"تعذّر التحقق من قراءة المراكز لهذا الحساب."});
  });
  it("an actual Core timeout stays a generic failure with no invented restriction", async () => {
    process.env.CAPITALGUARD_CORE_TIMEOUT_MS = "100";
    try {
      vi.stubGlobal("fetch",vi.fn((_url:string,init?:RequestInit) => new Promise((_resolve,reject) => {
        init?.signal?.addEventListener("abort",() => reject(new Error("aborted")));
      })));
      await expect(context().caller.capitalguard.core.traderSnapshot({accountId:101}))
        .rejects.toMatchObject({code:"SERVICE_UNAVAILABLE",
          message:"تعذّر التحقق من قراءة المراكز لهذا الحساب."});
    } finally { delete process.env.CAPITALGUARD_CORE_TIMEOUT_MS; }
  });
  it("one account's restriction never colours another account's successful read", async () => {
    const reason = "عرض بيانات الحساب الخاصة مقيد حالياً بقرار المالك: صيانة مجدولة";
    vi.stubGlobal("fetch",vi.fn(async (url:string) => url.endsWith("/123456")
      ? Response.json({detail:{code:"WEB_PERSONAL_READS_PAUSED",message:reason}},{status:503})
      : Response.json({ok:true,user:{telegram_id:654321},portfolio:{positions:[]}})));
    await expect(context().caller.capitalguard.core.traderSnapshot({accountId:101}))
      .rejects.toMatchObject({code:"FORBIDDEN",message:reason});
    const ctx = coreContext();
    const other = appRouter.createCaller({...ctx,
      user:{...ctx.user!,id:102,openId:"telegram:654321",role:"trader"},
      res:{setHeader:vi.fn()} as unknown as TrpcContext["res"]});
    const read = await other.capitalguard.core.traderSnapshot({accountId:102});
    expect(read).toMatchObject({ok:true,user:{telegram_id:654321},authorization:{accountId:102}});
    expect(JSON.stringify(read)).not.toContain(reason);
  });
});

describe("comparison of owned saved audit receipts", () => {
  afterEach(() => vi.unstubAllGlobals());
  const caller = () => {
    const ctx=coreContext(); const setHeader=vi.fn();
    return {setHeader,client:appRouter.createCaller({...ctx,user:{...ctx.user!,openId:"telegram:123456",role:"analyst"},
      res:{...ctx.res,setHeader} as unknown as TrpcContext["res"]})};
  };
  const input = {scopeKey:"telegram:123456",auditId:91,compareSaved:true as const};
  const audit = {id:91,link:"https://t.me/AuditFixture",kind:"PUBLIC_CHANNEL_PREVIEW",phase:"FINISHED",pages:1,max_pages:3,max_posts:60,read_budget_seconds:12,observed:1,
    observed_at:null,scope_start:null,scope_end:null,limit_reached:false,scope_complete:false,window_hours:24,min_sample:30,min_coverage_percent:80,
    report:{observed:1,denominator:1,excluded:0,non_auditable:1,fully_replayed:0,pending:0,coverage:{numerator:0,denominator:1},
      exclusion_reasons:{},non_auditable_reasons:{WAITING:1},sample_outcomes:null},price_sources:[],items:[{message_id:"91",state:"NON_AUDITABLE",reason:"WAITING"}]};
  it("uses the exact existing read, binds its account and omits post-level data in the comparison", async () => {
    const fetch=vi.fn(async (_url:string,_init?:RequestInit)=>Response.json({audit})); vi.stubGlobal("fetch",fetch);
    const {client,setHeader}=caller();
    const result=await client.capitalguard.channelAudit.publicStatus(input);
    expect(result).toMatchObject({authorization:{scopeKey:input.scopeKey,auditId:input.auditId},audit:{id:91,report:audit.report}});
    expect(result.audit).not.toHaveProperty("items");
    expect(fetch.mock.calls[0][0]).toBe("https://core.example/api/webapp/historical/channel-audit/public?actor_telegram_id=123456&audit_id=91");
    expect(fetch.mock.calls[0][1]).toMatchObject({cache:"no-store"});
    expect(fetch.mock.calls[0][1]?.method).toBeUndefined();
    expect(setHeader).toHaveBeenCalledWith("Cache-Control","private, no-store");
  });
  it("does not read Core for a previous account or an unpinned comparison", async () => {
    const fetch=vi.fn();vi.stubGlobal("fetch",fetch);
    const {client}=caller();
    await expect(client.capitalguard.channelAudit.publicStatus({...input,scopeKey:"telegram:123457"})).rejects.toMatchObject({code:"FORBIDDEN"});
    await expect(client.capitalguard.channelAudit.publicStatus({...input,auditId:undefined})).rejects.toMatchObject({code:"BAD_REQUEST"});
    expect(fetch).not.toHaveBeenCalled();
  });
  it.each([null,{...audit,id:92}])("withholds null and mismatched results", async wrong => {
    vi.stubGlobal("fetch",vi.fn(async()=>Response.json({audit:wrong})));
    await expect(caller().client.capitalguard.channelAudit.publicStatus(input)).rejects.toMatchObject({code:"NOT_FOUND",message:"لم يُعثر على نتيجة التدقيق المطلوبة لهذا الحساب."});
  });
});
