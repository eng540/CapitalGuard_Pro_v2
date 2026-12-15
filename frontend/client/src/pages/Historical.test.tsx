import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

let historicalState: Record<string, unknown>;
let intakeListState: Record<string, unknown>;
let intakeDetailState: Record<string, unknown>;
let intakeReportState: Record<string, unknown>;

vi.mock("@/components/DashboardLayout", () => ({ default: ({ children }: { children: React.ReactNode }) => <main>{children}</main> }));
vi.mock("@/components/finance-ui", () => ({
  SectionTitle: ({ title }: { title: string }) => <h2>{title}</h2>,
  StatusPill: ({ value }: { value: string }) => <span>{value}</span>,
}));
vi.mock("@/components/ui/button", () => ({ Button: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => <button {...props}>{children}</button> }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));
vi.mock("@/lib/trpc", () => ({ trpc: { auth: { me: { useQuery: () => ({ data: { openId: "fixture-owner" } }) } }, capitalguard: {
  historicalWallet: { useQuery: () => historicalState },
  historicalIntakeList: { useQuery: () => intakeListState },
  historicalIntake: { useMutation: () => ({ isPending: false, mutate: vi.fn() }) },
  historicalCorrectItem: { useMutation: () => ({ isPending: false, mutate: vi.fn() }) },
  historicalIntakeDetail: { useQuery: () => intakeDetailState },
  historicalIntakeReport: { useQuery: () => intakeReportState },
  retryHistoricalReplay: { useMutation: () => ({ isPending: false, mutate: vi.fn() }) },
} } }));

import Historical, { parseIntakeText } from "./Historical";
import { IntakeBatchView } from "@/components/ForwardResultsInspector";
import { historicalSessionPath, readBatchIdFromLocation } from "@/lib/historical-session";

describe("Historical R4.1 Core read model and 1..N intake", () => {
  afterEach(() => cleanup());

  beforeEach(() => {
    historicalState = { isLoading: false, isError: false, data: { as_of: "2026-08-23T00:00:00Z", items: [] } };
    intakeListState = { isLoading: false, isError: false, data: { batches: [] } };
    intakeDetailState = { isLoading: false, isError: false, data: undefined };
    intakeReportState = { isLoading: false, isError: false, data: undefined, refetch: vi.fn() };
  });

  it("renders an explicit empty state instead of historical fallback data", () => {
    render(<Historical />);
    expect(screen.getByText("لا توجد إشارات تاريخية منسوبة إلى هذا الحساب حالياً.")).toBeTruthy();
    expect(screen.queryByText("REC-DEMO")).toBeNull();
  });

  it("renders explicit Core loading and error states", () => {
    historicalState = { isLoading: true, isError: false, data: undefined };
    const first = render(<Historical />);
    expect(screen.getByText("جارٍ تحميل السجل التاريخي من Core…")).toBeTruthy();
    first.unmount();
    historicalState = { isLoading: false, isError: true, data: undefined };
    render(<Historical />);
    expect(screen.getByText("تعذر جلب السجل التاريخي الحي. لم تُعرض دفعات عرض بديلة.")).toBeTruthy();
  });

  it("shows extracted fields and explains what Core did for a single message", () => {
    intakeDetailState = { isLoading: false, isError: false, data: { batch: { id: 7, ref: "HB-000007", status: "REVIEW_REQUIRED", source_kind: "MANUAL_ADMIN_IMPORT", total_records: 1, accepted_records: 1, rejected_records: 0, created_at: "2026-08-26T12:00:00Z", items: [{ id: 1, order: 1, item_key: "item-1", status: "STAGED", semantic_status: "SUCCESS", parse_status: "PARSED", source_verification: "UNVERIFIED", source_timestamp: "2026-08-26T11:55:00Z", raw_text: "#BTCUSDT LONG Entry 100 SL 95 TP1 105", missing_fields: [], conflicting_fields: [], canonical: { asset: "BTCUSDT", side: "LONG", entry: 100, stop_loss: 95, targets: [{ price: 105, close_percent: 100 }] }, rejection_reason: null }] } } };
    intakeReportState = { isLoading: false, isError: false, data: { report: { counts: { evidence_records: 1, historical_signals: 1, replay_events: 2, verified_replay_events: 0 }, readiness: { commercial_enabled: false }, next_action: "REPLAY_REVIEW", signals: [{ public_ref: "HIST-TIMELINE-0001", asset: "BTCUSDT", side: "LONG", status: "IMPORTED", confidence_score: "0", events: 2, verified_events: 0, lifecycle_status: "AMBIGUOUS", last_event: "TP1", timeline: [{ event_type: "ACTIVATED", event_timestamp: "2025-01-01T10:01:00Z", replay_status: "UNVERIFIED" }, { event_type: "TP1", event_timestamp: "2025-01-01T10:02:00Z", replay_status: "AMBIGUOUS", price: "110" }] }] } }, refetch: vi.fn() };
    const view = render(<IntakeBatchView batch={(intakeDetailState.data as { batch: Parameters<typeof IntakeBatchView>[0]["batch"] }).batch} report={(intakeReportState.data as { report: Parameters<typeof IntakeBatchView>[0]["report"] }).report} onRefresh={vi.fn()} />);
    expect(view.getByText("ماذا عمل النظام؟")).toBeTruthy();
    expect(view.getByText("عرض البيانات المستخرجة")).toBeTruthy();
    expect(view.getByText(/لا يتم إنشاء توصية أو صفقة حية/)).toBeTruthy();
    expect(view.getByText(/نتيجة غامضة/)).toBeTruthy();
    expect(view.getByText("عرض Timeline التاريخي")).toBeTruthy();
    expect(view.getByText("تعديل سريع")).toBeTruthy();
  });

  it("opens a valid batch session from a stable query deep link and rejects unsafe ids", () => {
    expect(readBatchIdFromLocation("?batch=42")).toBe(42);
    expect(readBatchIdFromLocation("?batch=0")).toBeNull();
    expect(readBatchIdFromLocation("?batch=4.2")).toBeNull();
    expect(readBatchIdFromLocation("?batch=abc")).toBeNull();
    expect(historicalSessionPath(42)).toBe("/historical?batch=42");
  });

  it("maps one message, separated multiple messages, and Telegram export to one 1..N contract", () => {
    const single = parseIntakeText("#BTCUSDT LONG\nEntry: 100\nSL: 95\nTP1: 105", "PASTE");
    expect(single.items).toHaveLength(1);
    const multiple = parseIntakeText("signal one\n---\nupdate two", "PASTE");
    expect(multiple.items).toHaveLength(2);
    const exported = parseIntakeText(JSON.stringify({ id: -100123, messages: [{ id: 4, date: "2025-01-01T10:00:00+00:00", text: "#ETHUSDT SHORT" }] }), "TELEGRAM_EXPORT");
    expect(exported.sourceKind).toBe("TELEGRAM_EXPORT");
    expect(exported.items[0].sourceMessageId).toBe(4);
    expect(exported.items[0].sourceChatId).toBe(-100123);
  });
});


describe("Historical zero-result presentation", () => {
  afterEach(() => cleanup());

  it("shows Core no-change result explicitly in the batch inspector", () => {
    render(
      <IntakeBatchView
        batch={{
          id: 19,
          ref: "HB-000019",
          status: "REJECTED",
          source_kind: "MANUAL_ADMIN_IMPORT",
          total_records: 1,
          accepted_records: 0,
          rejected_records: 1,
          processed_count: 0,
          changed_count: 0,
          result_status: "NO_CHANGE",
          created_at: null,
          items: [],
        }}
        onRefresh={vi.fn()}
      />,
    );
    expect(screen.getByText("نتيجة: لا تغيير")).toBeTruthy();
    expect(screen.getByText(/عولج 0/)).toBeTruthy();
    expect(screen.getByText(/تغيّر 0/)).toBeTruthy();
  });
});
