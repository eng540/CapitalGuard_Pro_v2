import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import MyAlerts from "./MyAlerts";

// Outputs E alerts centre: user meaning, share/remaining, explicit failure,
// real read action; no permanent read-time or channels lines.
let state: Record<string, unknown>;
const mutate = vi.fn();
vi.mock("@/lib/trpc", () => ({ trpc: {
  useUtils: () => ({ capitalguard: { myAlerts: { invalidate: vi.fn() } } }),
  capitalguard: {
    myAlerts: { useQuery: () => state },
    markAlertRead: { useMutation: () => ({ mutate, isPending: false, isError: false }) },
  },
} }));

const item = (over: Record<string, unknown>) => ({
  alert_id: 1, recommendation_ref: "REC-ONE", detail_ref: null, record_layer: "trader", asset: "ETHUSDT",
  side: "SHORT", kind: "target", alert_type: "تحقّق هدف", title: "✅ TP1 تحقّق الهدف",
  detail: null, share: "25%", remaining: "75%", result_pct: "+1.25%",
  delivery_state: "SENT", delivery_state_label: "وصل إلى تيليجرام", failed: false,
  failure_step_ar: null, created_at: "2026-12-23T10:00:00Z", sent_at: "2026-12-23T10:00:00Z",
  read_at: null, ...over,
});

beforeEach(() => { vi.stubGlobal("React", React); state = {}; mutate.mockClear(); });
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("shows meaning, share, remaining, result and a read action that stamps read_at", () => {
  state = { data: { state: "ready", read: { as_of: "2026-12-23T10:05:00Z", items: [
    item({}),
    item({ alert_id: 2, kind: "stop", alert_type: "بلوغ الوقف", title: "🛑 أُغلقت عند الوقف",
      share: null, remaining: null, result_pct: null, failed: true,
      delivery_state: "FAILED", delivery_state_label: "فشل الإرسال",
      failure_step_ar: "لم يصل هذا التنبيه إلى تيليجرام؛ سجل التوصية محدّث." }),
    item({ alert_id: 3, read_at: "2026-12-23T11:00:00Z" }),
  ] } } };
  render(<MyAlerts/>);
  expect(screen.getAllByText(/الحصة/).length).toBeGreaterThan(0);
  expect(screen.getAllByText("75%").length).toBeGreaterThan(0);
  expect(screen.getByRole("alert").textContent).toContain("لم يصل هذا التنبيه");
  expect(screen.getByText(/اطّلعت عليه/)).toBeTruthy();
  expect(screen.queryByText(/قنواتي/)).toBeNull();
  expect(screen.queryByText(/وقت الاطلاع: غير متاح/)).toBeNull();
  const buttons = screen.getAllByRole("button", { name: "سجّل اطلاعي" });
  expect(buttons).toHaveLength(2);
  fireEvent.click(buttons[0]);
  expect(mutate).toHaveBeenCalledWith({ alertId: 1 });
  expect(screen.getAllByRole("link", { name: "سجل التوصية" })[0].getAttribute("href")).toBe("/record/REC-ONE?layer=trader");
});

it("empty and error states carry a next step", () => {
  state = { data: { state: "ready", read: { as_of: "2026-12-23T10:05:00Z", items: [] } } };
  const view = render(<MyAlerts/>);
  expect(screen.getByText(/لا تنبيهات بعد. تابع توصية/)).toBeTruthy();
  state = { isError: true, error: { data: { code: "INTERNAL" } }, refetch: vi.fn() };
  view.rerender(<MyAlerts/>);
  expect(screen.getByRole("button", { name: "أعد قراءة التنبيهات" })).toBeTruthy();
});
