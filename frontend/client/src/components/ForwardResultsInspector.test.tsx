import React from "react";
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { IntakeBatchView } from "./ForwardResultsInspector";
import type { HistoricalManualCard } from "@shared/web-intake";

const { retry } = vi.hoisted(() => ({ retry: vi.fn() }));
vi.mock("@/lib/trpc", () => ({ trpc: { capitalguard: {
  retryHistoricalReplay: { useMutation: () => ({ mutate: retry, isPending: false }) },
  historicalCorrectItem: { useMutation: () => ({ mutate: vi.fn(), isPending: false }) },
} } }));

const batch: React.ComponentProps<typeof IntakeBatchView>["batch"] = {
  id: 7, ref: "HB-7", status: "REPLAYED", source_kind: "MANUAL_ADMIN_IMPORT", total_records: 1,
  accepted_records: 1, rejected_records: 0, processed_count: 1, changed_count: 0,
  result_status: "NO_CHANGE", created_at: null, items: [],
};
const report = { counts: {}, readiness: {}, next_action: "REPORT_READY" };
const signal = { public_ref: "SIG-7", asset: "BTCUSDT", status: "HISTORICAL", timeline: [] };

describe("Forward Results Inspector recorded counts", () => {
  afterEach(cleanup);

  it("keeps absent and invalid counters distinct from measured zero", () => {
    const partial = { ...report, counts: { historical_signals: 0, replay_events: "", verified_replay_events: "2" },
      signals: [{ ...signal, events: false, verified_events: null }] };
    const { rerender } = render(<IntakeBatchView batch={batch} report={partial} onRefresh={vi.fn()}/>);
    expect(screen.getByText("سجلات الأدلة: غير متاح")).toBeTruthy();
    expect(screen.getByText("إشارات مستخرجة: 0")).toBeTruthy();
    expect(screen.getByText("أحداث التشغيلات الحاكمة: غير متاح")).toBeTruthy();
    expect(screen.getByText("أحداث موثقة: 2")).toBeTruthy();
    expect(screen.getByText("أحداث التشغيل الحاكم: غير متاح · موثقة: غير متاح")).toBeTruthy();
    expect(screen.getByText(/آخر حدث في التشغيل الحاكم: غير متاح/)).toBeTruthy();
    expect(screen.getByText("يحتاج إكمال: غير متاح")).toBeTruthy();
    const zero = { ...report, counts: { evidence_records: 0, historical_signals: 0, replay_events: 0, verified_replay_events: 0 },
      signals: [{ ...signal, events: 0, verified_events: "0" }] };
    rerender(<IntakeBatchView batch={{ ...batch, total_records: 0 }} report={zero} onRefresh={vi.fn()}/>);
    expect(screen.getByText("سجلات الأدلة: 0")).toBeTruthy();
    expect(screen.getByText("أحداث التشغيل الحاكم: 0 · موثقة: 0")).toBeTruthy();
    expect(screen.getByText(/آخر حدث في التشغيل الحاكم: لا أحداث مسجّلة/)).toBeTruthy();
    expect(screen.getByText("يحتاج إكمال: 0")).toBeTruthy();
    expect(retry).not.toHaveBeenCalled();
  });

  it("labels the coverage denominator and does not graph an unavailable or failed run's placeholder zero", () => {
    const { rerender } = render(<IntakeBatchView batch={batch} report={{ ...report,
      signals: [{ ...signal, replay_status: "REPLAY_PARTIAL", coverage_status: "GAPPED", coverage_ratio: "0.6", receipt_id: 7 }] }} onRefresh={vi.fn()}/>);
    const card = within(screen.getByRole("article", {name:"محاكاة BTCUSDT"}));
    expect(card.getByText(/عدد الشموع المتوقعة في الفترة المطلوبة للجولة الأحدث/)).toBeTruthy();
    expect(card.getByRole("meter", {name:"نسبة شموع الأسعار المتوفرة من المطلوب"}).getAttribute("aria-valuetext")).toBe("60%");
    expect(card.getByRole("button", {name:"إعادة جلب البيانات والمحاكاة"})).toBeTruthy();
    for (const [replay_status, coverage_status] of [["REPLAY_PARTIAL", "UNAVAILABLE"], ["FAILED", "FULL"]]) {
      rerender(<IntakeBatchView batch={batch} report={{ ...report,
        signals: [{ ...signal, replay_status, coverage_status, coverage_ratio: 0 }] }} onRefresh={vi.fn()}/>);
      expect(card.getByText("نسبة شموع الأسعار المتوفرة من المطلوب:").nextElementSibling?.textContent).toBe("غير متاحة");
      expect(card.queryByRole("meter")).toBeNull();
      expect(card.queryByText("0%")).toBeNull();
    }
    expect(retry).not.toHaveBeenCalled();
  });
});

describe("Forward Results Inspector manual card from Core", () => {
  afterEach(cleanup);

  const item = (manual_card: HistoricalManualCard) => ({
    id: 11, order: 1, item_key: null, status: "STAGED", semantic_status: "INCOMPLETE",
    parse_status: null, source_verification: "UNVERIFIED", source_timestamp: null,
    raw_text: "BTCUSDT", missing_fields: [], conflicting_fields: [],
    canonical: { asset: "BTCUSDT", entry: "45523" }, rejection_reason: null,
    manual_card,
  });
  const reviewBatch = (manual_card: HistoricalManualCard) => ({
    ...batch, status: "REVIEW_REQUIRED", items: [item(manual_card)],
  });

  it("shows a provider outage as declared by Core, distinct from an incomplete reading", () => {
    render(<IntakeBatchView batch={reviewBatch({
      kind: "PROVIDER_FAILURE",
      kind_ar: "تعطل مزود القراءة من Core: انتظر وأعد المحاولة لاحقاً",
      available: true, button_ar: "فتح البطاقة اليدوية الموثقة",
      read_values: { asset: "BTCUSDT", entry: "45523" },
      missing_fields: ["stop_loss", "targets"],
      denominator: "MANUAL_SEPARATE", official_denominator: false,
      result_label_ar: "نتيجة يدوية موثقة المصدر — خارج مقام المحلل الرسمي",
    })} onRefresh={vi.fn()}/>);
    const card = within(screen.getByRole("region", { name: "البطاقة اليدوية" }));
    expect(card.getByText("تعطل مزود القراءة من Core: انتظر وأعد المحاولة لاحقاً")).toBeTruthy();
    expect(card.queryByText(/قراءة الذكاء ناقصة/)).toBeNull();
    expect(card.getByText("قُرئ: الأصل، الدخول")).toBeTruthy();
    expect(card.getByText("ناقص: وقف الخسارة Stop Loss، الأهداف")).toBeTruthy();
    expect(card.getByText("مقام يدوي منفصل: نتيجة يدوية موثقة المصدر — خارج مقام المحلل الرسمي")).toBeTruthy();
    expect(screen.getByRole("button", { name: "فتح البطاقة اليدوية الموثقة" })).toBeTruthy();
  });

  it("shows an incomplete AI reading as declared by Core, never as a provider outage", () => {
    render(<IntakeBatchView batch={reviewBatch({
      kind: "AI_INCOMPLETE",
      kind_ar: "قراءة الذكاء ناقصة من Core: أكمل القيم الناقصة يدوياً",
      available: true, button_ar: "بطاقة يدوية موثقة",
      read_values: { asset: "BTCUSDT", side: "LONG", market: "FUTURES" },
      missing_fields: ["entry"],
      denominator: "MANUAL_SEPARATE", official_denominator: false,
      result_label_ar: "نتيجة يدوية موثقة المصدر — خارج مقام المحلل الرسمي",
    })} onRefresh={vi.fn()}/>);
    const card = within(screen.getByRole("region", { name: "البطاقة اليدوية" }));
    expect(card.getByText("قراءة الذكاء ناقصة من Core: أكمل القيم الناقصة يدوياً")).toBeTruthy();
    expect(card.queryByText(/تعطل مزود/)).toBeNull();
    expect(card.getByText("قُرئ: الأصل، الاتجاه، السوق")).toBeTruthy();
    expect(card.getByText("ناقص: الدخول")).toBeTruthy();
    expect(card.getByText(/مقام يدوي منفصل:/)).toBeTruthy();
  });
});

describe("Forward Results Inspector F qualified face", () => {
  afterEach(cleanup);
  it("leads with the qualified result and scenario, work counters below", () => {
    const qualified = { ...report, counts: { evidence_records: 1 }, signals: [{ ...signal, side: "LONG",
      replay_status: "COMPLETED", coverage_status: "FULL", events: 3, verified_events: 3,
      qualified_result: { status: "OPEN", pnl_pct: "2.50", realized_pct: "50.00", residual_pct: "50.00",
        availability: "PARTIAL_REALIZED_ONLY",
        equal_split_scenario: { pnl_pct: "3.75", outside_denominator: true } } }] };
    const { container } = render(<IntakeBatchView batch={batch} report={qualified} onRefresh={vi.fn()}/>);
    expect(screen.getByText(/نشطة جزئياً · أُغلق 50\.00% · المحقّق \+2\.50% · المتبقي 50\.00% مفتوح/)).toBeTruthy();
    expect(screen.getByText(/سيناريو منفصل بتوزيع متساوٍ افتراضي: \+3\.75%.*خارج النتيجة الرسمية والمقام/)).toBeTruthy();
    const text = container.textContent ?? "";
    expect(text.indexOf("نتيجة التدقيق التاريخي")).toBeLessThan(text.indexOf("ماذا عمل النظام؟"));
    expect(screen.queryByText("HB-7")).toBeNull();  // no batch ref on the face
    expect(text.indexOf("نشطة جزئياً")).toBeLessThan(text.indexOf("سجلات الأدلة"));
    expect(text.indexOf("نشطة جزئياً")).toBeLessThan(text.indexOf("عولج:"));
  });

  it("headlines partial-share closed targets as partial, never full close", () => {
    render(<IntakeBatchView batch={batch} report={{ ...report, signals: [{ ...signal, side: "LONG",
      replay_status: "COMPLETED", coverage_status: "FULL",
      qualified_result: { status: "CLOSED_TARGETS", pnl_pct: "7.50", realized_pct: "50.00",
        residual_pct: "50.00", availability: "PARTIAL_REALIZED_ONLY" } }] }} onRefresh={vi.fn()}/>);
    expect(screen.getByText(/جزئية · أُغلق 50\.00% · المحقّق \+7\.50% · المتبقي 50\.00% مفتوح/)).toBeTruthy();
    expect(screen.queryByText(/مغلقة كلياً/)).toBeNull();
  });

  it("archival ambiguity never stains a sound governing result; inferred governing stays unclosed", () => {
    const sound = { ...report, counts: { replay_events: 2, verified_replay_events: 2, archival_replay_events: 1 },
      signals: [{ ...signal, side: "LONG", replay_status: "COMPLETED", coverage_status: "FULL",
        lifecycle_status: "CLOSED_TARGETS", events: 2, verified_events: 2, archival_events: 1,
        qualified_result: { status: "CLOSED_TARGETS", pnl_pct: "10.00", realized_pct: "100.00", residual_pct: "0.00", availability: "MEASURED" },
        timeline: [
          { event_type: "ACTIVATED", replay_status: "VERIFIED", governing: true },
          { event_type: "TP1", replay_status: "VERIFIED", governing: true },
          { event_type: "AMBIGUOUS", replay_status: "AMBIGUOUS", governing: false,
            event_timestamp: "2026-12-20T00:00:00Z" }] }] };
    const { container, unmount } = render(<IntakeBatchView batch={batch} report={sound} onRefresh={vi.fn()}/>);
    expect(container.textContent).toContain("مغلقة كلياً");
    expect(container.textContent).not.toContain("تعذر حسم نتيجة المحاكاة");
    expect(container.textContent).toContain("أحداث أرشيفية");
    unmount();
    const inferred = { ...report, signals: [{ ...signal, side: "LONG", replay_status: "COMPLETED",
      coverage_status: "FULL", lifecycle_status: "AMBIGUOUS", events: 2, verified_events: 1,
      qualified_result: { status: "CLOSED_UNVERIFIABLE", pnl_pct: null, denominator: 0 },
      timeline: [
        { event_type: "ACTIVATED", replay_status: "VERIFIED", governing: true },
        { event_type: "TP1", replay_status: "INFERRED", governing: true }] }] };
    const view2 = render(<IntakeBatchView batch={batch} report={inferred} onRefresh={vi.fn()}/>);
    expect(view2.container.textContent).not.toContain("مغلقة كلياً");
    expect(view2.container.textContent).toContain("إغلاق غير مؤكد");
  });

  it("never headlines a partial or failed governing replay as closed", () => {
    const closed = { status: "CLOSED_TARGETS", pnl_pct: "10.00", residual_pct: "0.00", realized_pct: "100.00" };
    for (const [replay_status, coverage_status] of [["REPLAY_PARTIAL", "GAPPED"], ["RUNNING", "FULL"], ["FAILED", "FULL"]]) {
      const { container, unmount } = render(<IntakeBatchView batch={batch} report={{ ...report,
        signals: [{ ...signal, side: "LONG", replay_status, coverage_status, qualified_result: closed }] }}
        onRefresh={vi.fn()}/>);
      expect(container.textContent).not.toContain("مغلقة كلياً");
      expect(container.textContent).toContain("لا نتيجة نهائية بعد");
      unmount();
    }
  });
});
