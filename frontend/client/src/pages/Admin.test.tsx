import React from "react";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

let overviewState: Record<string, unknown>;
let readinessState: Record<string, unknown>;
let batchesState: Record<string, unknown>;
let operationsState: Record<string, unknown>;
let qualityState: Record<string, unknown>;
let ownerControlsState: Record<string, unknown>;
let inspectorDetail: Record<string, unknown> = {};
let inspectorReport: Record<string, unknown> = {};
const noopMutation = { isPending: false, mutate: vi.fn() };
let replayMutation = vi.fn();
let previewState: Record<string, unknown> = {};
const previewRead = vi.fn((_input: {batchId: number; page: number}, _options: {enabled: boolean}) => previewState);
const stableQuery = { isLoading: false, isError: false, isSuccess: true, data: { status: "HOLD", reasons: [], snapshot: { outbox_backlog: 0, owner_review_backlog: 0, replay_backlog: 0, sample_size: 0, replay_coverage_percent: 0, reviewed_attributions: 0, pending_attributions: 0 }, execution_controls: { auto_trade_enabled: false, trade_live_enabled: false }, observation: { elapsed_hours: 0, required_hours: 0 }, quality: { total_signals: 0, replay_coverage_percent: 0, reviewed_attributions: 0, excluded_signals: 0, verified_replay_events: 0, market_evidence_artifacts: 0, pending_attributions: 0 }, commercial_enabled: false } };

vi.mock("@/components/AnalystAssignment", () => ({ default: () => null }));
vi.mock("@/components/DashboardLayout", () => ({ default: ({ children }: { children: React.ReactNode }) => <main>{children}</main> }));
vi.mock("@/components/finance-ui", async () => ({ KpiCard: ({ label, value, change }: { label: string; value: string; change?: string }) => <div><span>{label}: {value}</span>{change ? <small>{change}</small> : null}</div>, PreviewNotice: () => <div>Preview</div>, SectionTitle: ({ title, action }: { title: string; action?: React.ReactNode }) => <div><h2>{title}</h2>{action}</div>, StatusPill: ({ value }: { value: string }) => <span>{value}</span>, qualifiedDisplayRef: (await vi.importActual<typeof import("@/lib/qualified-display-ref")>("@/lib/qualified-display-ref")).qualifiedDisplayRef }));
vi.mock("@/components/ui/button", () => ({ buttonVariants: () => "", Button: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => <button {...props}>{children}</button> }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), warning: vi.fn(), error: vi.fn() } }));
vi.mock("@/lib/trpc", () => ({ trpc: { capitalguard: { historicalIntakeDetail: { useQuery: () => inspectorDetail }, historicalIntakeReport: { useQuery: () => inspectorReport }, retryHistoricalReplay: { useMutation: () => noopMutation }, admin: { ownerControls: { useQuery: () => ownerControlsState }, setOwnerControl: { useMutation: () => noopMutation }, overview: { useQuery: () => overviewState }, historicalReviewBatches: { useQuery: () => batchesState }, operationsFeed: { useQuery: () => operationsState }, r5Readiness: { useQuery: () => stableQuery }, historicalTrustQuality: { useQuery: () => qualityState }, historicalTrustReadiness: { useQuery: () => readinessState }, previewHistoricalBatchReview: { useQuery: (input: {batchId: number; page: number}, options: {enabled: boolean}) => previewRead(input, options) }, reviewHistoricalBatch: { useMutation: () => noopMutation }, ingestHistoricalEvidence: { useMutation: () => noopMutation }, replayReviewedBatchFromBinance: { useMutation: () => ({ isPending: false, mutate: replayMutation }) } } } } }));

import Admin from "./Admin";

describe("Admin R4.1 Core read model", () => {
  afterEach(() => cleanup());
  beforeEach(() => { overviewState = {data:{users:0, channels:0, pendingReviews:0, connection:"ready"}}; readinessState = stableQuery; qualityState = stableQuery; batchesState = { isLoading: false, isError: false, isSuccess: true, data: [], refetch: vi.fn() }; replayMutation = vi.fn(); previewState = {}; previewRead.mockClear(); noopMutation.mutate.mockClear(); operationsState = { data: { events: [], summary: { critical: 0, warning: 0, total: 0 } }, refetch: vi.fn() }; ownerControlsState = { isLoading: false, isError: false, data: [{ key: "channel_audit", label: "تدقيق القناة", state: "open", toggleable: true, restricted_roles: ["analyst", "admin"], reason: "مفتوح للجميع" }, { key: "billing_and_execution", label: "الدفع والتنفيذ", state: "restricted", toggleable: false, restricted_roles: [], reason: "غير منفذة" }], refetch: vi.fn() }; });
  it("renders an explicit empty owner queue without fallback data", () => { render(<Admin />); expect(screen.getByText("لا توجد دفعات تاريخية مؤهلة للمراجعة حالياً.")).toBeTruthy(); });
  it("renders owner surface controls with state, reason and pause action", () => {
    render(<Admin />);
    expect(screen.getByText("قيود الأسطح بيد المالك")).toBeTruthy();
    expect(screen.getAllByText(/تدقيق القناة/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/مفتوح للجميع/).length).toBeGreaterThan(0);
    expect(screen.getAllByText("إيقاف عام بالسبب أعلاه").length).toBeGreaterThan(0);
    expect(screen.getByText(/لا يُفتح من هنا/)).toBeTruthy();
  });
  it("does not expose manual signal or UTC replay inputs", () => { render(<Admin />); expect(screen.queryByText(/signal_id|UTC|رقم السجل التاريخي/i)).toBeNull(); });
  it("uses independent source states for overview counts and never treats the channel placeholder as measured", () => {
    const goodOverview = overviewState.data;
    const goodBatches = batchesState;
    overviewState = {isLoading:true}; batchesState = {isLoading:true};
    const {rerender} = render(<Admin />);
    const cards = within(screen.getByRole("region", {name:"نظرة عامة على العمليات"}));
    expect(cards.getByText("المستخدمون: جارٍ التحميل")).toBeTruthy();
    expect(cards.getByText("مراجعات معلّقة: جارٍ التحميل")).toBeTruthy();
    expect(cards.getByText("فحص اتصال الخدمة: جارٍ التحقق")).toBeTruthy();
    overviewState = {isError:true,data:goodOverview}; batchesState = goodBatches;
    rerender(<Admin />);
    expect(cards.getByText("المستخدمون: غير متاح")).toBeTruthy();
    expect(cards.getByText("مراجعات معلّقة: 0")).toBeTruthy();
    expect(cards.getByText("فحص اتصال الخدمة: تعذّر التحقق")).toBeTruthy();
    overviewState = {data:goodOverview}; batchesState = {...goodBatches,isError:true};
    rerender(<Admin />);
    expect(cards.getByText("المستخدمون: 0")).toBeTruthy();
    expect(cards.getByText("فحص اتصال الخدمة: نجح الفحص")).toBeTruthy();
    expect(cards.getByText("مراجعات معلّقة: غير متاح")).toBeTruthy();
    overviewState = {...overviewState, fetchStatus:"paused"};
    rerender(<Admin />);
    expect(cards.getByText("المستخدمون: غير متاح")).toBeTruthy();
    expect(cards.getByText("القنوات: غير متاح")).toBeTruthy();
    expect(cards.queryByText("القنوات: 0")).toBeNull();
  });

  it("withholds coverage and gate status during loading or failure, then distinguishes an empty sample from a measured zero", () => {
    const refetch = vi.fn();
    const measured = {...stableQuery.data,status:"READY_FOR_OWNER_RELEASE",snapshot:{...stableQuery.data.snapshot,sample_size:4}};
    readinessState = {isLoading:true,isFetching:true};
    const {rerender} = render(<Admin />);
    const gate = within(screen.getByRole("region", {name:"بوابة اعتماد الثقة التاريخية"}));
    expect(gate.getByRole("status").textContent).toMatch(/جارٍ فحص/);
    expect(gate.queryByText(/حجم العينة|النشر موقوف|بانتظار قرار المالك/)).toBeNull();
    readinessState = {isError:true,data:measured,refetch}; rerender(<Admin />);
    expect(gate.getByRole("alert").textContent).toMatch(/لا يمكن اعتبار ذلك موافقة/);
    expect(gate.queryByText(/حجم العينة|بانتظار قرار المالك/)).toBeNull();
    fireEvent.click(gate.getByRole("button", {name:"إعادة القراءة"}));
    expect(refetch.mock.calls).toEqual([[{cancelRefetch:false}]]);
    expect(operationsState.refetch).not.toHaveBeenCalled();
    expect(noopMutation.mutate).not.toHaveBeenCalled();
    readinessState = stableQuery; rerender(<Admin />);
    expect(gate.getByText("حجم العينة: 0")).toBeTruthy();
    expect(gate.getByText("النشر موقوف")).toBeTruthy();
    expect(gate.getByText("نسبة الإشارات التي لها دليل سوق: لا عينة")).toBeTruthy();
    expect(gate.queryByText(/0%/)).toBeNull();
    readinessState = {data:measured}; rerender(<Admin />);
    expect(gate.getByText("نسبة الإشارات التي لها دليل سوق: 0%")).toBeTruthy();
    expect(gate.getByText("حجم العينة: 4 إشارة")).toBeTruthy();
    expect(gate.getByText("بانتظار قرار المالك")).toBeTruthy();
    readinessState = {data:{...measured,snapshot:{...measured.snapshot,replay_coverage_percent:undefined}}}; rerender(<Admin />);
    expect(gate.getByRole("alert")).toBeTruthy();
    expect(gate.queryByText(/0%|بانتظار قرار المالك/)).toBeNull();
  });

  it("does not turn an unavailable operations feed into zero counts and can retry without a write", () => {
    const refetch = vi.fn();
    const {rerender} = render(<Admin />);
    const feed = within(screen.getByRole("heading", {name:"سجل الأحداث التشغيلي"}).closest("section")!);
    expect(feed.getByText("حرج: 0")).toBeTruthy();
    operationsState = {...operationsState, isError:true, refetch};
    rerender(<Admin />);
    expect(feed.getByRole("alert").textContent).toMatch(/تعذر جلب سجل الأحداث/);
    expect(feed.queryByText(/حرج:|تحذير:|آخر 100 حدث:|لا توجد أحداث/)).toBeNull();
    fireEvent.click(feed.getByRole("button", {name:"إعادة القراءة"}));
    expect(refetch).toHaveBeenCalledWith({cancelRefetch:false});
    operationsState = {isFetching:true, refetch};
    rerender(<Admin />);
    expect(feed.getByRole("status")).toBeTruthy();
    expect(feed.queryByRole("button", {name:"إعادة القراءة"})).toBeNull();
    operationsState = {data:{events:[{id:1,severity:"critical",category:"Core",code:"LAB_ALERT",record_ref:"LAB-1",occurred_at:"2026-12-18T01:30:00Z"}],
      summary:{critical:1,warning:0,total:1}}, refetch};
    rerender(<Admin />);
    expect(feed.getByText("حرج: 1")).toBeTruthy();
    expect(feed.getByText(/حدث تشغيلي/)).toBeTruthy();
    expect(feed.queryByText(/رمز الإثبات/)).toBeNull();
    expect(feed.getByText("حرج")).toBeTruthy();
    expect(feed.queryByText(/CRITICAL/)).toBeNull();
    expect(noopMutation.mutate).not.toHaveBeenCalled();
    expect(replayMutation).not.toHaveBeenCalled();
  });

  it("withholds a historical quality judgment on failure and distinguishes no sample from measured zero coverage", () => {
    const refetch = vi.fn();
    const eligible = {...stableQuery.data,status:"EVIDENCE_READY",quality:{...stableQuery.data.quality,total_signals:4,replay_coverage_percent:25}};
    qualityState = {isLoading:true,isFetching:true,fetchStatus:"fetching"};
    const view = render(<Admin/>);
    const card = within(screen.getByRole("heading", {name:"جودة دليل الثقة التاريخية"}).closest("section")!);
    expect(card.getByRole("status").textContent).toMatch(/جارٍ تحميل تقرير جودة الدليل/);
    expect(card.queryByText(/إجمالي السجلات|إشارات مؤهلة/)).toBeNull();
    qualityState = {data:eligible,isError:true,fetchStatus:"idle",refetch};
    view.rerender(<Admin/>);
    expect(card.getByRole("alert").textContent).toMatch(/لا يمكن معرفة حالة الدليل/);
    expect(card.queryByText(/إجمالي السجلات|إشارات مؤهلة|25%/)).toBeNull();
    fireEvent.click(card.getByRole("button", {name:"إعادة القراءة"}));
    expect(refetch.mock.calls).toEqual([[{cancelRefetch:false}]]);
    expect(operationsState.refetch).not.toHaveBeenCalled();
    expect(noopMutation.mutate).not.toHaveBeenCalled();

    qualityState = {data:stableQuery.data,fetchStatus:"idle"};
    view.rerender(<Admin/>);
    expect(card.getByText("إجمالي السجلات: 0")).toBeTruthy();
    expect(card.getByText("نسبة الإشارات التي لها دليل سوق: لا عينة")).toBeTruthy();
    expect(card.getByText("لا إشارات مؤهلة في تقرير الجودة")).toBeTruthy();
    qualityState = {data:{...stableQuery.data,quality:{...stableQuery.data.quality,total_signals:4}},fetchStatus:"idle"};
    view.rerender(<Admin/>);
    expect(card.getByText("نسبة الإشارات التي لها دليل سوق: 0%")).toBeTruthy();

    qualityState = {data:eligible,fetchStatus:"idle"};
    view.rerender(<Admin/>);
    expect(card.getByText("نسبة الإشارات التي لها دليل سوق: 25%")).toBeTruthy();
    expect(card.getByText("توجد إشارات مؤهلة في تقرير الجودة")).toBeTruthy();
    qualityState = {data:{status:"HOLD",quality:{total_signals:0}},fetchStatus:"idle",refetch};
    view.rerender(<Admin/>);
    expect(card.getByRole("alert")).toBeTruthy();
    expect(card.queryByText(/إشارات مؤهلة|إجمالي السجلات/)).toBeNull();
  });

  it("shows Replay only for an EVIDENCE_INGESTED batch and sends only its batchId", () => {
    batchesState = { isLoading: false, isError: false, isSuccess: true, refetch: vi.fn(), data: [
      { id: 7, ref: "HB-000007", status: "EVIDENCE_INGESTED", source_kind: "FORWARD", total_records: 1, accepted_records: 1, rejected_records: 0, replay_ready: true, replay_signal_count: 1, replay_block_reason: null },
      { id: 9, ref: "HB-000009", status: "EVIDENCE_INGESTED", source_kind: "FORWARD", total_records: 1, accepted_records: 1, rejected_records: 0, replay_ready: true, replay_signal_count: 1, replay_block_reason: null },
    ] };
    render(<Admin />);
    expect(screen.getAllByRole("button", { name: /^تشغيل المحاكاة التاريخية \(1\)$/ })).toHaveLength(2);
    fireEvent.click(screen.getAllByRole("button", { name: /^تشغيل المحاكاة التاريخية \(1\)$/ })[1]);
    expect(replayMutation).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /تأكيد تشغيل المحاكاة التاريخية/ }));
    expect(replayMutation).toHaveBeenCalledWith({ batchId: 9 });
    expect(screen.getAllByRole("button", { name: "جارٍ تشغيل المحاكاة التاريخية…" })).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: /^تشغيل المحاكاة التاريخية \(1\)$/ })).toHaveLength(1);
  });
  it("shows the exact approval snapshot from Core and confirms only what is visible", () => {
    const batch = { id: 17, ref: "HIMP-000017", status: "DRY_RUN", source_kind: "FORWARD", total_records: 2, accepted_records: 1, rejected_records: 1 };
    batchesState.data = [batch];
    const snapshot = "a".repeat(64);
    previewState = { data: { ...batch, can_approve: true, snapshot, page: 0, page_count: 1, receipt_ids: [40], contents: [
      { id: 40, status: "STAGED", raw_text: "BTCUSDT fixture", source_message_id: 76 },
      { id: 41, status: "DUPLICATE", raw_text: "Duplicate fixture", source_message_id: 77 },
    ] } };
    render(<Admin />);
    fireEvent.click(screen.getByRole("button", { name: "اعتماد" }));
    expect(screen.getByRole("alertdialog")).toBeTruthy();
    expect(screen.getByText("BTCUSDT fixture")).toBeTruthy();
    expect(screen.getByText(/لا يشمله الاعتماد/)).toBeTruthy();
    expect(noopMutation.mutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /تأكيد اعتماد الدفعة/ }));
    expect(noopMutation.mutate).toHaveBeenCalledWith(expect.objectContaining({ batchId: 17, reviewedSnapshot: snapshot }));
  });
  it.each([
    ["REJECTED", "raw_text exceeds 50000 characters; item not read", "النص أطول من خمسين ألف حرف، لذلك لم يُقرأ. قسّمه إلى رسائل أقصر."],
    ["DUPLICATE", "Duplicate content within intake batch", "المحتوى مكرر داخل الدفعة نفسها، فلم يُسجّل مرة أخرى."],
    ["REJECTED_ORIGIN", "Missing or hidden channel origin", "لم يُسجّل هذا العنصر. راجع محتواه ومصدره."],
    ["REJECTED", "PRIVATE_DIAGNOSTIC", "لم يُسجّل هذا العنصر. راجع محتواه ومصدره."],
  ])("localizes the %s row without including it in the original approval snapshot (%s)", (status, raw, expected) => {
    const batch = { id: 17, ref: "HIMP-000017", status: "REVIEW_REQUIRED", source_kind: "MANUAL_ADMIN_IMPORT", total_records: 2, accepted_records: 1, rejected_records: 1 };
    batchesState.data = [batch];
    const snapshot = "a".repeat(64);
    previewState = { data: { ...batch, can_approve: true, snapshot, page: 0, page_count: 1, receipt_ids: [40], contents: [
      { id: 40, status: "STAGED", raw_text: "Fixture accepted", rejection_reason: null },
      { id: 41, status, raw_text: "Fixture not included", rejection_reason: raw },
    ] } };
    render(<Admin />);
    fireEvent.click(screen.getByRole("button", { name: "اعتماد" }));
    const dialog = within(screen.getByRole("alertdialog"));
    const included = within(dialog.getByText("Fixture accepted").closest("li")!);
    const excluded = within(dialog.getByText("Fixture not included").closest("li")!);
    expect(included.getByText(/يشمله الاعتماد/)).toBeTruthy();
    expect(included.queryByText(expected)).toBeNull();
    expect(excluded.getByText(/لا يشمله الاعتماد/)).toBeTruthy();
    expect(excluded.getByText(expected)).toBeTruthy();
    expect(excluded.queryByText(raw)).toBeNull();
    expect(noopMutation.mutate).not.toHaveBeenCalled();
    fireEvent.click(dialog.getByRole("button", { name: "تأكيد اعتماد الدفعة" }));
    expect(noopMutation.mutate).toHaveBeenCalledTimes(1);
    expect(noopMutation.mutate).toHaveBeenCalledWith(expect.objectContaining({ batchId: 17, approved: true, reviewedSnapshot: snapshot }));
  });
  it("requires every page of the same snapshot before enabling approval", () => {
    const batch = { id: 18, ref: "HIMP-000018", status: "DRY_RUN", source_kind: "FORWARD", total_records: 11, accepted_records: 11, rejected_records: 0 };
    batchesState.data = [batch];
    const a = "a".repeat(64), b = "b".repeat(64);
    const show = (page: number, snapshot: string) => { previewState = { data: { ...batch, page, snapshot, page_count: 2, can_approve: true, receipt_ids: [41, 42], contents: [{ id: 41 + page, status: "STAGED", raw_text: `Fixture page ${page + 1}` }] } }; };
    show(0, a);
    const view = render(<Admin />);
    fireEvent.click(screen.getByRole("button", { name: "اعتماد" }));
    const confirm = () => screen.getByRole("button", { name: /تأكيد اعتماد الدفعة/ }) as HTMLButtonElement;
    expect(confirm().disabled).toBe(true);
    show(1, b);
    fireEvent.click(screen.getByRole("button", { name: "التالية" }));
    view.rerender(<Admin />);
    expect(screen.getByText("Fixture page 2")).toBeTruthy();
    expect(confirm().disabled).toBe(true);
    expect(noopMutation.mutate).not.toHaveBeenCalled();
    show(0, b);
    fireEvent.click(screen.getByRole("button", { name: "السابقة" }));
    view.rerender(<Admin />);
    expect(confirm().disabled).toBe(false);
    fireEvent.click(confirm());
    expect(noopMutation.mutate).toHaveBeenCalledWith(expect.objectContaining({ batchId: 18, approved: true, reviewedSnapshot: b }));
  });
  it("retries the same failed review page without crediting a mismatched page or sending a decision", () => {
    const batch = { id: 19, ref: "HIMP-000019", status: "DRY_RUN", source_kind: "FORWARD", total_records: 2, accepted_records: 2, rejected_records: 0 };
    const snapshot = "a".repeat(64);
    const refetch = vi.fn();
    const payload = (page: number) => ({...batch, page, snapshot, page_count: 2, can_approve: true,
      receipt_ids: [41, 42], contents: [{id: 41 + page, status: "STAGED", raw_text: `Fixture page ${page + 1}`}]});
    batchesState.data = [batch];
    previewState = {data: payload(0), refetch};
    const view = render(<Admin />);
    fireEvent.click(screen.getByRole("button", {name:"اعتماد"}));
    const dialog = within(screen.getByRole("alertdialog"));
    const confirm = dialog.getByRole("button", {name:"تأكيد اعتماد الدفعة"}) as HTMLButtonElement;
    expect(dialog.getByText("Fixture page 1")).toBeTruthy();
    expect(confirm.disabled).toBe(true);
    fireEvent.click(dialog.getByRole("button", {name:"التالية"}));
    expect(dialog.queryByText("Fixture page 1")).toBeNull(); // old response for page 1 must not masquerade as page 2
    expect(confirm.disabled).toBe(true);
    previewState = {isError: true, refetch};
    view.rerender(<Admin />);
    expect(dialog.getByRole("alert").textContent).toMatch(/لم يُرسل أي قرار/);
    fireEvent.click(dialog.getByRole("button", {name:"إعادة القراءة"}));
    expect(refetch.mock.calls).toEqual([[{cancelRefetch:false}]]);
    expect(previewRead).toHaveBeenLastCalledWith({batchId:19, page:1}, {enabled:true, refetchOnWindowFocus:true});
    expect(confirm.disabled).toBe(true);
    previewState = {isFetching: true, refetch};
    view.rerender(<Admin />);
    expect(dialog.getByRole("status").textContent).toMatch(/جارٍ تحميل/);
    expect(dialog.queryByRole("button", {name:"إعادة القراءة"})).toBeNull();
    previewState = {data: payload(1), refetch};
    view.rerender(<Admin />);
    expect(dialog.getByText("Fixture page 2")).toBeTruthy();
    expect(confirm.disabled).toBe(false); // page 1 was seen under the same snapshot
    expect(noopMutation.mutate).not.toHaveBeenCalled();
    expect(replayMutation).not.toHaveBeenCalled();
  });
  it("does not offer Binance replay when Core has no reviewed signals", () => { batchesState = { isLoading: false, isError: false, isSuccess: true, refetch: vi.fn(), data: [{ id: 52, ref: "HB-000052", status: "EVIDENCE_INGESTED", source_kind: "FORWARD", total_records: 1, accepted_records: 1, rejected_records: 0, replay_ready: false, replay_signal_count: 0, replay_block_reason: "HISTORICAL_REPLAY_NOT_READY" }] }; render(<Admin />); expect(screen.queryByRole("button", { name: /^تشغيل المحاكاة التاريخية \(1\)$/ })).toBeNull(); expect(screen.getByText("بانتظار تجهيز إشارات المراجعة")).toBeTruthy(); });
  it("renders an explicit Core error for the owner queue", () => { batchesState = { isLoading: false, isError: true, isSuccess: false, data: undefined, refetch: vi.fn() }; render(<Admin />); expect(screen.getByText("تعذر جلب طابور المراجعة. لم تُعرض أي بيانات بديلة؛ راجع الاتصال وصلاحية المالك ثم أعد المحاولة.")).toBeTruthy(); });
  it("renders an explicit Core loading state for the owner queue", () => { batchesState = { isLoading: true, isError: false, isSuccess: false, data: undefined, refetch: vi.fn() }; render(<Admin />); expect(screen.getByText("جارٍ تحميل طابور المراجعة…")).toBeTruthy(); });
});


describe("Historical Inspector interaction", () => {
  afterEach(() => { cleanup(); inspectorDetail = {}; inspectorReport = {}; });
  it("opens the inspector and gives visible feedback when clicked", () => {
    batchesState = {
      isLoading: false,
      isError: false,
      isSuccess: true,
      refetch: vi.fn(),
      data: [{
        id: 64,
        ref: "HIMP-000064",
        status: "EVIDENCE_INGESTED",
        source_kind: "TELEGRAM_FORWARD",
        total_records: 1,
        accepted_records: 1,
        rejected_records: 0,
        replay_ready: false,
        replay_signal_count: 0,
        replay_block_reason: "HISTORICAL_REPLAY_NOT_READY",
      }],
    };
    render(<Admin />);
    fireEvent.click(screen.getByRole("button", { name: "استعراض الاستخراج" }));
    expect(screen.getByRole("button", { name: "النتائج مفتوحة أدناه" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "ما الذي استخرجه النظام؟" })).toBeTruthy();
    expect(screen.getByText("تعذر تحميل تفاصيل هذه الدفعة. لم تُعرض بيانات بديلة.")).toBeTruthy();
  });

  it("keeps the owner inspector bound to the selected batch and retries only the unavailable read", () => {
    const batch = {id:71,ref:"OWNER-EXACT-71",status:"REPLAYED",source_kind:"FORWARD",total_records:1,accepted_records:1,rejected_records:0,processed_count:1,changed_count:0,result_status:"NO_CHANGE",items:[]};
    const detailRefetch = vi.fn(), reportRefetch = vi.fn();
    batchesState = {isSuccess:true,data:[batch]};
    inspectorDetail = {data:{batch:{...batch,ref:"OWNER-WRONG-71"}}, refetch:detailRefetch};
    inspectorReport = {data:{report:{batch_id:72,batch_ref:batch.ref,counts:{evidence_records:99},next_action:"REPLAY_REVIEW"}}, refetch:reportRefetch};
    const view = render(<Admin/>);
    fireEvent.click(screen.getByRole("button", {name:"استعراض الاستخراج"}));
    const inspector = within(screen.getByRole("heading", {name:"ما الذي استخرجه النظام؟"}).closest("section")!);
    expect(inspector.queryByText("OWNER-WRONG-71")).toBeNull();
    fireEvent.click(inspector.getByRole("button", {name:"إعادة القراءة"}));
    expect(detailRefetch).toHaveBeenCalledWith({cancelRefetch:false});
    expect(reportRefetch).not.toHaveBeenCalled();
    inspectorDetail = {data:{batch},refetch:detailRefetch};
    view.rerender(<Admin/>);
    expect(inspector.getByText(/نتيجة الدفعة التاريخية/)).toBeTruthy();
    expect(inspector.queryByText(batch.ref)).toBeNull();  // F: no batch ref on the face
    expect(inspector.queryByText("سجلات الأدلة: 99")).toBeNull();
    fireEvent.click(inspector.getByRole("button", {name:"إعادة القراءة"}));
    expect(reportRefetch).toHaveBeenCalledWith({cancelRefetch:false});
    expect(detailRefetch).toHaveBeenCalledOnce();
    inspectorReport = {...inspectorReport,data:{report:{batch_id:71,batch_ref:"OWNER-WRONG-71",counts:{evidence_records:99},next_action:"REPLAY_REVIEW"}}};
    view.rerender(<Admin/>);
    expect(inspector.queryByText("سجلات الأدلة: 99")).toBeNull();
    inspectorReport = {...inspectorReport,data:{report:{batch_id:71,batch_ref:batch.ref,counts:{evidence_records:2},next_action:"REPLAY_REVIEW"}}};
    view.rerender(<Admin/>);
    expect(inspector.getByText("سجلات الأدلة: 2")).toBeTruthy();
    expect(noopMutation.mutate).not.toHaveBeenCalled();
    expect(replayMutation).not.toHaveBeenCalled();

  });
});
