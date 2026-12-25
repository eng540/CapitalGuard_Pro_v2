import { channelAuditCopy as channelCopy } from "@shared/arabic-user-copy.generated";
import React from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

let historicalState: Record<string, unknown>;
let identityState: Record<string, unknown>;
let intakeListState: Record<string, unknown>;
let intakeDetailState: Record<string, unknown>;
const submit = vi.fn();
const readDelivery = vi.fn();
const outcome = vi.fn();
const retryReplay = vi.fn();
const correctItem = vi.fn();
const correctionHandlers = vi.fn();
const channelAuditStatusRead = vi.hoisted(() => vi.fn(() => ({ data: { audit: null } })));
let intakeReportState: Record<string, unknown>;
const detailRead = vi.fn((_input: {batchId:number}, _options: {enabled:boolean}) => intakeDetailState);
const reportRead = vi.fn((_input: {batchId:number}, _options: {enabled:boolean}) => intakeReportState);

vi.mock("@/components/DashboardLayout", () => ({ default: ({ children }: { children: React.ReactNode }) => <main>{children}</main> }));
vi.mock("@/components/finance-ui", () => ({
  SectionTitle: ({ title, action }: { title: string; action?: React.ReactNode }) => <header><h2>{title}</h2>{action}</header>,
  StatusPill: ({ value, label }: { value: string; label?: string }) => <span>{label ?? value}</span>,
}));
vi.mock("@/components/ui/button", () => ({ Button: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => <button {...props}>{children}</button> }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));
vi.mock("@/lib/trpc", () => ({ trpc: { useUtils: () => ({ client: { capitalguard: { analyst: { recommendationPublication: { query: readDelivery } } } } }), auth: { me: { useQuery: () => identityState } }, capitalguard: {
  historicalWallet: { useQuery: () => historicalState },
  channelAudit: {
    start: { useMutation: () => ({ isPending: false }) },
    publicStatus: { useQuery: channelAuditStatusRead },
    forwardList: { useQuery: () => ({}) }, forwardStatus: { useQuery: () => ({}) },
  },
  historicalIntakeOutcome: { useMutation: () => ({ mutateAsync: outcome }) },
  historicalIntakeList: { useQuery: () => intakeListState },
  historicalIntake: { useMutation: () => ({ isPending: false, mutateAsync: submit }) },
  historicalCorrectItem: { useMutation: (handlers: unknown) => { correctionHandlers(handlers); return { isPending: false, mutate: correctItem }; } },
  historicalIntakeDetail: { useQuery: (input: {batchId:number}, options: {enabled:boolean}) => detailRead(input, options) },
  historicalIntakeReport: { useQuery: (input: {batchId:number}, options: {enabled:boolean}) => reportRead(input, options) },
  retryHistoricalReplay: { useMutation: () => ({ isPending: false, mutate: retryReplay }) },
} } }));

import Historical, { parseIntakeFiles, parseIntakeText } from "./Historical";
import { toast } from "sonner";
import { replayEventCopy } from "@shared/arabic-user-copy.generated";
import { IntakeBatchView } from "@/components/ForwardResultsInspector";
import { historicalIntakeAttempts } from "@/lib/historical-intake-attempt";
import { historicalSessionPath, readBatchIdFromLocation } from "@/lib/historical-session";

describe("Historical R4.1 Core read model and 1..N intake", () => {
  afterEach(() => cleanup());

  beforeEach(() => {
    submit.mockReset(); readDelivery.mockReset();
    detailRead.mockClear(); reportRead.mockClear(); channelAuditStatusRead.mockClear();
    retryReplay.mockClear();
    outcome.mockReset();
    outcome.mockResolvedValue({ state: "NOT_VISIBLE" });
    submit.mockResolvedValue({ batch: { id: 42, ref: "W5-42", result_status: "NO_CHANGE" } });
    sessionStorage.clear();
    window.history.replaceState(null, "", "/historical");
    identityState = { data: {openId: "fixture-owner"} };
    historicalState = { isLoading: false, isError: false, data: { as_of: "2026-08-23T00:00:00Z", items: [] } };
    intakeListState = { isLoading: false, isError: false, data: { batches: [] } };
    intakeDetailState = { isLoading: false, isError: false, data: undefined };
    intakeReportState = { isLoading: false, isError: false, data: undefined, refetch: vi.fn() };
  });

  it("withdraws audit reads when identity verification fails with a cached openId", () => {
    historicalState = {isFetchedAfterMount: true, data: {as_of: "2026-12-18T08:30:00Z", items: [], channel_audit_enabled: true}};
    const view = render(<Historical />);
    expect(screen.getByRole("button", {name:"سجل تدقيقاتي المحفوظة"})).toBeTruthy();
    expect(channelAuditStatusRead).toHaveBeenCalledTimes(1);
    identityState = {...identityState, isError: true};
    view.rerender(<Historical />);
    expect(screen.queryByRole("button", {name:"سجل تدقيقاتي المحفوظة"})).toBeNull();
    expect(channelAuditStatusRead).toHaveBeenCalledTimes(1);
  });

  it("does not mount or query the channel audit until the existing Historical read freshly says enabled", () => {
    const source = { as_of: "2026-12-18T08:30:00Z", items: [] };
    historicalState = { isFetchedAfterMount: true, data: { ...source, channel_audit_enabled: false, channel_audit_restriction_reason: "صيانة معلنة من المالك" } };
    const view = render(<Historical />);
    expect(screen.queryByRole("group", {name: "مصدر التدقيق"})).toBeNull();
    expect(screen.getByText(/تدقيق القنوات العامة غير مفعّل الآن/)).toBeTruthy();
    expect(screen.getByText(/السبب المعلن: صيانة معلنة من المالك/)).toBeTruthy();
    expect(channelAuditStatusRead).not.toHaveBeenCalled();
    for (const state of [
      { isFetchedAfterMount: true, data: source },
      { isFetchedAfterMount: false, data: { ...source, channel_audit_enabled: true } },
      { isFetchedAfterMount: true, isError: true, data: { ...source, channel_audit_enabled: true } },
      { isFetchedAfterMount: true, fetchStatus: "paused", data: { ...source, channel_audit_enabled: true } },
    ]) {
      historicalState = state;
      view.rerender(<Historical />);
      expect(screen.queryByText(/تدقيق القنوات العامة غير مفعّل الآن/)).toBeNull();
      expect(channelAuditStatusRead).not.toHaveBeenCalled();
    }
    historicalState = { isFetchedAfterMount: true, data: { ...source, channel_audit_enabled: true } };
    view.rerender(<Historical />);
    expect(screen.getByRole("group", {name: "مصدر التدقيق"})).toBeTruthy();
    expect(channelAuditStatusRead).toHaveBeenCalledTimes(1);
    historicalState = { isFetchedAfterMount: true, data: { ...source, channel_audit_enabled: false } };
    view.rerender(<Historical />);
    expect(screen.queryByRole("group", {name: "مصدر التدقيق"})).toBeNull();
    expect(channelAuditStatusRead).toHaveBeenCalledTimes(1);
  });

  it("renders an explicit empty state instead of historical fallback data", () => {
    render(<Historical />);
    expect(screen.getByText("لا توجد إشارات تاريخية منسوبة إلى هذا الحساب حالياً.")).toBeTruthy();
    expect(screen.queryByText("REC-DEMO")).toBeNull();
  });

  it("renders explicit Core loading and error states", () => {
    historicalState = { isLoading: true, isError: false, data: undefined };
    const first = render(<Historical />);
    expect(screen.getByText("جارٍ تحميل سجل المتابعة التاريخي…")).toBeTruthy();
    first.unmount();
    historicalState = { isLoading: false, isError: true, data: undefined };
    render(<Historical />);
    expect(screen.getByText("تعذر تحميل سجل المتابعة التاريخي. أعد القراءة للمحاولة مرة أخرى.")).toBeTruthy();
  });

  it.each([false,true])("does not treat a paused retained ledger as current (prior rows: %s)", (hadRows) => {
    const rows = hadRows ? [{public_ref:"HIST-RETAINED",asset:"BTCUSDT",side:"LONG",status:"HISTORICAL",trust_tier:"VERIFIED",eligible_for_ranking:false,decision_timestamp:null}] : [];
    const prior = {as_of:"2026-12-18T08:30:00Z",items:rows};
    const current = {as_of:"2026-12-18T08:40:00Z",items:[{public_ref:"HIST-CONFIRMED",asset:"ETHUSDT",side:"SHORT",status:"HISTORICAL",trust_tier:"VERIFIED",eligible_for_ranking:false,decision_timestamp:null}]};
    const refetch = vi.fn();
    historicalState = {fetchStatus:"idle",data:prior,refetch};
    const view = render(<Historical/>);
    const ledger = within(screen.getByRole("heading",{name:"سجل المتابعة التاريخي"}).closest("section")!);
    expect(ledger.getByText(/وقت تحديث السجل/)).toBeTruthy();
    historicalState = {...historicalState,fetchStatus:"paused"};view.rerender(<Historical/>);
    expect(ledger.queryByText(/وقت تحديث السجل/)).toBeNull();
    expect(ledger.queryAllByText("HIST-RETAINED")).toHaveLength(0);
    expect(ledger.queryByText(/لا توجد إشارات تاريخية/)).toBeNull();
    expect(ledger.getByRole("status").textContent).toContain("قراءة السجل التاريخي متوقفة مؤقتاً");
    expect(ledger.queryByRole("button",{name:"إعادة القراءة"})).toBeNull();
    historicalState = {...historicalState,fetchStatus:"fetching",isFetching:true};view.rerender(<Historical/>);
    expect(ledger.getByRole("status").textContent).toContain("جارٍ تحميل سجل المتابعة التاريخي");
    expect(ledger.queryByText(/وقت تحديث السجل/)).toBeNull();
    expect(ledger.queryAllByText("HIST-RETAINED")).toHaveLength(0);
    historicalState = {fetchStatus:"idle",isError:true,data:prior,refetch};view.rerender(<Historical/>);
    fireEvent.click(ledger.getByRole("button",{name:"إعادة القراءة"}));
    expect(refetch).toHaveBeenCalledWith({cancelRefetch:false});
    historicalState = {fetchStatus:"idle",data:current,refetch};view.rerender(<Historical/>);
    expect(ledger.getAllByText("HIST-CONFIRMED")).toHaveLength(2);
    expect(ledger.getByText(/وقت تحديث السجل/)).toBeTruthy();
    expect(ledger.queryAllByText("HIST-RETAINED")).toHaveLength(0);
    expect(submit).not.toHaveBeenCalled();expect(retryReplay).not.toHaveBeenCalled();
  });

  it("shows Arabic directions and distinct recorded decision and ledger update times on both layouts", () => {
    const asOf = "2026-12-18T08:30:00.123456Z";
    const recorded = "2026-12-17T10:05:00+00:00";
    const row = { asset: "BTCUSDT", status: "HISTORICAL", trust_tier: "VERIFIED", eligible_for_ranking: false };
    historicalState = { isLoading: false, isError: false, data: { as_of: asOf, items: [
      { ...row, public_ref: "HIST-A", side: "LONG", decision_timestamp: recorded },
      { ...row, public_ref: "HIST-B", side: "SHORT", decision_timestamp: null },
      { ...row, public_ref: "HIST-C", side: "NEW_SIDE", decision_timestamp: "2026-02-31T10:05:00Z" },
    ] } };
    const { container, rerender } = render(<Historical/>);
    const ledger = screen.getByRole("heading", {name:"سجل المتابعة التاريخي"}).closest("section")!;
    const card = (ref: string) => within(within(ledger).getAllByText(ref).find(el => el.closest("article"))!.closest("article")!);
    const tableRow = (ref: string) => within(within(ledger).getAllByText(ref).find(el => el.closest("tr"))!.closest("tr")!);
    const formatted = new Date(recorded).toLocaleString("en-GB", {timeZone: "Asia/Aden", hourCycle: "h23"});
    expect(card("HIST-A").getByText(/BTCUSDT · شراء/)).toBeTruthy();
    expect(tableRow("HIST-A").getByText(/LONG|شراء/)).toBeTruthy();
    expect(card("HIST-B").getByText(/BTCUSDT · بيع/)).toBeTruthy();
    expect(tableRow("HIST-B").getByText("بيع")).toBeTruthy();
    expect(card("HIST-C").getByText(/اتجاه غير معروف/)).toBeTruthy();
    expect(tableRow("HIST-C").getByText("اتجاه غير معروف")).toBeTruthy();
    expect(card("HIST-A").getByText(formatted).getAttribute("datetime")).toBe(recorded);
    expect(tableRow("HIST-A").getByText(formatted).getAttribute("datetime")).toBe(recorded);
    expect(within(ledger).getByText(new Date(asOf).toLocaleString("en-GB", {timeZone: "Asia/Aden", hourCycle: "h23"})).getAttribute("datetime")).toBe(asOf);
    for (const ref of ["HIST-B", "HIST-C"]) {
      expect(card(ref).getByText("وقت القرار المسجّل: غير متاح")).toBeTruthy();
      expect(tableRow(ref).getByText("غير متاح")).toBeTruthy();
    }
    expect(container.textContent).not.toMatch(/Invalid Date|NEW_SIDE/);
    for (const bad of [undefined, "0", "not-a-time"]) {
      historicalState = { isLoading: false, isError: false, data: { as_of: bad, items: [] } };
      rerender(<Historical/>);
      expect(screen.getByText("وقت تحديث السجل: غير متاح")).toBeTruthy();
    }
    expect(container.textContent).not.toMatch(/Invalid Date|NEW_SIDE/);
    expect(submit).not.toHaveBeenCalled();
    expect(outcome).not.toHaveBeenCalled();
    expect(retryReplay).not.toHaveBeenCalled();
  });

  it("shows extracted fields and explains what Core did for a single message", () => {
    intakeDetailState = { isLoading: false, isError: false, data: { batch: { id: 7, ref: "HB-000007", status: "REVIEW_REQUIRED", source_kind: "MANUAL_ADMIN_IMPORT", total_records: 1, accepted_records: 1, rejected_records: 0, created_at: "2026-08-26T12:00:00Z", items: [{ id: 1, order: 1, item_key: "item-1", status: "STAGED", semantic_status: "SUCCESS", parse_status: "PARSED", source_verification: "UNVERIFIED", source_timestamp: "2026-08-26T11:55:00Z", raw_text: "#BTCUSDT LONG Entry 100 SL 95 TP1 105", missing_fields: [], conflicting_fields: [], canonical: { asset: "BTCUSDT", side: "LONG", entry: 100, stop_loss: 95, targets: [{ price: 105, close_percent: 100 }] }, rejection_reason: null }] } } };
    intakeReportState = { isLoading: false, isError: false, data: { report: { counts: { evidence_records: 1, historical_signals: 1, replay_events: 2, verified_replay_events: 0 }, readiness: { commercial_enabled: false }, next_action: "REPLAY_REVIEW", signals: [{ public_ref: "HIST-TIMELINE-0001", asset: "BTCUSDT", side: "LONG", status: "IMPORTED", confidence_score: "0", events: 2, verified_events: 0, lifecycle_status: "AMBIGUOUS", last_event: "TP1", timeline: [{ event_type: "ACTIVATED", event_timestamp: "2025-01-01T10:01:00Z", replay_status: "UNVERIFIED" }, { event_type: "TP1", event_timestamp: "2025-01-01T10:02:00Z", replay_status: "AMBIGUOUS", price: "110" }] }] } }, refetch: vi.fn() };
    const view = render(<IntakeBatchView batch={(intakeDetailState.data as { batch: Parameters<typeof IntakeBatchView>[0]["batch"] }).batch} report={(intakeReportState.data as { report: Parameters<typeof IntakeBatchView>[0]["report"] }).report} onRefresh={vi.fn()} />);
    expect(view.getByText("ماذا عمل النظام؟")).toBeTruthy();
    expect(view.getByText("عرض البيانات المستخرجة")).toBeTruthy();
    expect(view.getByText(/لا يتم إنشاء توصية أو صفقة حية/)).toBeTruthy();
    expect(view.getByText(/نتيجة غامضة/)).toBeTruthy();
    expect(view.getByText("سجل أحداث المحاكاة")).toBeTruthy();
    expect(view.getByText("بطاقة يدوية موثقة")).toBeTruthy();
  });

  it("puts gaps and sample coverage ahead of evidence, keeps uncertain events conditional and only uses the existing retry", () => {
    const batch: Parameters<typeof IntakeBatchView>[0]["batch"] = {id: 7, ref: "HB-LAB-7", status: "REPLAYED", source_kind: "MANUAL_ADMIN_IMPORT", total_records: 1, accepted_records: 1, rejected_records: 0, processed_count: 1, changed_count: 0, result_status: "NO_CHANGE", created_at: null, items: []};
    const report = {counts: {}, readiness: {}, next_action: "REPORT_READY", signals: [{public_ref:"REC-LAB-1", asset:"BTCUSDT", receipt_id: 57, replay_status:"REPLAY_PARTIAL", coverage_status:"GAPPED", coverage_ratio:"0.68", lifecycle_status:"NOT_ACTIVATED", events:1, verified_events:0, timeline:[{event_type:"TP1",replay_status:"INFERRED",event_timestamp:"2026-12-17T13:15:00Z",price:"110"}]}]};
    const refresh = vi.fn();
    const { rerender } = render(<IntakeBatchView batch={batch} report={report} onRefresh={refresh}/>);
    const card = within(screen.getByRole("article", {name:"محاكاة BTCUSDT"}));
    expect(card.getByText("نتيجة المحاكاة التاريخية ليست نهائية")).toBeTruthy();
    expect(card.getByText("توجد فترات بلا بيانات أسعار")).toBeTruthy();
    expect(card.getByRole("meter").getAttribute("aria-valuetext")).toBe("68%");
    const inferred = within(card.getByRole("listitem"));
    expect(inferred.getByText(replayEventCopy.targets["1"])).toBeTruthy();
    expect(inferred.getByText(replayEventCopy.proof.INFERRED)).toBeTruthy();
    expect(inferred.queryByText(replayEventCopy.proof.VERIFIED)).toBeNull();
    expect(inferred.getByText(replayEventCopy.proof.INFERRED).compareDocumentPosition(inferred.getByText(replayEventCopy.targets["1"])) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(card.getByText(replayEventCopy.heading).parentElement?.hasAttribute("open")).toBe(true);
    expect(card.queryByText(/GAPPED|INFERRED|لم يتفعّل تاريخيًا/)).toBeNull();
    expect(retryReplay).not.toHaveBeenCalled();
    fireEvent.click(card.getByRole("button", {name:"إعادة جلب البيانات والمحاكاة"}));
    expect(retryReplay).toHaveBeenCalledTimes(1);
    expect(retryReplay).toHaveBeenCalledWith({receiptId:57});
    expect(refresh).not.toHaveBeenCalled();
    rerender(<IntakeBatchView batch={batch} report={{...report, signals:[{...report.signals[0], receipt_id: false, coverage_status:"UNAVAILABLE", coverage_ratio:null}]}} onRefresh={refresh}/>);
    expect(card.getByText("لا تتوفر بيانات أسعار تغطي الفترة المطلوبة")).toBeTruthy();
    expect(within(card.getByRole("region", {name:"نتيجة المحاكاة التاريخية ليست نهائية"})).getByText("غير متاحة")).toBeTruthy();
    expect(card.queryByRole("meter")).toBeNull();
    expect(card.queryByRole("button", {name:"إعادة جلب البيانات والمحاكاة"})).toBeNull();
  });

  it("does not turn complete candle coverage into a definitive replay outcome when an event is ambiguous", () => {
    const batch: Parameters<typeof IntakeBatchView>[0]["batch"] = {id: 7, ref: "HB-LAB-7", status: "REPLAYED", source_kind: "MANUAL_ADMIN_IMPORT", total_records: 1, accepted_records: 1, rejected_records: 0, processed_count: 1, changed_count: 0, result_status: "NO_CHANGE", created_at: null, items: []};
    const signal = {public_ref:"REC-LAB-1", asset:"BTCUSDT", receipt_id: 57, replay_status:"COMPLETED_UNVERIFIABLE", coverage_status:"FULL", coverage_ratio:1, lifecycle_status:"AMBIGUOUS", events:1, verified_events:0, timeline:[{event_type:"SL",replay_status:"AMBIGUOUS",event_timestamp:"2026-12-17T13:15:00Z"}]};
    const report = {counts:{},readiness:{},next_action:"REPORT_READY",signals:[signal]};
    const { rerender } = render(<IntakeBatchView batch={batch} report={report} onRefresh={vi.fn()}/>);
    const card = within(screen.getByRole("article", {name:"محاكاة BTCUSDT"}));
    expect(card.getByText("تعذر حسم نتيجة المحاكاة")).toBeTruthy();
    expect(card.getByRole("meter").getAttribute("aria-valuetext")).toBe("100%");
    expect(card.queryByText(/اكتملت جولة|تحقق وقف الخسارة/)).toBeNull();
    rerender(<IntakeBatchView batch={batch} report={{...report, signals:[{...signal, replay_status:"COMPLETED", lifecycle_status:"CLOSED_TARGETS", verified_events:1, timeline:[{event_type:"TP2", replay_status:"VERIFIED", event_timestamp:"2026-12-17T13:15:00Z"}]}]}} onRefresh={vi.fn()}/>);
    expect(card.getByText("اكتملت جولة المحاكاة")).toBeTruthy();
    expect(within(card.getByRole("listitem")).getByText(replayEventCopy.targets["2"])).toBeTruthy();
    expect(card.queryByText(/عائد مالي مؤكد/)).toBeNull();
  });

  it("distinguishes equal-count recent batches by named creation time, never by ref", () => {
    const mk = (id: number, created_at: string) => ({ id, ref: `HB-EQUAL-${id}`, status: "REPLAYED",
      source_kind: "PASTE", total_records: 3, created_at, metadata: { input_mode: "PASTE" } });
    intakeListState = { isLoading: false, isError: false,
      data: { batches: [mk(11, "2026-12-20T08:00:00Z"), mk(12, "2026-12-21T09:30:00Z")] } };
    render(<Historical />);
    const recent = within(document.getElementById("recent-batches")!);
    expect(recent.getByText(/أُنشئت .*20\/12\/2026.*11:00.*بتوقيت عدن/)).toBeTruthy();
    expect(recent.getByText(/أُنشئت .*21\/12\/2026.*12:30.*بتوقيت عدن/)).toBeTruthy();
    expect(recent.queryByText(/HB-EQUAL/)).toBeNull();
  });

  it("opens a valid batch session from a stable query deep link and rejects unsafe ids", () => {
    expect(readBatchIdFromLocation("?batch=42")).toBe(42);
    expect(readBatchIdFromLocation("?batch=0")).toBeNull();
    expect(readBatchIdFromLocation("?batch=4.2")).toBeNull();
    expect(readBatchIdFromLocation("?batch=abc")).toBeNull();
    expect(historicalSessionPath(42)).toBe("/historical?batch=42");
    expect(historicalSessionPath(42, "?keep=source&batch=11", "#intake")).toBe("/historical?keep=source&batch=42#intake");
  });

  it("returns a historical deep link to its batch list without a write", async () => {
    window.history.replaceState(null, "", "/historical?keep=source&batch=42#intake");
    render(<Historical />);
    const back = screen.getByRole("link", { name: "العودة إلى دفعاتي الأخيرة" });
    expect(back.getAttribute("href")).toBe("/historical?keep=source#recent-batches");
    fireEvent.click(back);
    await waitFor(() => expect(window.location.search).toBe("?keep=source"));
    expect(window.location.hash).toBe("#recent-batches");
    expect(document.activeElement?.id).toBe("recent-batches");
    expect(screen.queryByRole("link", { name: "العودة إلى دفعاتي الأخيرة" })).toBeNull();
    expect(submit).not.toHaveBeenCalled();
  });

  it("retries the requested historical batch without rendering a mismatched detail or report", () => {
    window.history.replaceState(null, "", "/historical?keep=source&batch=42#intake");
    const original = window.location.href;
    const refetchDetail = vi.fn(), refetchReport = vi.fn();
    const batch = {id:42, ref:"HB-FIXTURE-42", status:"REPLAYED", source_kind:"MANUAL_ADMIN_IMPORT", items:[], total_records:1, processed_count:1, changed_count:0, result_status:"NO_CHANGE"};
    const report = {batch_id:42,batch_ref:batch.ref,counts:{evidence_records:22},readiness:{},signals:[],next_action:""};
    intakeDetailState = {data:{batch:{...batch,id:81,ref:"HB-MISMATCH"}}, refetch:refetchDetail};
    intakeReportState = {data:{report:{...report,batch_id:81,counts:{evidence_records:99}}}, refetch:refetchReport};
    const view = render(<Historical/>);
    expect(screen.queryByText("HB-MISMATCH")).toBeNull();
    expect(screen.queryByRole("region", {name:"نتيجة التدقيق التاريخي"})).toBeNull();
    expect(screen.getByText("تعذر تحميل هذه الدفعة.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", {name:"إعادة القراءة"}));
    expect(refetchDetail.mock.calls).toEqual([[{cancelRefetch:false}]]);
    expect(detailRead).toHaveBeenLastCalledWith({batchId:42}, expect.objectContaining({enabled:true}));
    intakeDetailState = {...intakeDetailState, isFetching:true};
    view.rerender(<Historical/>);
    expect(screen.getByText("جارٍ تحميل الدفعة…")).toBeTruthy();
    expect(screen.queryByRole("button", {name:"إعادة القراءة"})).toBeNull();
    intakeDetailState = {data:{batch}, refetch:refetchDetail};
    view.rerender(<Historical/>);
    expect(screen.getByText(/نتيجة الدفعة التاريخية/)).toBeTruthy();
    expect(screen.queryByText(batch.ref)).toBeNull();  // F: no batch ref on the face
    expect(screen.queryByText(/سجلات الأدلة: 99/)).toBeNull();
    expect(screen.getByText("تعذر تحميل نتيجة تدقيق هذه الدفعة.")).toBeTruthy();
    intakeReportState = {data:{report:{...report,batch_ref:"HB-MISMATCH"}}, refetch:refetchReport};
    view.rerender(<Historical/>);
    expect(screen.queryByRole("region", {name:"نتيجة التدقيق التاريخي"})).toBeNull();
    fireEvent.click(screen.getByRole("button", {name:"إعادة القراءة"}));
    expect(refetchReport.mock.calls).toEqual([[{cancelRefetch:false}]]);
    expect(reportRead).toHaveBeenLastCalledWith({batchId:42}, expect.objectContaining({enabled:true}));
    intakeReportState = {data:{report}, refetch:refetchReport};
    view.rerender(<Historical/>);
    expect(screen.getByRole("region", {name:"نتيجة التدقيق التاريخي"})).toBeTruthy();
    expect(screen.getByText(/سجلات الأدلة: 22/)).toBeTruthy();
    expect(window.location.href).toBe(original);
    expect(submit).not.toHaveBeenCalled();
    expect(retryReplay).not.toHaveBeenCalled();
  });

  it("jumps to the selected batch report without re-reading or replaying it, and removes the shortcut on mismatch", () => {
    window.history.replaceState(null, "", "/historical?batch=42&keep=source#intake");
    const original = window.location.href;
    const batch = {id:42,ref:"HB-42",status:"REPLAYED",source_kind:"MANUAL_ADMIN_IMPORT",items:[],total_records:1,processed_count:1,changed_count:0,result_status:"NO_CHANGE"};
    const report = {batch_id:42,batch_ref:batch.ref,counts:{},readiness:{},signals:[],next_action:"REPORT_READY"};
    const refetchDetail = vi.fn(), refetchReport = vi.fn();
    intakeDetailState = {data:{batch},refetch:refetchDetail};
    intakeReportState = {isLoading:true,refetch:refetchReport};
    const view = render(<Historical/>);
    const name = "اذهب إلى نتيجة التدقيق";
    expect(screen.queryByRole("button", {name})).toBeNull();
    intakeReportState = {data:{report},refetch:refetchReport};
    view.rerender(<Historical/>);
    const section = screen.getByRole("region", {name:"نتيجة التدقيق التاريخي"});
    const scroll = vi.fn();
    section.scrollIntoView = scroll;
    fireEvent.click(screen.getByRole("button", {name}));
    expect(document.activeElement).toBe(section);
    expect(scroll.mock.calls).toEqual([[{block:"start"}]]);
    expect(window.location.href).toBe(original);
    expect(refetchDetail).not.toHaveBeenCalled();
    expect(refetchReport).not.toHaveBeenCalled();
    expect(submit).not.toHaveBeenCalled();
    expect(retryReplay).not.toHaveBeenCalled();
    intakeReportState = {data:{report:{...report,batch_ref:"HB-OTHER"}},refetch:refetchReport};
    view.rerender(<Historical/>);
    expect(screen.queryByRole("button", {name})).toBeNull();
    expect(screen.queryByRole("region", {name:"نتيجة التدقيق التاريخي"})).toBeNull();
  });

  it("checks a channel-shaped link locally and prepares metadata only on a separate click", async () => {
    const network = vi.spyOn(globalThis, "fetch");
    try {
      const { container } = render(<Historical />);
      const linkCheck = screen.getByRole("textbox", { name: channelCopy.inputLabel });
      const source = container.querySelector<HTMLInputElement>('#intake input[maxlength="500"]')!;
      const send = await waitFor(() => {
        const button = container.querySelector<HTMLButtonElement>('#intake button[type="submit"]');
        expect(button).not.toBeNull();
        return button!;
      });
      fireEvent.change(linkCheck, { target: { value: "https://t.me/s/CG_Fixture_Channel" } });
      fireEvent.click(screen.getByRole("button", { name: channelCopy.checkLabel }));
      expect(screen.getByText(channelCopy.linkShapeOnly.title)).toBeTruthy();
      expect(screen.getByText(channelCopy.linkShapeOnly.detail)).toBeTruthy();
      expect(screen.getByText(channelCopy.noAuditedMessages)).toBeTruthy();
      expect(screen.getByText(channelCopy.notFullChannel)).toBeTruthy();
      expect(screen.queryByText(channelCopy.suppliedMessages.title)).toBeNull();
      expect(screen.queryByText(channelCopy.fullChannelWindow.title)).toBeNull();
      const normalized = screen.getByText("https://t.me/cg_fixture_channel");
      expect(normalized.closest("a")).toBeNull();
      expect(source.value).toBe("");
      fireEvent.click(screen.getByRole("button", { name: channelCopy.useAsSource }));
      expect(source.value).toBe("https://t.me/cg_fixture_channel");
      expect(document.activeElement).toBe(source);
      expect(screen.getByText(channelCopy.sourceAdded)).toBeTruthy();
      expect(send.disabled).toBe(true);
      expect(network).not.toHaveBeenCalled();
      expect(outcome).not.toHaveBeenCalled();
      expect(submit).not.toHaveBeenCalled();

      intakeListState.refetch = vi.fn();
      fireEvent.change(container.querySelector<HTMLTextAreaElement>("#intake textarea")!, { target: { value: "Fixture message" } });
      fireEvent.click(send);
      await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
      expect(submit).toHaveBeenCalledWith(expect.objectContaining({
        items: [{ itemKey: "item-1", rawText: "Fixture message", sourceUri: "https://t.me/cg_fixture_channel", sourceOriginType: "WEB_LINK" }],
      }));
    } finally {
      network.mockRestore();
    }
  });

  it("separates post, invite and unsupported link results without leaking a private token", () => {
    render(<Historical />);
    const linkCheck = screen.getByRole("textbox", { name: channelCopy.inputLabel }) as HTMLInputElement;
    const check = () => fireEvent.click(screen.getByRole("button", { name: channelCopy.checkLabel }));
    const paste = (value: string) => fireEvent.change(linkCheck, { target: { value } });

    paste("https://t.me/cg_fixture_channel/25");
    check();
    expect(screen.getByText(channelCopy.messageLink)).toBeTruthy();

    paste("https://t.me/+Private-Fixture-Token");
    expect(screen.queryByText(channelCopy.messageLink)).toBeNull();
    check();
    expect(screen.getByText(channelCopy.privateLink)).toBeTruthy();
    expect(linkCheck.value).toBe("");
    expect(screen.queryByRole("button", { name: channelCopy.useAsSource })).toBeNull();
    expect(screen.queryByText(/Private-Fixture-Token/)).toBeNull();

    paste("https://t.me.example.invalid/cg_fixture_channel");
    check();
    expect(screen.getByText(channelCopy.invalidLink)).toBeTruthy();
    expect(screen.queryByText(channelCopy.noAuditedMessages)).toBeNull();
    expect(submit).not.toHaveBeenCalled();
  });

  const exactPair = {channel_id:"-10012345",message_id:"25"};
  const otherPost = {channel_id:"-10012345",message_id:"26"};
  const otherChannel = {channel_id:"-10065432",message_id:"25"};
  it.each([
    {name:"exact sent pair", matched:[exactPair], complete:true, edited:[], conflicts:[], state:"verified"},
    {name:"material edit to exact pair", matched:[exactPair], complete:true, edited:[exactPair], conflicts:[], state:"edited"},
    {name:"edit for another pair", matched:[exactPair], complete:true, edited:[otherPost,otherChannel], conflicts:[], state:"verified"},
    {name:"other message in the same channel", matched:[otherPost], complete:true, edited:[], conflicts:[], state:"absent"},
    {name:"same message number in another channel", matched:[otherChannel], complete:true, edited:[], conflicts:[], state:"absent"},
    {name:"saved and sent records conflict", matched:[], complete:false, edited:[], conflicts:["-10012345"], state:"unavailable"},
    {name:"no delivery evidence", matched:[], complete:false, edited:[], conflicts:[], state:"unavailable"},
    {name:"pending on another channel", matched:[otherChannel], complete:false, edited:[], conflicts:[], state:"unavailable"},
    {name:"read failed", matched:null, complete:false, edited:[], conflicts:[], state:"unavailable"},
    {name:"older Core", matched:[exactPair], complete:null, edited:[], conflicts:[], state:"unavailable"},
    {name:"wrong recommendation response", matched:[exactPair], complete:true, edited:[exactPair], conflicts:[], state:"unavailable", ref:"REC-OTHER"},
  ] as const)("shows one owned post audit verdict: $name", async ({matched, complete, edited, conflicts, state, ...rest}) => {
    if (matched) readDelivery.mockResolvedValue({public_ref:"ref" in rest ? rest.ref : "REC-42",
      publication:{link_evidence:{matched,conflicting_channel_ids:conflicts,
        ...(complete === null ? {} : {post_audit:{complete,edited}})}}});
    else readDelivery.mockRejectedValue(new Error("fixture read unavailable"));
    render(<Historical/>);
    const link = screen.getByRole("textbox", {name:channelCopy.inputLabel}) as HTMLInputElement;
    fireEvent.change(link, {target:{value:"https://t.me/c/12345/25"}});
    fireEvent.click(screen.getByRole("button", {name:channelCopy.checkLabel}));
    expect(link.value).toBe("");
    expect(screen.queryByText(/t.me\/c\/12345/)).toBeNull();
    const compare = screen.getByRole("button", {name:channelCopy.deliveryAuditAction});
    fireEvent.click(compare);
    expect(readDelivery).not.toHaveBeenCalled();
    expect(screen.getByText(channelCopy.deliveryAuditStates.unavailable)).toBeTruthy();
    const ref = screen.getByRole("textbox", {name:channelCopy.deliveryAuditLabel}) as HTMLInputElement;
    fireEvent.change(ref, {target:{value:"https://t.me/+Private-Fixture-Token"}});
    fireEvent.click(compare);
    expect(readDelivery).not.toHaveBeenCalled();
    expect(ref.value).toBe("");
    fireEvent.change(ref, {target:{value:"REC-42"}});
    fireEvent.click(compare);
    expect(readDelivery.mock.calls).toEqual([[{publicRef:"REC-42",includeLinkEvidence:true,includePostAudit:true}]]);
    expect(await screen.findByText(channelCopy.deliveryAuditStates[state])).toBeTruthy();
    for (const [candidate, text] of Object.entries(channelCopy.deliveryAuditStates)) {
      if (candidate !== state) expect(screen.queryByText(text)).toBeNull();
    }
    expect(screen.getByText(channelCopy.deliveryAuditLimit)).toBeTruthy();
    expect((screen.getByRole("textbox", {name:/رابط المصدر/}) as HTMLInputElement).value).toBe("");
    expect(submit).not.toHaveBeenCalled();
  });

  it("does not upgrade evidence after the link changes while a read is pending", async () => {
    let resolveRead!: (result: unknown) => void;
    readDelivery.mockImplementation(() => new Promise(resolve => { resolveRead = resolve; }));
    render(<Historical/>);
    const link = screen.getByRole("textbox", {name:channelCopy.inputLabel});
    const check = screen.getByRole("button", {name:channelCopy.checkLabel});
    fireEvent.change(link, {target:{value:"t.me/c/12345/25"}});
    fireEvent.click(check);
    fireEvent.change(screen.getByRole("textbox", {name:channelCopy.deliveryAuditLabel}), {target:{value:"REC-42"}});
    fireEvent.click(screen.getByRole("button", {name:channelCopy.deliveryAuditAction}));
    expect(screen.getByText(channelCopy.deliveryAuditPending)).toBeTruthy();
    fireEvent.change(link, {target:{value:"t.me/public_fixture/25"}});
    fireEvent.click(check);
    await act(async () => resolveRead({public_ref:"REC-42",publication:{link_evidence:{matched:[{channel_id:"-10012345",message_id:"25"}],conflicting_channel_ids:[],post_audit:{complete:true,edited:[exactPair]}}}}));
    expect(screen.queryByText(channelCopy.deliveryAuditStates.edited)).toBeNull();
    expect(screen.queryByText(channelCopy.deliveryAuditStates.unavailable)).toBeNull();
    expect(readDelivery).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["CAPITALGUARD_CORE_API_403:Workspace role required", "لا يملك هذا الحساب صلاحية إرسال دفعات تاريخية. افتح حساب المحلل المخوّل."],
    ["CAPITALGUARD_CORE_TIMEOUT", "لم تصل نتيجة الإرسال في الوقت المحدد. تحقّق من الدفعات الأخيرة قبل إعادة إرسال المحتوى نفسه."],
    ["unexpected internal detail", "تعذّر تأكيد نتيجة الإرسال. تحقّق من الدفعات الأخيرة قبل إعادة إرسال المحتوى نفسه."],
  ])("localizes a rejected send without confirming it or changing its recovery key (%s)", async (raw, arabic) => {
    vi.mocked(toast.error).mockClear();
    vi.mocked(toast.success).mockClear();
    submit.mockRejectedValueOnce(new Error(raw));
    render(<Historical />);
    fireEvent.change(screen.getByRole("textbox", { name: "نص المحتوى" }), { target: { value: "Fixture message" } });
    fireEvent.click(await screen.findByRole("button", { name: "استقبال وتحليل المحتوى" }));
    await waitFor(() => expect(outcome).toHaveBeenCalledWith({ operationKey: submit.mock.calls[0][0].idempotencyKey }));
    expect(submit).toHaveBeenCalledTimes(1);
    expect(window.location.search).not.toContain("batch=");
    expect(toast.success).not.toHaveBeenCalled();
    expect(toast.error).toHaveBeenCalledWith(arabic);
    expect(toast.error).not.toHaveBeenCalledWith(raw);
  });

  it.each([
    ["REJECTED", "raw_text exceeds 50000 characters; item not read", "النص أطول من خمسين ألف حرف، لذلك لم يُقرأ. قسّمه إلى رسائل أقصر.", "لم يُسجل"],
    ["DUPLICATE", "Duplicate content within intake batch", "المحتوى مكرر داخل الدفعة نفسها، فلم يُسجّل مرة أخرى.", "مكرر"],
    ["REJECTED", "PRIVATE_DIAGNOSTIC", "لم يُسجّل هذا العنصر. راجع محتواه ومصدره.", "لم يُسجل"],
  ])("renders the saved %s status and an Arabic reason only", (status, raw, arabic, statusLabel) => {
    const batch: Parameters<typeof IntakeBatchView>[0]["batch"] = {id: 7, ref: "HB-LAB-7", status: "REVIEW_REQUIRED", source_kind: "MANUAL_ADMIN_IMPORT", total_records: 1, accepted_records: 0, rejected_records: 1, processed_count: 1, changed_count: 0, result_status: "NO_CHANGE", created_at: null, items: [{
      id: 31, order: 1, item_key: "item-1", status, semantic_status: status, parse_status: null,
      source_verification: "UNVERIFIED", source_timestamp: null, raw_text: "Fixture item", missing_fields: [], conflicting_fields: [], canonical: {}, rejection_reason: raw,
    }]};
    const { container } = render(<IntakeBatchView batch={batch} onRefresh={vi.fn()} />);
    expect(screen.getByText("مكرر/مرفوض: 1")).toBeTruthy();
    expect(screen.getByText("نتيجة: لا تغيير")).toBeTruthy();
    expect(screen.getAllByText(new RegExp(`^${statusLabel}`)).length).toBeGreaterThan(0);
    expect(screen.getByText(`سبب الاستبعاد: ${arabic}`)).toBeTruthy();
    expect(container.textContent).not.toContain(raw);
    expect(batch.items[0]).toMatchObject({ status, rejection_reason: raw });
  });

  it("uses one keyed submission, preserves optional source details, and opens the returned batch", async () => {
    window.history.replaceState(null, "", "/historical?keep=source#intake");
    const refetch = vi.fn();
    intakeListState.refetch = refetch;
    render(<Historical />);
    fireEvent.change(screen.getByRole("textbox", { name: "نص المحتوى" }), { target: { value: "Fixture message" } });
    fireEvent.change(screen.getByRole("textbox", { name: /رابط المصدر/ }), { target: { value: "https://t.me/fixture/7" } });
    const submitButton = await screen.findByRole("button", { name: "استقبال وتحليل المحتوى" });
    fireEvent.click(submitButton);
    fireEvent.click(submitButton);
    await waitFor(() => expect(window.location.search).toContain("batch=42"));
    expect(window.location.search).toContain("keep=source");
    expect(window.location.hash).toBe("#intake");
    expect(submit).toHaveBeenCalledTimes(1);
    expect(submit).toHaveBeenCalledWith(expect.objectContaining({ idempotencyKey: expect.stringMatching(/^[a-f0-9-]{36}$/),
      items: [expect.objectContaining({ rawText: "Fixture message", sourceUri: "https://t.me/fixture/7", sourceOriginType: "WEB_LINK" })] }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it.each(["newer file", "manual text"])("keeps %s when an older file read finishes late", async newer => {
    render(<Historical />);
    const select = screen.getByLabelText(/اختيار ملفات/);
    const content = screen.getByRole("textbox", {name:"نص المحتوى"}) as HTMLTextAreaElement;
    const send = await screen.findByRole("button", {name:"استقبال وتحليل المحتوى"}) as HTMLButtonElement;
    const draft = "Original draft";
    fireEvent.change(content, {target:{value:draft}});
    let resolveOld!: (text: string) => void;
    const old = new File(["Older file"], "older.txt");
    Object.defineProperty(old, "text", {value: () => new Promise<string>(resolve => { resolveOld = resolve; })});
    fireEvent.change(select, {target:{files:[old]}});
    expect(send.disabled).toBe(true);
    expect(screen.getByText("جارٍ قراءة الملفات المختارة…")).toBeTruthy();
    fireEvent.submit(send.form!);
    expect(submit).not.toHaveBeenCalled();
    const wanted = "Latest intended content";
    if (newer === "newer file") {
      const latest = new File([wanted], "latest.txt");
      Object.defineProperty(latest, "text", {value: async () => wanted});
      fireEvent.change(select, {target:{files:[latest]}});
      await waitFor(() => expect(content.value).toBe(wanted));
    } else {
      fireEvent.change(content, {target:{value:wanted}});
    }
    await act(async () => { resolveOld("Older file"); });
    expect(content.value).toBe(wanted);
    expect(screen.queryByText("جارٍ قراءة الملفات المختارة…")).toBeNull();
    expect(send.disabled).toBe(false);
    expect(submit).not.toHaveBeenCalled();
  });

  it.each([false, true])("submits the actual two-file form with faithful Core provenance; mixed=%s", async mixed => {
    intakeListState.refetch = vi.fn();
    const upload = (filename: string, data: string) => {
      const file = new File([data], filename);
      Object.defineProperty(file, "text", { value: async () => data });
      return file;
    };
    const exported = (n: number) => upload(`${n}.json`, JSON.stringify({ id: -100 - n, messages: [{ id: n, text: `Signal ${n}` }] }));
    render(<Historical />);
    fireEvent.change(screen.getByLabelText(/اختيار ملفات/), { target: { files: [exported(1), mixed ? upload("two.txt", "Uploaded note") : exported(2)] } });
    expect(await screen.findByText("ملفات الدفعة")).toBeTruthy();
    fireEvent.change(screen.getByRole("textbox", { name: /رابط المصدر/ }), { target: { value: "https://t.me/fixture/7" } });
    fireEvent.click(await screen.findByRole("button", { name: "استقبال وتحليل المحتوى" }));
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit).toHaveBeenCalledWith(expect.objectContaining({
      sourceKind: mixed ? "MANUAL_ADMIN_IMPORT" : "TELEGRAM_EXPORT",
      inputMode: mixed ? "UPLOAD" : "TELEGRAM_EXPORT",
      items: [expect.objectContaining({ sourceOriginType: "TELEGRAM_EXPORT", sourceMessageId: 1, sourceChatId: -101, sourceUri: "https://t.me/fixture/7" }),
        expect.objectContaining(mixed ? { sourceOriginType: "WEB_UPLOAD", rawText: "Uploaded note", sourceUri: "https://t.me/fixture/7" }
          : { sourceOriginType: "TELEGRAM_EXPORT", sourceMessageId: 2, sourceChatId: -102 })],
    }));
  });

  it.each([
    { content: '{"id":-1009,"messages":[{"id":1,"text":"Fixture export"}]}', uploaded: false, mode: "TELEGRAM_EXPORT", source: "TELEGRAM_EXPORT", origin: "TELEGRAM_EXPORT" },
    { content: '[{"id":1,"text":"Fixture JSON"}]', uploaded: true, mode: "UPLOAD", source: "MANUAL_ADMIN_IMPORT", origin: "WEB_UPLOAD" },
    { content: '[{"id":1,"text":"Fixture JSON"}]', uploaded: false, mode: "PASTE", source: "MANUAL_ADMIN_IMPORT", origin: "WEB_LINK" },
  ])("keeps acquisition and source consistent in the rendered $mode / $origin flow", async fixture => {
    intakeListState.refetch = vi.fn();
    render(<Historical />);
    if (fixture.uploaded) {
      const file = new File([fixture.content], "fixture.json");
      Object.defineProperty(file, "text", { value: async () => fixture.content });
      fireEvent.change(screen.getByLabelText(/اختيار ملفات/), { target: { files: [file] } });
      await waitFor(() => expect((screen.getByRole("textbox", { name: "نص المحتوى" }) as HTMLTextAreaElement).value).toBe(fixture.content));
    } else fireEvent.change(screen.getByRole("textbox", { name: "نص المحتوى" }), { target: { value: fixture.content } });
    fireEvent.change(screen.getByRole("textbox", { name: /رابط المصدر/ }), { target: { value: "https://t.me/fixture/7" } });
    fireEvent.click(await screen.findByRole("button", { name: "استقبال وتحليل المحتوى" }));
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit).toHaveBeenCalledWith(expect.objectContaining({ inputMode: fixture.mode, sourceKind: fixture.source,
      items: [expect.objectContaining({ sourceOriginType: fixture.origin, sourceUri: "https://t.me/fixture/7" })] }));
  });

  it("recovers a legacy Radar batch by key before offering a new submit, without resending the source", async () => {
    const saved = await historicalIntakeAttempts().prepare("fixture-owner", { previous: "old Radar serialization" });
    const legacySlot = saved.slot.replace(":historical:", ":smart-dropzone:");
    sessionStorage.setItem(legacySlot, sessionStorage.getItem(saved.slot)!);
    sessionStorage.removeItem(saved.slot);
    let finish!: (value: {state: "SAVED"; batchId: number; batchRef: string}) => void;
    outcome.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    render(<Historical />);
    expect(await screen.findByText("جارٍ التحقق من نتيجة الاستقبال السابق…")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "استقبال وتحليل المحتوى" })).toBeNull();
    await waitFor(() => expect(outcome).toHaveBeenCalledWith({ operationKey: saved.key }));
    finish({ state: "SAVED", batchId: 89, batchRef: "RECOVERED-89" });
    const link = await screen.findByRole("link", { name: "فتح الدفعة السابقة" });
    expect(screen.queryByText("RECOVERED-89")).toBeNull();  // F: no batch ref on the face
    expect(link.getAttribute("href")).toBe("/historical?batch=89");
    expect(submit).not.toHaveBeenCalled();
    expect(sessionStorage.getItem(legacySlot)).toBeNull();
  });

  it("blocks a differently serialized submission if Core cannot yet see the prior outcome", async () => {
    await historicalIntakeAttempts().prepare("fixture-owner", { previous: "original payload" });
    render(<Historical />);
    fireEvent.change(screen.getByRole("textbox", { name: "نص المحتوى" }), { target: { value: "Different form material" } });
    fireEvent.click(await screen.findByRole("button", { name: "أعد المحاولة بنفس البيانات فقط" }));
    await waitFor(() => expect(outcome).toHaveBeenCalled());
    expect(await screen.findByText(/لا تظهر نتيجة محفوظة/)).toBeTruthy();
    expect(submit).not.toHaveBeenCalled();
  });

  it("reads separate Telegram exports without combining them into invalid JSON or colliding item keys", () => {
    const result = parseIntakeFiles([1, 2].map(n => ({ name: `${n}.json`,
      text: JSON.stringify({ id: -100 - n, messages: [{ id: 4, text: `fixture ${n}` }] }) })));
    expect(result.sourceKind).toBe("TELEGRAM_EXPORT");
    expect(result.items.map(({ itemKey, sourceChatId, sourceMessageId }) => [itemKey, sourceChatId, sourceMessageId])).toEqual([
      ["file1:4", -101, 4], ["file2:4", -102, 4],
    ]);
  });

  it("maps one message, separated multiple messages, and Telegram export to one 1..N contract", () => {
    const single = parseIntakeText("#BTCUSDT LONG\nEntry: 100\nSL: 95\nTP1: 105", "PASTE");
    expect(single.items).toHaveLength(1);
    const multiple = parseIntakeText("signal one\n---\nupdate two", "PASTE");
    expect(multiple.items).toHaveLength(2);
    const exported = parseIntakeText(JSON.stringify({ id: -100123, messages: [{ id: 4, date: "2025-01-01T10:00:00+00:00", text: "#ETHUSDT SHORT" }] }), "PASTE");
    expect(exported.sourceKind).toBe("TELEGRAM_EXPORT");
    expect(exported.items[0].sourceMessageId).toBe(4);
    expect(exported.items[0].sourceChatId).toBe(-100123);
  });
});


describe("Historical zero-result presentation", () => {
  afterEach(() => cleanup());

  it("sends the explicitly chosen market for a PEPE item and refreshes the saved Core result", () => {
    correctItem.mockClear();
    const onRefresh = vi.fn();
    const item = {id:2, order:1, item_key:"item-1", status:"STAGED", semantic_status:"INCOMPLETE", parse_status:null,
      source_verification:"UNKNOWN", source_timestamp:null, raw_text:"PEPE", missing_fields:["market"], conflicting_fields:[],
      rejection_reason:null, canonical:{asset:"PEPEUSDT", side:"LONG", entry:"0.01", stop_loss:"0.009", targets:[{index:1, price:"0.012", percentage:100}]}};
    const batch = {id:19,ref:"HB-000019",status:"REVIEW_REQUIRED",source_kind:"MANUAL_ADMIN_IMPORT", total_records:1,
      accepted_records:1,rejected_records:0,processed_count:1,changed_count:0,result_status:"UNKNOWN",created_at:null,items:[item]};
    const {rerender} = render(<IntakeBatchView batch={batch} onRefresh={onRefresh} />);
    expect(screen.getByText("حقول ناقصة: السوق")).toBeTruthy();
    expect(screen.queryByText(/item-1|UNKNOWN|index:|price:/)).toBeNull();
    expect(screen.getByText(/الهدف 1/).textContent).toMatch(/0[.]012.*الحصة 100/);
    fireEvent.click(screen.getByRole("button", {name:"بطاقة يدوية موثقة"}));
    const market = screen.getByRole("combobox", {name:"السوق"}) as HTMLSelectElement;
    expect(market.value).toBe("");
    expect(within(market).getByRole("option", {name:"السوق الفورية"})).toBeTruthy();
    expect(within(market).getByRole("option", {name:"العقود الآجلة"})).toBeTruthy();
    fireEvent.change(market, {target:{value:"SPOT"}});
    fireEvent.click(screen.getByRole("button", {name:"حفظ التعديل"}));
    expect(correctItem).toHaveBeenCalledWith(expect.objectContaining({batchId:19, itemId:2, market:"SPOT"}));
    act(() => correctionHandlers.mock.lastCall?.[0].onSuccess());
    expect(onRefresh).toHaveBeenCalledOnce();
    rerender(<IntakeBatchView batch={{...batch, items:[{...item, semantic_status:"SUCCESS", missing_fields:[], canonical:{...item.canonical, market:"SPOT"}}]}} onRefresh={onRefresh} />);
    expect(screen.queryByText(/حقول ناقصة/)).toBeNull();
    expect(screen.getByText("استخراج مكتمل")).toBeTruthy();
    expect(screen.getByText("السوق الفورية")).toBeTruthy();
  });

  it("offers an input for every missing financial field without guessing direction or market", () => {
    correctItem.mockClear();
    const item = {id:2,order:1,item_key:"item-1",status:"STAGED",semantic_status:"INCOMPLETE",parse_status:null,
      source_verification:"UNKNOWN",source_timestamp:null,raw_text:"PEPE",canonical:{},
      missing_fields:["asset","side","entry","stop_loss","targets","market"],conflicting_fields:[],rejection_reason:null};
    render(<IntakeBatchView batch={{id:19,ref:"HB-19",status:"REVIEW_REQUIRED",source_kind:"MANUAL_ADMIN_IMPORT",
      total_records:1,accepted_records:1,rejected_records:0,processed_count:1,changed_count:0,result_status:"NO_CHANGE",created_at:null,items:[item]}} onRefresh={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", {name:"بطاقة يدوية موثقة"}));
    for (const name of ["الأصل", "الدخول", "وقف الخسارة Stop Loss", /الأهداف/]) expect(screen.getByRole("textbox", {name})).toBeTruthy();
    expect((screen.getByRole("combobox", {name:"الاتجاه"}) as HTMLSelectElement).value).toBe("");
    expect((screen.getByRole("combobox", {name:"السوق"}) as HTMLSelectElement).value).toBe("");
    fireEvent.change(screen.getByRole("combobox", {name:"السوق"}), {target:{value:"FUTURES"}});
    fireEvent.click(screen.getByRole("button", {name:"حفظ التعديل"}));
    expect(correctItem).toHaveBeenCalledWith(expect.objectContaining({market:"FUTURES", side:undefined}));
  });

  it("refuses a partial historical correction if any target is malformed, then sends the complete fixed list", () => {
    correctItem.mockClear();
    render(<IntakeBatchView batch={{ id:19,ref:"HB-000019",status:"REVIEW_REQUIRED",source_kind:"MANUAL_ADMIN_IMPORT",
      total_records:1,accepted_records:1,rejected_records:0,processed_count:1,changed_count:0,result_status:"NO_CHANGE",created_at:null,
      items:[{id:2,order:1,item_key:"fixture-targets",status:"STAGED",semantic_status:"SUCCESS",canonical:{asset:"BTCUSDT",side:"LONG",entry:100,stop_loss:90,targets:[{price:110}]},
        parse_status:null,source_verification:"UNVERIFIED",source_timestamp:null,raw_text:null,missing_fields:[],conflicting_fields:[],rejection_reason:null}]}} onRefresh={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", {name:"بطاقة يدوية موثقة"}));
    const targets = screen.getByRole("textbox", {name:/الأهداف/}) as HTMLInputElement;
    const save = screen.getByRole("button", {name:"حفظ التعديل"});
    for (const input of ["110@40, typo@60", "110@40, 120@", "110@40, 120@60@1", "110@40, 120@bad", "110@40, 120@110", "110@40, 0@60"]) {
      fireEvent.change(targets, {target:{value:input}});
      fireEvent.click(save);
      expect(screen.getByRole("alert").textContent).toContain("لم يُرسل التعديل");
      expect(targets.value).toBe(input);
      expect(correctItem).not.toHaveBeenCalled();
    }
    fireEvent.change(targets, {target:{value:"110@0, 120@100 125"}});
    fireEvent.click(save);
    expect(correctItem).toHaveBeenCalledOnce();
    expect(correctItem).toHaveBeenCalledWith(expect.objectContaining({batchId:19,itemId:2,targets:[{price:110,percentage:"0"},{price:120,percentage:"100"},{price:125}]}));
  });

  it("shows both ordered Core corrections inside the single original row", () => {
    const at = "2026-12-17T03:40:00Z";
    render(<IntakeBatchView batch={{ id: 19, ref: "HB-000019", status: "REVIEW_REQUIRED", source_kind: "MANUAL_ADMIN_IMPORT",
      total_records: 1, accepted_records: 1, rejected_records: 0, processed_count: 1, changed_count: 1,
      result_status: "CHANGED", created_at: null, items: [{ id: 1, order: 1, item_key: "fixture-single", status: "STAGED",
        canonical: { entry: "103" }, parse_status: null, semantic_status: "SUCCESS", source_verification: "UNVERIFIED",
        source_timestamp: null, raw_text: "Original fixture", missing_fields: [], conflicting_fields: [], rejection_reason: null,
        correction_history_partial: true,
        correction_history: [{ id: 10, at, method_version: "fixture-v2", note: "ملاحظة الاختبار", changes: { entry: { before: "100", after: "102" } } },
          { id: 11, at, method_version: "fixture-v2", changes: { entry: { before: "102", after: "103" } } }],
      }] }} onRefresh={vi.fn()} />);
    const history = screen.getByText(/سجل التصحيحات/).closest("details")!;
    expect(history.querySelectorAll("ol > li")).toHaveLength(2);
    expect(history.querySelectorAll("ol > li")[0].textContent).toContain("قبل 100، بعد 102");
    expect(history.querySelectorAll("ol > li")[1].textContent).toContain("قبل 102، بعد 103");
    expect(screen.getAllByText(/fixture-single/)).toHaveLength(1);
    expect(screen.getByText(/السجل جزئي/)).toBeTruthy();
    expect(history.textContent).toContain("ملاحظة الاختبار");
  });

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
    // Work counters live below the qualified face, in the work section.
    expect(screen.getByText("عولج: 0")).toBeTruthy();
    expect(screen.getByText("تغيّر: 0")).toBeTruthy();
  });
});
