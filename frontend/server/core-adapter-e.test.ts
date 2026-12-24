import { describe, expect, it, vi } from "vitest";
import {
  coreGetAnalystWorkspace, coreGetPersonalAlerts, coreGetRecommendationRecord,
  coreMarkPersonalAlertRead,
} from "./core-adapter";

// Outputs E server boundary: layered record (layer checked in the read
// response), alerts centre schema, mark-read, analyst workspace.
const env = { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "fixture-only" };
const reply = (body: unknown) => vi.fn(async (_url: string, _init?: RequestInit) => Response.json(body));

const recordBody = (layer: string, available: string[]) => ({
  ok: true, schema_version: "recommendation-record.1", timezone: "Asia/Aden",
  timezone_label_ar: "كل الأوقات في هذا السجل بتوقيت عدن", layer,
  layer_label_ar: "سجل التوصية",
  layers_available: available.map(id => ({ id, label_ar: id })),
  record: { asset: "ETHUSDT" }, as_of: "2026-12-23T10:00:00Z",
});

describe("Outputs E adapter", () => {
  it("record: returned layer must match the request and be listed available", async () => {
    const fetchOk = reply(recordBody("follower", ["follower"]));
    const ok = await coreGetRecommendationRecord("REC-1", "follower", 71,
      fetchOk as typeof fetch, env);
    expect(ok.layer).toBe("follower");
    // The matched identity always travels; there is no anonymous record read.
    expect(new URL(fetchOk.mock.calls[0][0]).searchParams.get("actor_telegram_id")).toBe("71");
    await expect(coreGetRecommendationRecord("REC-1", "follower", 0,
      reply(recordBody("follower", ["follower"])) as typeof fetch, env))
      .rejects.toThrow("CAPITALGUARD_TMA_SESSION_REQUIRED");
    await expect(coreGetRecommendationRecord("REC-1", "trader", 71,
      reply(recordBody("admin", ["admin"])) as typeof fetch, env))
      .rejects.toThrow("CAPITALGUARD_CORE_RECORD_LAYER_MISMATCH");
    await expect(coreGetRecommendationRecord("REC-1", "analyst", 71,
      reply(recordBody("analyst", ["follower"])) as typeof fetch, env))
      .rejects.toThrow("CAPITALGUARD_CORE_RECORD_LAYER_MISMATCH");
  });

  it("alerts: personal-alerts.2 schema with kind, share, failure and read_at", async () => {
    const body = { ok: true, schema_version: "personal-alerts.2", as_of: "2026-12-23T10:00:00Z",
      timezone: "Asia/Aden", timezone_label_ar: "كل الأوقات في تنبيهاتي بتوقيت عدن",
      coverage: { scope: "ACCOUNT_PRIVATE_NOTICES", limit: 100, order: "CREATED_DESC_STABLE", read_receipt_available: true },
      items: [{ alert_id: 3, recommendation_ref: "REC-1", detail_ref: null, record_layer: "follower", asset: "ETHUSDT",
        side: "SHORT", kind: "trailing_stop", alert_type: "الوقف المتحرك", title: "🔁 الوقف المتحرك",
        detail: null, share: null, remaining: "75%", result_pct: null, delivery_state: "FAILED",
        delivery_state_label: "فشل الإرسال", failed: true, failure_step_ar: "راجع حالة التسليم",
        created_at: "2026-12-23T10:00:00Z", sent_at: null, read_at: null }] };
    const read = await coreGetPersonalAlerts(71, reply(body) as typeof fetch, env);
    expect(read.items[0].kind).toBe("trailing_stop");
    await expect(coreGetPersonalAlerts(71,
      reply({ ...body, items: [{ ...body.items[0], failed: false }] }) as typeof fetch, env))
      .rejects.toThrow();
  });

  it("mark-read posts to the recipient-scoped path and verifies the stamp", async () => {
    const fetchMock = reply({ ok: true, alert_id: 3, read_at: "2026-12-23T11:00:00Z" });
    const marked = await coreMarkPersonalAlertRead(71, 3, fetchMock as typeof fetch, env);
    expect(marked.read_at).toBe("2026-12-23T11:00:00Z");
    expect(new URL(fetchMock.mock.calls[0][0]).pathname)
      .toBe("/api/webapp/read-models/trader/71/alerts/3/read");
    expect(fetchMock.mock.calls[0][1]?.method).toBe("POST");
  });

  it("analyst workspace: drafts and publications schema", async () => {
    const body = { ok: true, schema_version: "analyst-workspace.1", timezone: "Asia/Aden",
      timezone_label_ar: "كل الأوقات هنا بتوقيت عدن", as_of: "2026-12-23T10:00:00Z",
      drafts: [{ draft_id: 1, state_label_ar: "مسودة بانتظار مراجعتك", asset: "BTCUSDT",
        side: "LONG", market: "Futures", entry: "70000", stop_loss: "69000", targets: [],
        created_at: "2026-12-23T09:00:00Z" }],
      publications: [{ public_ref: "REC-1", asset: "ETHUSDT", side: "SHORT", market: "Futures",
        leverage: "5x", status_label: "Active", entry: "2000", stop_loss: "2050", targets: [],
        remaining: "75%", published_at: "2026-12-23T08:00:00Z", latest_events: [],
        costs_label_ar: "قبل الرسوم والتمويل والانزلاق — لم تُحتسب" }] };
    const read = await coreGetAnalystWorkspace(71, reply(body) as typeof fetch, env);
    expect(read.drafts).toHaveLength(1);
    expect(read.publications[0].remaining).toBe("75%");
  });
});
