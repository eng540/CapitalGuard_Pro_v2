import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fetchRequestHandler } from "@trpc/server/adapters/fetch";
import superjson from "superjson";
import type { TrpcContext } from "./_core/context";
import { createWebResourceLimits } from "./_core/resource-limits";
import { appRouter } from "./routers";

const actor = { id: 23, openId: "telegram:123456", email: null, name: "Lab", loginMethod: "telegram", role: "analyst" as const, createdAt: new Date(), updatedAt: new Date(), lastSignedIn: new Date() };
const key = "fa7dc3e8-fdbf-4f00-bf3b-4afa15e140af";
const first = { itemKey: "item-1", rawText: "Fixture message" };
const input = { sourceKind: "MANUAL_ADMIN_IMPORT", inputMode: "PASTE", items: [first], idempotencyKey: key };
const upstream = vi.fn<(request: string, init?: RequestInit) => Promise<Response>>();

beforeEach(() => {
  vi.stubEnv("CAPITALGUARD_CORE_BASE_URL", "https://core.example");
  vi.stubEnv("CAPITALGUARD_CORE_API_KEY", "local-fixture-key");
  upstream.mockReset();
  vi.stubGlobal("fetch", upstream);
});
afterEach(() => { vi.unstubAllEnvs(); vi.unstubAllGlobals(); });

async function rpc(procedure: string, payload: unknown, method = "POST", role: "analyst" | "trader" | "admin" | null = "analyst") {
  const wire = JSON.stringify(superjson.serialize(payload));
  const base = "https://web.example/api/trpc/capitalguard." + procedure;
  const response = await fetchRequestHandler({
    endpoint: "/api/trpc", router: appRouter,
    req: new Request(method === "GET" ? `${base}?input=${encodeURIComponent(wire)}` : base, {
      method, ...(method === "POST" ? { headers: { "Content-Type": "application/json" }, body: wire } : {}),
    }),
    createContext: () => ({ user: role ? { ...actor, role } : null, res: { setHeader: vi.fn() }, limits: createWebResourceLimits() }) as unknown as TrpcContext,
  });
  const text = await response.text();
  return { status: response.status, text, body: JSON.parse(text) };
}

const roleCopy = "لا يملك هذا الحساب صلاحية إرسال دفعات تاريخية. افتح حساب المحلل المخوّل.";
const count = "أرسل دفعة تحتوي على رسالة واحدة إلى خمسة آلاف رسالة.";
const identity = "تعذّر التحقق من محاولة الإرسال. راجع الدفعات الأخيرة ولا تبدأ محاولة جديدة قبل التحقق.";
const uncertain = "تعذّر تأكيد نتيجة الإرسال. تحقّق من الدفعات الأخيرة قبل إعادة إرسال المحتوى نفسه.";

function failed(response: Awaited<ReturnType<typeof rpc>>, status: number, code: string) {
  expect(response.status).toBe(status);
  expect(response.body.error.json.data).toMatchObject({ code, httpStatus: status });
  expect(response.body.result).toBeUndefined();
}

const reasons = [
  { status: "REJECTED", reason: "raw_text exceeds 50000 characters; item not read", label: "النص أطول من خمسين ألف حرف، لذلك لم يُقرأ. قسّمه إلى رسائل أقصر." },
  { status: "DUPLICATE", reason: "Duplicate content within intake batch", label: "المحتوى مكرر داخل الدفعة نفسها، فلم يُسجّل مرة أخرى." },
  { status: "REJECTED", reason: "PRIVATE_DIAGNOSTIC", label: "لم يُسجّل هذا العنصر. راجع محتواه ومصدره." },
];
const batch = {
  id: 7, ref: "HB-LAB-7", status: "REVIEW_REQUIRED", total_records: 4, rejected_records: 3, accepted_records: 1, changed_count: 1,
  items: [...reasons.map(({ status, reason }, i) => ({ id: i + 1, status, semantic_status: "NOT_PROCESSED", rejection_reason: reason })),
    { id: 4, status: "STAGED", semantic_status: "SUCCESS", rejection_reason: null }],
};

// No production account or upstream request: the Web-to-Core call is synthetic.
describe("historical intake browser response copy", () => {
  it.each([
    [403, "Workspace role required", roleCopy],
    [422, "Historical intake requires between 1 and 5000 items", count],
    [422, "Historical intake operation identity could not be verified", identity],
    [422, "Historical intake requires a valid operation key. Synthetic diagnostic", "يلزم مفتاح للعملية."],
    [500, "synthetic operator diagnostic", "خدمة الاستقبال غير متاحة الآن."],
    [409, "UNKNOWN_OPERATION_STATUS", uncertain],
  ])("preserves the failed response and sends only Arabic display copy for Core %s / %s", async (status, detail, message) => {
    upstream.mockResolvedValue(Response.json({ detail }, { status }));
    const response = await rpc("historicalIntake", input);
    expect(upstream).toHaveBeenCalledTimes(1);
    expect(upstream.mock.calls[0][0]).toBe("https://core.example/api/webapp/historical/intake");
    expect(JSON.parse(String(upstream.mock.calls[0][1]?.body))).toMatchObject({ actor_telegram_id: 123456, idempotency_key: key, items: [{ item_key: "item-1" }] });
    failed(response, 500, "INTERNAL_SERVER_ERROR"); // Existing Web protocol status for a Core failure.
    expect(response.body.error.json.message).toContain(message);
    expect(response.text).not.toContain(detail);
    expect(response.text).not.toContain("CAPITALGUARD_CORE_");
    expect(response.body.error.json.data.stack).toBeUndefined();
  });

  it("lets a trader submit historical intake (open to all; Core enforces owner controls)", async () => {
    upstream.mockResolvedValue(Response.json({ ok: true, batch }));
    const response = await rpc("historicalIntake", input, "POST", "trader");
    expect(response.status).toBe(200);
    expect(upstream).toHaveBeenCalledTimes(1);
    expect(JSON.parse(String(upstream.mock.calls[0][1]?.body))).toMatchObject({ actor_telegram_id: 123456 });
  });

  it("keeps the refusal for a session without a workspace role and performs no Core call", async () => {
    const response = await rpc("historicalIntake", input, "POST", null);
    expect(response.status).toBe(401);
    expect(upstream).not.toHaveBeenCalled();
  });

  it.each([
    [{ ...input, items: [] }, count],
    [{ ...input, items: [{ ...first, rawText: "a".repeat(50_001) }] }, "إحدى الرسائل أطول من خمسين ألف حرف."],
  ])("uses Arabic for existing input refusals without letting them reach Core", async (badInput, message) => {
    const response = await rpc("historicalIntake", badInput);
    failed(response, 400, "BAD_REQUEST");
    expect(response.body.error.json.message).toContain(message);
    expect(response.text).not.toContain("Too small");
    expect(response.text).not.toContain("Too big");
    expect(upstream).not.toHaveBeenCalled();
  });

  it.each([
    ["historicalIntake", input, "POST"],
    ["historicalIntakeDetail", { batchId: 7 }, "GET"],
    ["historicalIntakeList", undefined, "GET"],
    ["historicalCorrectItem", { batchId: 7, itemId: 4, idempotencyKey: key }, "POST"],
  ])("does not expose a stored technical reason in the browser response for %s", async (proc, payload, method) => {
    const listing = proc === "historicalIntakeList";
    upstream.mockResolvedValue(Response.json(listing ? { ok: true, batches: [batch] } : { ok: true, batch }));
    const response = await rpc(proc, payload, method);
    expect(response.status).toBe(200);
    const webData = response.body.result.data.json;
    const rendered = listing ? webData.batches[0] : webData.batch;
    expect(rendered).toEqual({ ...batch, items: batch.items.map((item, i) => ({ ...item, rejection_reason: reasons[i]?.label ?? null })) });
    for (const { reason } of reasons) expect(response.text).not.toContain(reason);
    expect(upstream).toHaveBeenCalledTimes(1);
    expect(batch.items.map(item => item.rejection_reason)).toEqual([...reasons.map(item => item.reason), null]);
  });
});


describe("owner historical approval preview copy", () => {
  const snapshot = "a".repeat(64);
  const preview = {
    id: 7, ref: "HB-LAB-7", status: "REVIEW_REQUIRED", source_kind: "MANUAL_ADMIN_IMPORT", total_records: 4,
    accepted_records: 1, rejected_records: 3, can_approve: true, snapshot, page: 0, page_count: 1, receipt_ids: [4],
    contents: batch.items.map(item => ({ ...item, raw_text: "Fixture source", content_basis: null })),
  };

  it("localizes only the owner preview reason, preserving the original snapshot, receipt IDs and status", async () => {
    upstream.mockResolvedValue(Response.json({ ok: true, batch: preview }));
    const response = await rpc("admin.previewHistoricalBatchReview", { batchId: 7, page: 0 }, "GET", "admin");
    expect(response.status).toBe(200);
    expect(upstream).toHaveBeenCalledTimes(1);
    const wire = new URL(upstream.mock.calls[0][0]);
    expect(wire.pathname).toBe("/api/webapp/owner/review-batches/7/preview");
    expect(wire.searchParams.get("actor_telegram_id")).toBe("123456");
    expect(wire.searchParams.get("page")).toBe("0");
    expect(response.body.result.data.json).toEqual({ ...preview,
      contents: preview.contents.map((item, i) => ({ ...item, rejection_reason: reasons[i]?.label ?? null })),
    });
    for (const { reason } of reasons) expect(response.text).not.toContain(reason);
    expect(preview.contents.map(item => item.rejection_reason)).toEqual([...reasons.map(item => item.reason), null]);
  });

  it("preserves the existing admin gate before any Core call", async () => {
    const response = await rpc("admin.previewHistoricalBatchReview", { batchId: 7, page: 0 }, "GET", "analyst");
    failed(response, 403, "FORBIDDEN");
    expect(upstream).not.toHaveBeenCalled();
  });
});
