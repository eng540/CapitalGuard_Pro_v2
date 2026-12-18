import React from "react";
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { IntakeBatchView } from "./ForwardResultsInspector";

const { retry } = vi.hoisted(() => ({ retry: vi.fn() }));
vi.mock("@/lib/trpc", () => ({ trpc: { capitalguard: {
  retryHistoricalReplay: { useMutation: () => ({ mutate: retry, isPending: false }) },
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
    expect(screen.getByText("أحداث المحاكاة: غير متاح")).toBeTruthy();
    expect(screen.getByText("أحداث موثقة: 2")).toBeTruthy();
    expect(screen.getByText("أحداث مسجّلة: غير متاح · موثقة: غير متاح")).toBeTruthy();
    expect(screen.getByText(/آخر حدث في السجل: غير متاح/)).toBeTruthy();
    expect(screen.getByText("يحتاج إكمال: غير متاح")).toBeTruthy();
    const zero = { ...report, counts: { evidence_records: 0, historical_signals: 0, replay_events: 0, verified_replay_events: 0 },
      signals: [{ ...signal, events: 0, verified_events: "0" }] };
    rerender(<IntakeBatchView batch={{ ...batch, total_records: 0 }} report={zero} onRefresh={vi.fn()}/>);
    expect(screen.getByText("سجلات الأدلة: 0")).toBeTruthy();
    expect(screen.getByText("أحداث مسجّلة: 0 · موثقة: 0")).toBeTruthy();
    expect(screen.getByText(/آخر حدث في السجل: لا أحداث مسجّلة/)).toBeTruthy();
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
