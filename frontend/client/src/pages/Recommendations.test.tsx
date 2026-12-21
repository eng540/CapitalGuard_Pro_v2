import React from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mutate = vi.fn();
const readCommandOutcome = vi.fn();
let authState: Record<string, unknown>;
const cancelMutate = vi.fn();
const partialMutate = vi.fn();
const breakevenMutate = vi.fn();
const entryUpdateMutate = vi.fn();
let recommendationState: Record<string, unknown>;
let detailState: Record<string, unknown>;
const terminalCallbacks = {closed:vi.fn(),cancelled:vi.fn(),partial:vi.fn(),breakeven:vi.fn(),entry:vi.fn()};
let pendingAction: typeof mutate | undefined;
const detailRead = vi.fn((input: {publicRef: string}, options: {enabled: boolean}) => detailState);
const marketRead = vi.fn((_input: unknown, _options: {enabled: boolean}) => ({isLoading:false}));

vi.mock("@/components/DashboardLayout", () => ({ default: ({ children }: { children: React.ReactNode }) => <main>{children}</main> }));
vi.mock("@/components/finance-ui", async () => ({
  SectionTitle: ({ title, action }: { title: string; action?: React.ReactNode }) => <header><h2>{title}</h2>{action}</header>,
  StatusPill: ({ value }: { value: string }) => <span>{value}</span>,
  qualifiedDisplayRef: (await vi.importActual<typeof import("@/lib/qualified-display-ref")>("@/lib/qualified-display-ref")).qualifiedDisplayRef,
}));
vi.mock("@/lib/trpc", () => ({
  trpc: {
    auth: { me: { useQuery: () => authState } },
    capitalguard: {
      recommendations: { useQuery: () => recommendationState },
      recommendationDetail: { useQuery: (input: {publicRef: string}, options: {enabled: boolean}) => detailRead(input, options) },
      recommendationChartMarket: {useQuery: (input: unknown, options: {enabled: boolean}) => marketRead(input, options)},
      trader: {
        userTradeCommandOutcome: { useMutation: () => ({ mutateAsync: readCommandOutcome, isPending: false }) },
        closeUserTrade: { useMutation: (options: unknown) => { terminalCallbacks.closed(options); return { mutate, isPending: pendingAction === mutate }; } },
        cancelPendingUserTrade: { useMutation: (options: unknown) => { terminalCallbacks.cancelled(options); return { mutate: cancelMutate, isPending: pendingAction === cancelMutate }; } },
        partialCloseUserTrade: { useMutation: (options: unknown) => { terminalCallbacks.partial(options); return {mutate:partialMutate,isPending:pendingAction === partialMutate}; } },
        moveUserTradeStopToBreakeven: { useMutation: (options: unknown) => { terminalCallbacks.breakeven(options); return {mutate:breakevenMutate,isPending:pendingAction === breakevenMutate}; } },
        updatePendingUserTradeEntry: { useMutation: (options: unknown) => { terminalCallbacks.entry(options); return {mutate:entryUpdateMutate,isPending:pendingAction === entryUpdateMutate}; } },
      },
    },
  },
}));

import Recommendations from "./Recommendations";
import { saveTradeCommandAttempt } from "@/lib/trade-command-attempt";
import { exampleChartPlan } from "@/components/__fixtures__/recommendation-chart";

const activeItem = {
  entity_type: "USER_TRADE",
  public_ref: "USR-000012/T-0003",
  display_ref: "USR-000012/T-0003",
  asset: "BTCUSDT",
  side: "LONG",
  market: "Futures",
  entry: 70000,
  stop_loss: 69000,
  targets: [],
  status: "ACTIVATED",
  source_type: "TRACKED_RECOMMENDATION",
  source: null,
  created_at: null,
  activated_at: null,
  closed_at: null,
  open_size_percent: 100,
  timeline: [],
};

describe("UserTrade close surface", () => {
  afterEach(cleanup);

  beforeEach(() => {
    window.history.replaceState(null, "", "/recommendations");
    sessionStorage.clear();
    authState = {data:{id:1,openId:"tg_123"}};
    readCommandOutcome.mockReset().mockResolvedValue({state:"UNCONFIRMED",action:"partial",receipt:null});
    detailRead.mockClear();
    marketRead.mockClear();
    pendingAction = undefined;
    mutate.mockReset();
    cancelMutate.mockReset();
    partialMutate.mockReset();
    breakevenMutate.mockReset();
    entryUpdateMutate.mockReset();
    Object.defineProperty(globalThis, "crypto", { configurable: true, value: { randomUUID: () => "close-command-key-0001" } });
    recommendationState = { isLoading: false, isError: false, data: { as_of: "2026-08-22T12:00:00Z", items: [activeItem] }, refetch: vi.fn() };
    detailState = { isLoading: false, isError: false, data: { as_of: "2026-08-22T12:00:00Z", schema_version: "2026-08-22.1", item: activeItem }, refetch: vi.fn() };
  });

  it("shows explicit absence and no analysis action when the stored ref is missing", () => {
    recommendationState = { isLoading: false, isError: false, refetch: vi.fn(),
      data: { as_of: "2026-08-22T12:00:00Z", items: [{...activeItem, id: 42, public_ref: null, display_ref: null}] } };
    render(<Recommendations/>);
    expect(screen.getByText(/المرجع:/).textContent).toContain("غير متاح");
    expect(screen.getByText(/فتح التحليل غير متاح دون مرجع مؤهل/)).toBeTruthy();
    expect(screen.queryByRole("button", {name: "فتح التحليل"})).toBeNull();
    expect(document.body.textContent).not.toMatch(/TR-42|UT-42/);
  });

  it.each([
    {state:"CONFIRMED", action:"partial", status:"ACTIVATED", result:{status:"ACTIVATED",closed_percent:25,remaining_open_size_percent:75,partial_close_price:110},
      title:"الحالة: مؤكد من Core", field:"نسبة الإغلاق الجزئي", button:"طلب إغلاق جزئي", value:"100", error:"أدخل نسبة موجبة أقل من المتبقي (100%). الإغلاق الكامل له إجراء منفصل."},
    {state:"REFUSED", action:"entry", status:"PENDING_ACTIVATION", result:null, title:"الحالة: مرفوض من Core",
      field:"سعر الدخول الجديد", button:"طلب تعديل الدخول", value:"0", error:"أدخل سعر دخول موجباً قبل طلب التعديل."},
  ] as const)("keeps a $state receipt while announcing the next review input error", async ({state, action, status, result, title, field, button, value, error}) => {
    detailState = {...detailState, data:{item:{...activeItem,status}}};
    saveTradeCommandAttempt(sessionStorage, 1, {publicRef:activeItem.public_ref,action,reviewValue:action === "partial" ? 25 : 70100,idempotencyKey:"prior-owned-attempt-key"}, null);
    readCommandOutcome.mockResolvedValue({state,action,receipt:result});
    render(<Recommendations/>);
    fireEvent.click(screen.getByText("فتح التحليل"));
    await screen.findByText(title);
    fireEvent.change(screen.getByLabelText(field), {target:{value}});
    fireEvent.click(screen.getByRole("button", {name:button}));
    const message = screen.getByText(error);
    expect(message.closest('[role="alert"]')).toBeTruthy();
    expect(screen.getByText(title)).toBeTruthy();
    expect(partialMutate).not.toHaveBeenCalled();
    expect(entryUpdateMutate).not.toHaveBeenCalled();
  });

  it("keeps the confirmed receipt and announces that a failed pointer save did not send the new order", async () => {
    saveTradeCommandAttempt(sessionStorage, 1, {publicRef:activeItem.public_ref,action:"partial",reviewValue:25,idempotencyKey:"prior-owned-attempt-key"}, null);
    readCommandOutcome.mockResolvedValue({state:"CONFIRMED",action:"partial",receipt:{status:"ACTIVATED",closed_percent:25,remaining_open_size_percent:75,partial_close_price:110}});
    render(<Recommendations/>);
    fireEvent.click(screen.getByText("فتح التحليل"));
    await screen.findByText("الحالة: مؤكد من Core");
    fireEvent.click(screen.getByRole("button", {name:"طلب إغلاق يدوي كامل"}));
    const save = vi.spyOn(Storage.prototype, "setItem").mockImplementationOnce(() => { throw new Error("storage denied"); });
    try { fireEvent.click(screen.getByRole("button", {name:"تأكيد الإغلاق الكامل"})); }
    finally { save.mockRestore(); }
    expect(screen.getByText("تعذر حفظ مرجع المحاولة في هذه الصفحة. لم يُرسل الأمر.").closest('[role="alert"]')).toBeTruthy();
    expect(screen.getByText("الحالة: مؤكد من Core")).toBeTruthy();
    expect(mutate).not.toHaveBeenCalled();
  });

  it.each([
    ["ACTIVATED", "نسبة الإغلاق الجزئي", "طلب إغلاق جزئي", "0.004", "استخدم منزلتين عشريتين على الأكثر لنسبة الإغلاق الجزئي."],
    ["PENDING_ACTIVATION", "سعر الدخول الجديد", "طلب تعديل الدخول", "70000.000000004", "استخدم سعر دخول قابلًا للحفظ، بثماني منازل عشرية على الأكثر."],
  ])("does not stage a review with unstorable precision in %s", (status, field, action, value, message) => {
    detailState = {...detailState, data:{item:{...activeItem,status}}};
    render(<Recommendations/>);
    fireEvent.click(screen.getByText("فتح التحليل"));
    fireEvent.change(screen.getByLabelText(field), {target:{value}});
    fireEvent.click(screen.getByText(action));
    expect(screen.getByText(message)).toBeTruthy();
    expect(screen.queryByRole("region", {name:"مراجعة إجراء الإدارة"})).toBeNull();
    expect(sessionStorage.length).toBe(0);
    expect(partialMutate).not.toHaveBeenCalled();
    expect(entryUpdateMutate).not.toHaveBeenCalled();
  });

  it("does not submit or read a receipt when the page refreshes before confirmation", async () => {
    const first = render(<Recommendations/>);
    fireEvent.click(screen.getByText("فتح التحليل"));
    fireEvent.change(screen.getByLabelText("نسبة الإغلاق الجزئي"), {target:{value:"25"}});
    fireEvent.click(screen.getByText("طلب إغلاق جزئي"));
    expect(sessionStorage.length).toBe(0);
    first.unmount();
    await act(async () => { render(<Recommendations/>); });
    expect(screen.queryByRole("region", {name:"إيصال محاولة إدارة الصفقة"})).toBeNull();
    expect(partialMutate).not.toHaveBeenCalled();
    expect(readCommandOutcome).not.toHaveBeenCalled();
  });

  it("recovers exact authoritative partial receipt after close/reopen and reload, never from current size", async () => {
    const first = render(<Recommendations/>);
    fireEvent.click(screen.getByText("فتح التحليل"));
    fireEvent.change(screen.getByLabelText("نسبة الإغلاق الجزئي"), {target:{value:"25"}});
    fireEvent.click(screen.getByText("طلب إغلاق جزئي"));
    fireEvent.click(screen.getByText("تأكيد الإغلاق الجزئي"));
    expect(partialMutate).toHaveBeenCalledTimes(1);
    act(() => terminalCallbacks.partial.mock.calls.at(-1)![0].onError(new Error("CAPITALGUARD_CORE_TIMEOUT"), partialMutate.mock.calls[0][0]));
    fireEvent.click(screen.getByRole("button", {name:"إغلاق التفاصيل"}));
    detailState = {...detailState, data:{item:{...activeItem,open_size_percent:31}}};
    readCommandOutcome.mockResolvedValue({state:"CONFIRMED",action:"partial",receipt:{status:"ACTIVATED",closed_percent:25,remaining_open_size_percent:75,partial_close_price:71111.125}});
    fireEvent.click(screen.getByText("فتح التحليل"));
    let receipt = within(await screen.findByRole("region", {name:"إيصال محاولة إدارة الصفقة"}));
    await waitFor(() => expect(receipt.getByText("الحالة: مؤكد من Core")).toBeTruthy());
    first.unmount();
    render(<Recommendations/>);
    receipt = within(await screen.findByRole("region", {name:"إيصال محاولة إدارة الصفقة"}));
    await waitFor(() => expect(receipt.getByText(/المتبقي بعد المحاولة 75%/)).toBeTruthy());
    expect(receipt.queryByText(/31%|USR-000012|close-command-key/)).toBeNull();
    expect(readCommandOutcome).toHaveBeenLastCalledWith({accountId:1,publicRef:activeItem.public_ref,action:"partial",reviewValue:25,idempotencyKey:"close-command-key-0001"});
    expect(partialMutate).toHaveBeenCalledTimes(1);
  });

  it("rechecks only the original Core outcome and distinguishes a conflict without resubmitting", async () => {
    const first = render(<Recommendations/>);
    fireEvent.click(screen.getByText("فتح التحليل"));
    fireEvent.change(screen.getByLabelText("نسبة الإغلاق الجزئي"), {target:{value:"25"}});
    fireEvent.click(screen.getByText("طلب إغلاق جزئي"));
    fireEvent.click(screen.getByText("تأكيد الإغلاق الجزئي"));
    first.unmount();
    render(<Recommendations/>);
    await screen.findByText("الحالة: غير مؤكدة");
    const original = {accountId:1,publicRef:activeItem.public_ref,action:"partial",reviewValue:25,idempotencyKey:"close-command-key-0001"};
    expect(readCommandOutcome).toHaveBeenLastCalledWith(original);
    readCommandOutcome.mockResolvedValue({state:"CONFLICT",action:"partial",receipt:null});
    fireEvent.click(screen.getByRole("button", {name:"تحقق من إيصال المحاولة دون إعادة إرسال الأمر"}));
    await screen.findByText("الحالة: تعارض في المحاولة");
    expect(readCommandOutcome).toHaveBeenLastCalledWith(original);
    expect(partialMutate).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", {name:"طلب إغلاق يدوي كامل"}).matches(":disabled")).toBe(true);
  });

  it("describes the loaded window without changing its count or treating a local miss as an account-wide empty", () => {
    const { rerender } = render(<Recommendations/>);
    expect(screen.getByText("وقت القراءة:")).toBeTruthy();
    expect(screen.queryByText(/\bCore\b/)).toBeNull();
    const heading = screen.getByText("السجلات المعروضة هنا");
    expect(heading.nextElementSibling?.textContent).toBe("1");
    expect(screen.queryByText("كل السجلات")).toBeNull();
    expect(screen.getByText("يقتصر العدّ والبحث والتصفية على أحدث السجلات المعروضة هنا. قد توجد سجلات أقدم غير معروضة.")).toBeTruthy();
    fireEvent.change(screen.getByRole("textbox", {name:"بحث"}), {target:{value:"NOT-LOADED"}});
    expect(screen.getByRole("status").textContent).toBe("لا توجد سجلات معروضة هنا تطابق البحث أو التصفية.");
    expect(heading.nextElementSibling?.textContent).toBe("1");
    expect(screen.queryByRole("article")).toBeNull();
    fireEvent.change(screen.getByRole("textbox", {name:"بحث"}), {target:{value:""}});
    fireEvent.click(screen.getByRole("tab", {name:"ملغاة"}));
    expect(screen.getByRole("status").textContent).toBe("لا توجد سجلات معروضة هنا تطابق البحث أو التصفية.");
    expect(heading.nextElementSibling?.textContent).toBe("1");
    recommendationState = {...recommendationState, data:{items:[]}};
    rerender(<Recommendations/>);
    expect(screen.getByRole("status").textContent).toBe("لا توجد سجلات متتبعة في هذه القراءة.");
    expect(heading.nextElementSibling?.textContent).toBe("0");
    expect(detailRead.mock.calls.some(([,opts]) => opts.enabled)).toBe(false);
    for (const action of [mutate, cancelMutate, partialMutate, breakevenMutate, entryUpdateMutate]) expect(action).not.toHaveBeenCalled();
  });

  it("filters cancelled records separately from closed ones without clearing search or opening a write", () => {
    const sameAsset = {...activeItem, asset:"BTCUSDT"};
    const cancelled = {...sameAsset, status:"CANCELLED", public_ref:"USR-000012/T-0010",display_ref:"USR-000012/T-0010"};
    const closed = {...sameAsset, status:"CLOSED", public_ref:"USR-000012/T-0011",display_ref:"USR-000012/T-0011"};
    const other = {...sameAsset, asset:"ETHUSDT", status:"CANCELLED",public_ref:"USR-000012/T-0012",display_ref:"USR-000012/T-0012"};
    recommendationState = {...recommendationState, data:{items:[sameAsset, cancelled, closed, other]}};
    detailState = {...detailState, data:{item:cancelled}};
    render(<Recommendations/>);
    const search = screen.getByRole("textbox", {name:"بحث"}) as HTMLInputElement;
    fireEvent.change(search, {target:{value:"BTCUSDT"}});
    fireEvent.click(screen.getByRole("tab", {name:"مغلقة"}));
    expect(screen.getAllByRole("article")).toHaveLength(1);
    expect(within(screen.getByRole("article")).getByText("CLOSED")).toBeTruthy();
    expect(screen.queryByText(cancelled.display_ref)).toBeNull();
    fireEvent.click(screen.getByRole("tab", {name:"ملغاة"}));
    expect(search.value).toBe("BTCUSDT");
    expect(screen.getAllByRole("article")).toHaveLength(1);
    expect(within(screen.getByRole("article")).getByText("CANCELLED")).toBeTruthy();
    expect(screen.queryByText(closed.display_ref)).toBeNull();
    expect(screen.queryByText(other.display_ref)).toBeNull();
    fireEvent.click(screen.getByRole("button", {name:"فتح التحليل"}));
    expect(detailRead).toHaveBeenLastCalledWith({publicRef:cancelled.public_ref},{enabled:true});
    const detail = within(screen.getByRole("region", {name:"تفاصيل الصفقة والمتابعة"}));
    expect(detail.getByText(/سجل طرفي/)).toBeTruthy();
    expect(detail.queryByText(/طلب إغلاق|طلب إلغاء/)).toBeNull();
    expect(mutate).not.toHaveBeenCalled();
    expect(cancelMutate).not.toHaveBeenCalled();
  });

  it("localizes list cards, preserves measured prices, and does not turn absent prices or an invalid time into data", () => {
    recommendationState = {...recommendationState,data:{items:[
      {...activeItem,entry:0,stop_loss:NaN,source:{public_ref:"SRC-123"},timeline:[
        {event_type:"MANUAL_STOP_MOVED_TO_BREAKEVEN",event_timestamp:"invalid"},
        {event_type:"UNKNOWN_EVENT",event_timestamp:"2026-08-22T12:00:00Z"},
      ]},
      {...activeItem,public_ref:"T-4",display_ref:"T-4",asset:"ETHUSDT",side:"SHORT",source_type:"TRADER_LOG",targets:[{price:2900}],timeline:[]},
      {...activeItem,public_ref:"T-5",display_ref:"T-5",asset:"SOLUSDT",side:"UNKNOWN_SIDE",source_type:"TRADER_LOG"},
    ]}};
    render(<Recommendations/>);
    const [btc,eth,sol] = screen.getAllByRole("article").map(card => within(card));
    expect(btc.getByText("شراء · توصية متتبعة")).toBeTruthy();
    expect(btc.queryByText("SRC-123")).toBeNull();
    expect(btc.getByText("سعر الدخول").nextSibling?.textContent).toBe("غير متاح");
    expect(btc.getByText("وقف الخسارة").nextSibling?.textContent).toBe("غير متاح");
    expect(btc.getByText("لا أهداف مسجلة")).toBeTruthy();
    expect(btc.queryByText(/سجل الأحداث|مرحلة المتابعة المسجّلة|نقل الوقف إلى التعادل|حدث مسجّل في سجل الصفقة/)).toBeNull();
    expect(eth.getByText("بيع · سجل متداول مباشر")).toBeTruthy();
    expect(eth.getByText("سعر الدخول").nextSibling?.textContent).toBe("70000");
    expect(eth.getByText("الأهداف المسجلة: 1")).toBeTruthy();
    expect(sol.getByText("اتجاه غير معروف · سجل متداول مباشر")).toBeTruthy();
    expect(screen.queryByText(/Entry|Stop|Timeline|targets|LONG|SHORT|UNKNOWN_|TRADER_LOG|TRACKED_RECOMMENDATION|Invalid Date/)).toBeNull();
    expect(detailRead.mock.calls.every(([, options]) => !options.enabled)).toBe(true);
    expect(mutate).not.toHaveBeenCalled();
  });

  it.each([
    [undefined, null, "المصدر غير معروف"],
    ["", null, "المصدر غير معروف"],
    ["FUTURE_SOURCE", {}, "المصدر غير معروف"],
    ["DIRECT_INPUT", null, "سجل متداول مباشر"],
    ["TRADER_LOG", null, "سجل متداول مباشر"],
    ["FORWARD", null, "من رسالة معاد توجيهها"],
    ["FORWARD", {entity_type:"RECOMMENDATION",public_ref:"SRC-123",analyst_id:12}, "من رسالة معاد توجيهها"],
    ["DIRECT_INPUT", {entity_type:"RECOMMENDATION",public_ref:"SRC-123",analyst_id:12}, "سجل متداول مباشر"],
    ["CONTINUUM_HANDOFF", null, "من متابعة تاريخية"],
    ["TRACKED_RECOMMENDATION", null, "توصية متتبعة"],
    [undefined, {entity_type:"RECOMMENDATION",public_ref:"SRC-123",analyst_id:12}, "توصية متتبعة"],
  ])("uses evidence-based source labels consistently on the card and in details (%s)", (source_type, source, label) => {
    const item = {...activeItem, source_type, source};
    recommendationState = {...recommendationState, data:{items:[item]}};
    detailState = {...detailState, data:{item,as_of:"2026-08-22T12:00:00Z"}};
    render(<Recommendations/>);
    const card = within(screen.getByRole("article"));
    expect(card.getByText(`شراء · ${label}`)).toBeTruthy();
    fireEvent.click(card.getByRole("button", {name:"فتح التحليل"}));
    const detail = within(screen.getByRole("region", {name:"تفاصيل الصفقة والمتابعة"}));
    expect(detail.getByText(label)).toBeTruthy();
    if (label === "المصدر غير معروف") {
      expect(card.queryByText(/سجل متداول مباشر|توصية متتبعة|FUTURE_SOURCE/)).toBeNull();
      expect(detail.queryByText(/سجل متداول مباشر|توصية متتبعة|FUTURE_SOURCE/)).toBeNull();
    }
    if (source && "public_ref" in source) {
      expect(card.queryByText("SRC-123")).toBeNull();
      expect(detail.getByText("SRC-123")).toBeTruthy();
    }
    expect(detailRead).toHaveBeenLastCalledWith({publicRef:item.public_ref},{enabled:true});
    for (const action of [mutate, cancelMutate, partialMutate, breakevenMutate, entryUpdateMutate]) expect(action).not.toHaveBeenCalled();
  });

  it("does not open an overlong URL reference outside the Core API length limit", () => {
    window.history.replaceState(null, "", `/recommendations?ref=${"r".repeat(81)}`);
    render(<Recommendations />);
    expect(screen.queryByText("تفاصيل الصفقة والمتابعة")).toBeNull();
    window.history.replaceState(null, "", "/");
  });
  it("opens a signed actor’s detail from an encoded reference and clears only ref on dismissal", () => {
    window.history.replaceState(null, "", `/recommendations?ref=${encodeURIComponent(activeItem.public_ref)}&keep=1#recommendations`);
    render(<Recommendations />);
    expect(screen.getByText("تفاصيل الصفقة والمتابعة")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "إغلاق التفاصيل" }));
    expect(window.location.search).toBe("?keep=1");
    expect(window.location.hash).toBe("#recommendations");
    expect(screen.queryByText("تفاصيل الصفقة والمتابعة")).toBeNull();
    window.history.replaceState(null, "", "/");
  });
  it("pairs prices and the last saved event from the authorized detail, with no action sent", () => {
    detailState = { ...detailState, data: { ...(detailState.data as object), item: { ...activeItem,
      open_size_percent: 75,
      protection: { mode: "TRAILING", active: true, trailing_value: 3, break_even_after_profit_pct: null },
      timeline: [
        {event_type:"MANUAL_STOP_MOVED_TO_BREAKEVEN",event_timestamp:"2026-08-22T12:00:00Z"},
        {event_type:"TP2",event_timestamp:"2026-08-22T11:00:00Z"},
        {event_type:"UNKNOWN_EVENT",event_timestamp:"2026-08-22T10:00:00Z"},
      ]
    } } };
    render(<Recommendations />);
    fireEvent.click(screen.getByText("فتح التحليل"));
    const sheet = within(screen.getByRole("region", {name:"تفاصيل الصفقة والمتابعة"}));
    const chart = within(sheet.getByRole("region", {name:"رسم التوصية"}));
    expect(chart.getByText("وقف الخسارة الحالي").nextSibling?.textContent).toBe("69000");
    expect(chart.getByText("الحجم المتبقي").nextSibling?.textContent).toBe("75%");
    expect(chart.getByText("صفقة مفعّلة")).toBeTruthy();
    expect(chart.getByText(/العائد الجزئي أو الكلي/)).toBeTruthy();
    expect(sheet.getByText("وقف متحرك")).toBeTruthy();
    expect(sheet.getByText("آخر حدث مسجّل: نقل الوقف إلى التعادل")).toBeTruthy();
    const eventTimeline = sheet.getByRole("region", {name:"الخط الزمني لدورة الحياة"});
    expect(within(eventTimeline).getByText("تحقق الهدف 2")).toBeTruthy();
    expect(within(eventTimeline).getByText("حدث مسجّل في سجل الصفقة")).toBeTruthy();
    expect(sheet.getAllByText("تحقق الهدف 2")).toHaveLength(1);
    expect(marketRead.mock.calls.every(([,options]) => !options.enabled)).toBe(true);
    expect(sheet.queryByText(/UNKNOWN_EVENT|TRAILING|TP2/)).toBeNull();
    expect(mutate).not.toHaveBeenCalled();
    expect(partialMutate).not.toHaveBeenCalled();
    expect(breakevenMutate).not.toHaveBeenCalled();
  });

  it("reads market data only after authorizing the requested detail and prefers its Core chart numbers", () => {
    detailState = { ...detailState, data: { ...(detailState.data as object), item: { ...activeItem, chart: exampleChartPlan } } };
    render(<Recommendations />);
    expect(marketRead).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("فتح التحليل"));
    const chart = within(screen.getByRole("region", {name: "رسم التوصية"}));
    expect(marketRead).toHaveBeenCalledWith({asset:"BTCUSDT", market:"Futures"}, expect.objectContaining({enabled:true}));
    expect(chart.getByText("100")).toBeTruthy();
    expect(chart.getByText("60%")).toBeTruthy();
    expect(chart.queryByText("70000")).toBeNull();
  });

  it("keeps a mismatched read private and retries the same deep link without reopening the sheet", () => {
    const refetch = vi.fn();
    const matching = detailState.data;
    window.history.replaceState(null, "", `/recommendations?ref=${encodeURIComponent(activeItem.public_ref)}&keep=1#recommendations`);
    const exactUrl = new URL(window.location.href);
    detailState = { ...detailState, isFetching: true, data: { ...(matching as object), item: { ...activeItem, public_ref: "OTHER-TRADE" } }, refetch };
    const view = render(<Recommendations />);
    const sheet = within(screen.getByRole("region", {name:"تفاصيل الصفقة والمتابعة"}));
    const assertWithheld = () => {
      expect(sheet.queryByText("OTHER-TRADE")).toBeNull();
      expect(sheet.queryByText("وقف الخسارة الحالي")).toBeNull();
      expect(sheet.queryByText("طلب إغلاق يدوي كامل")).toBeNull();
      expect(sheet.queryByRole("region", {name:"رسم التوصية"})).toBeNull();
      expect(marketRead).not.toHaveBeenCalled();
    };
    expect(sheet.getByRole("status").textContent).toBe("جارٍ تحميل تفاصيل السجل المطلوب…");
    expect(sheet.queryByRole("button", {name:"إعادة القراءة"})).toBeNull();
    assertWithheld();
    detailState = {...detailState, isFetching: false};
    view.rerender(<Recommendations />);
    expect(sheet.getByRole("alert").textContent).toBe("تعذر فتح هذه التوصية.");
    assertWithheld();
    fireEvent.click(sheet.getByRole("button", {name:"إعادة القراءة"}));
    expect(refetch.mock.calls).toEqual([[{cancelRefetch:false}]]);
    expect(detailRead).toHaveBeenLastCalledWith({publicRef:activeItem.public_ref}, {enabled:true});
    expect(window.location.href).toBe(exactUrl.href);
    detailState = {...detailState, isFetching: true};
    view.rerender(<Recommendations />);
    expect(sheet.getByRole("status").textContent).toBe("جارٍ تحميل تفاصيل السجل المطلوب…");
    expect(sheet.queryByRole("button", {name:"إعادة القراءة"})).toBeNull();
    detailState = {...detailState, isFetching: false, data:matching};
    view.rerender(<Recommendations />);
    expect(sheet.getByText("وقف الخسارة الحالي")).toBeTruthy();
    expect(sheet.getByRole("region", {name:"رسم التوصية"})).toBeTruthy();
    expect(mutate).not.toHaveBeenCalled();
    expect(cancelMutate).not.toHaveBeenCalled();
    expect(partialMutate).not.toHaveBeenCalled();
    expect(breakevenMutate).not.toHaveBeenCalled();
    expect(entryUpdateMutate).not.toHaveBeenCalled();
  });

  it("shows saved prices only from the authorized detail response", () => {
    detailState = { ...detailState, data: { ...(detailState.data as object), item: { ...activeItem, targets: [{ price: "76543.001" }] } } };
    render(<Recommendations />);
    expect(screen.queryByRole("region", {name:"رسم التوصية"})).toBeNull();
    fireEvent.click(screen.getByText("فتح التحليل"));
    const chart = within(screen.getByRole("region", {name:"رسم التوصية"}));
    expect(chart.getByText("76543.001").closest("li")?.textContent).toContain("الهدف 1");
  });

  it("offers an in-place read retry on transport failure and never falls back to list prices", () => {
    const refetch = vi.fn();
    detailState = { isLoading: false, isError: true, refetch };
    render(<Recommendations />);
    fireEvent.click(screen.getByText("فتح التحليل"));
    const sheet = within(screen.getByRole("region", {name:"تفاصيل الصفقة والمتابعة"}));
    expect(sheet.queryByRole("region", {name:"رسم التوصية"})).toBeNull();
    expect(sheet.getByRole("alert").textContent).toBe("تعذر فتح هذه التوصية.");
    fireEvent.click(sheet.getByRole("button", {name:"إعادة القراءة"}));
    expect(refetch.mock.calls).toEqual([[{cancelRefetch:false}]]);
    expect(mutate).not.toHaveBeenCalled();
  });

  it.each([
    ["ACTIVATED", "طلب إغلاق يدوي كامل", partialMutate],
    ["ACTIVATED", "طلب إغلاق جزئي", mutate],
    ["ACTIVATED", "طلب إغلاق يدوي كامل", breakevenMutate],
    ["WATCHLIST", "طلب إلغاء التتبع", entryUpdateMutate],
    ["PENDING_ACTIVATION", "طلب تعديل الدخول", cancelMutate],
  ] as const)("locks management while another request is pending for %s", (status, action, pending) => {
    detailState = { ...detailState, data: { ...(detailState.data as object), item: { ...activeItem, status } } };
    const {rerender} = render(<Recommendations />);
    fireEvent.click(screen.getByText("فتح التحليل"));
    const controls = screen.getByRole("group", {name:"إدارة السجل"});
    pendingAction = pending;
    rerender(<Recommendations />);
    expect((controls as HTMLFieldSetElement).disabled).toBe(true);
    expect(screen.getAllByRole("status").some(el => el.textContent?.includes("انتظار الرد وتحديث القراءة"))).toBe(true);
    const request = within(controls).getByRole("button", {name:action}) as HTMLButtonElement;
    expect(request.matches(":disabled")).toBe(true);
    request.click();
    expect(within(controls).queryByRole("button", {name:/تأكيد/})).toBeNull();
    expect(screen.getByRole("button", {name:"إغلاق التفاصيل"}).matches(":disabled")).toBe(false);
    pendingAction = undefined;
    rerender(<Recommendations />);
    expect(request.matches(":disabled")).toBe(false);
    expect(screen.queryByText(/جارٍ انتظار الرد/)).toBeNull();
  });

  it("requires explicit confirmation before close and sends only public_ref with an idempotency key", () => {
    render(<Recommendations />);
    fireEvent.click(screen.getByText("فتح التحليل"));
    expect(screen.getByText("طلب إغلاق يدوي كامل")).toBeTruthy();
    expect(mutate).not.toHaveBeenCalled();

    fireEvent.click(screen.getByText("طلب إغلاق يدوي كامل"));
    expect(screen.getByText("تأكيد الإغلاق الكامل")).toBeTruthy();
    fireEvent.click(screen.getByText("تأكيد الإغلاق الكامل"));
    expect(mutate).toHaveBeenCalledWith({ publicRef: "USR-000012/T-0003", idempotencyKey: "close-command-key-0001" });
  });

  it.each([
    {kind:"closed", from:"ACTIVATED", to:"CLOSED", other:"CANCELLED", before:"طلب إغلاق يدوي كامل", confirm:"تأكيد الإغلاق الكامل", prefix:"تم إغلاق", detail:"بسعر Core 70200"},
    {kind:"cancelled", from:"WATCHLIST", to:"CANCELLED", other:"CLOSED", before:"طلب إلغاء التتبع", confirm:"تأكيد الإلغاء", prefix:"تم إلغاء التتبع المعلق", detail:"لم يُسجل سعر خروج أو ربح/خسارة"},
  ] as const)("keeps the $kind receipt only on the same matching terminal record", async ({kind,from,to,other,before,confirm,prefix,detail}) => {
    const showRecord = (status:string, public_ref = activeItem.public_ref) => {
      detailState = {...detailState,data:{item:{...activeItem,status,public_ref}}};
    };
    showRecord(from);
    const view = render(<Recommendations/>);
    fireEvent.click(screen.getByText("فتح التحليل"));
    fireEvent.click(screen.getByRole("button",{name:before}));
    fireEvent.click(screen.getByRole("button",{name:confirm}));
    const action = kind === "closed" ? mutate : cancelMutate;
    expect(action).toHaveBeenCalledWith({publicRef:activeItem.public_ref,idempotencyKey:"close-command-key-0001"});
    const [{onSuccess}] = terminalCallbacks[kind].mock.calls.at(-1)!;
    const result = {public_ref:activeItem.public_ref, status:to, close_price:kind === "closed" ? 70200 : null, replayed:true};
    const receipt = `${prefix}${kind === "closed" ? " " : " لـ "}${activeItem.public_ref}${kind === "closed" ? " " : ". "}${detail} (إعادة آمنة).`;
    await act(async () => {showRecord(to); await onSuccess(result);});
    expect(screen.getByText(receipt)).toBeTruthy();
    expect(screen.queryByRole("button",{name:confirm})).toBeNull();
    showRecord(other);view.rerender(<Recommendations/>);
    expect(screen.queryByText(receipt)).toBeNull();
    const otherRef = "USR-000012/T-0004";
    const nextRow = {...activeItem, public_ref:otherRef, display_ref:otherRef};
    recommendationState = {...recommendationState,data:{items:[activeItem,nextRow]}};
    view.rerender(<Recommendations/>);
    fireEvent.click(screen.getByRole("button",{name:"إغلاق التفاصيل"}));
    fireEvent.click(screen.getAllByText("فتح التحليل")[1]);
    await act(async () => {showRecord(to,otherRef); await onSuccess(result);});
    expect(screen.queryByText(receipt)).toBeNull();
    expect(action).toHaveBeenCalledTimes(1);
  });

  it("does not offer a duplicate close action for a Core-closed record", () => {
    detailState = { ...detailState, data: { ...(detailState.data as object), item: { ...activeItem, status: "CLOSED" } } };
    render(<Recommendations />);
    fireEvent.click(screen.getByText("فتح التحليل"));
    expect(screen.queryByText("طلب إغلاق يدوي كامل")).toBeNull();
    expect(screen.getByText("هذا السجل طرفي بالفعل؛ لا يظهر أمر إغلاق أو إلغاء مكرر.")).toBeTruthy();
  });

  it.each(["WATCHLIST", "PENDING_ACTIVATION"])("confirms only the latest requested management action for %s", (status) => {
    detailState = {...detailState, data: {...(detailState.data as object), item: {...activeItem, status}}};
    render(<Recommendations />);
    fireEvent.click(screen.getByText("فتح التحليل"));
    const controls = within(screen.getByRole("group", {name:"إدارة السجل"}));
    const entry = controls.getByRole("spinbutton", {name:"سعر الدخول الجديد"}) as HTMLInputElement;
    const button = (name: string) => controls.getByRole("button", {name});
    fireEvent.change(entry, {target:{value:"70500"}});
    fireEvent.click(button("طلب تعديل الدخول"));
    expect(button("تأكيد تعديل الدخول")).toBeTruthy();
    fireEvent.click(button("طلب إلغاء التتبع"));
    expect(button("تأكيد الإلغاء")).toBeTruthy();
    expect(controls.queryByRole("button", {name:"تأكيد تعديل الدخول"})).toBeNull();
    expect(entry.value).toBe("70500");
    fireEvent.click(button("طلب تعديل الدخول"));
    expect(button("تأكيد تعديل الدخول")).toBeTruthy();
    expect(controls.queryByRole("button", {name:"تأكيد الإلغاء"})).toBeNull();
    expect(entryUpdateMutate).not.toHaveBeenCalled();
    expect(cancelMutate).not.toHaveBeenCalled();
  });

  it("offers cancellation without a market price for a pending Core record", () => {
    detailState = { ...detailState, data: { ...(detailState.data as object), item: { ...activeItem, status: "WATCHLIST" } } };
    Object.defineProperty(globalThis, "crypto", { configurable: true, value: { randomUUID: () => "cancel-command-key-0001" } });
    render(<Recommendations />);
    fireEvent.click(screen.getByText("فتح التحليل"));
    expect(screen.getByText("طلب إلغاء التتبع")).toBeTruthy();
    expect(within(screen.getByRole("region",{name:"إدارة التوصية"})).getByText("لا مركز مفتوح")).toBeTruthy();
    expect(screen.queryByText("طلب إغلاق يدوي كامل")).toBeNull();
    fireEvent.click(screen.getByText("طلب إلغاء التتبع"));
    fireEvent.click(screen.getByText("تأكيد الإلغاء"));
    expect(cancelMutate).toHaveBeenCalledWith({ publicRef: "USR-000012/T-0003", idempotencyKey: "cancel-command-key-0001" });
  });

  it("requires explicit confirmation before updating the entry of a pending Core record", () => {
    detailState = { ...detailState, data: { ...(detailState.data as object), item: { ...activeItem, status: "WATCHLIST" } } };
    Object.defineProperty(globalThis, "crypto", { configurable: true, value: { randomUUID: () => "entry-update-key-0001" } });
    render(<Recommendations />);
    fireEvent.click(screen.getByText("فتح التحليل"));
    fireEvent.change(screen.getByLabelText("سعر الدخول الجديد"), { target: { value: "70125" } });
    fireEvent.click(screen.getByText("طلب تعديل الدخول"));
    expect(entryUpdateMutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("تأكيد تعديل الدخول"));
    expect(entryUpdateMutate).toHaveBeenCalledWith({ publicRef: "USR-000012/T-0003", entry: 70125, idempotencyKey: "entry-update-key-0001" });
  });

  it("requires a new review if the first pending-entry confirmation no longer matches the Core read", () => {
    const next = {...activeItem,status:"WATCHLIST"};
    detailState = {...detailState,data:{item:next}};
    const newKey = vi.fn().mockReturnValueOnce("entry-first-key-0001").mockReturnValueOnce("entry-review-key-0002");
    Object.defineProperty(globalThis,"crypto",{configurable:true,value:{randomUUID:newKey}});
    const view = render(<Recommendations />);
    fireEvent.click(screen.getByText("فتح التحليل"));
    const field = screen.getByLabelText("سعر الدخول الجديد") as HTMLInputElement;
    fireEvent.change(field,{target:{value:"70125"}});
    fireEvent.click(screen.getByText("طلب تعديل الدخول"));
    const firstConfirmation = screen.getByRole("button", {name:"تأكيد تعديل الدخول"});
    detailState = {...detailState,data:{item:{...next,entry:70050}}};
    view.rerender(<Recommendations />);
    fireEvent.click(firstConfirmation);
    const oldAction = screen.queryByRole("button", {name:"تأكيد تعديل الدخول"});
    if (oldAction) fireEvent.click(oldAction);
    expect(entryUpdateMutate).not.toHaveBeenCalled();
    expect(screen.getByText(/تغيّر سعر الدخول المسجّل/)).toBeTruthy();
    expect(field.value).toBe("70125");
    fireEvent.click(screen.getByRole("button", {name:"طلب تعديل الدخول"}));
    expect(entryUpdateMutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", {name:"تأكيد تعديل الدخول"}));
    expect(entryUpdateMutate.mock.calls).toEqual([[{publicRef:next.public_ref, entry:70125, idempotencyKey:"entry-review-key-0002"}]]);
  });

  it("only rechecks the exact entry attempt after a newer read", async () => {
    const next = {...activeItem,status:"PENDING_ACTIVATION"};
    detailState = {...detailState,data:{item:next}};
    const view = render(<Recommendations />);
    fireEvent.click(screen.getByText("فتح التحليل"));
    fireEvent.change(screen.getByLabelText("سعر الدخول الجديد"),{target:{value:"70125"}});
    fireEvent.click(screen.getByRole("button", {name:"طلب تعديل الدخول"}));
    fireEvent.click(screen.getByRole("button", {name:"تأكيد تعديل الدخول"}));
    act(() => terminalCallbacks.entry.mock.calls.at(-1)![0].onError(new Error("CAPITALGUARD_CORE_TIMEOUT"), entryUpdateMutate.mock.calls[0][0]));
    detailState = {...detailState,data:{item:{...next,entry:70125}}};
    view.rerender(<Recommendations />);
    await screen.findByText("الحالة: غير مؤكدة");
    readCommandOutcome.mockClear();
    fireEvent.click(screen.getByRole("button", {name:"تحقق من إيصال المحاولة دون إعادة إرسال الأمر"}));
    await waitFor(() => expect(readCommandOutcome).toHaveBeenCalledWith({accountId:1,publicRef:activeItem.public_ref,action:"entry",reviewValue:70125,idempotencyKey:"close-command-key-0001"}));
    expect(entryUpdateMutate).toHaveBeenCalledTimes(1);
  });

  it("rejects an unchanged or non-positive pending entry in the client before an action is requested", () => {
    detailState = { ...detailState, data: { ...(detailState.data as object), item: { ...activeItem, status: "PENDING_ACTIVATION" } } };
    render(<Recommendations />);
    fireEvent.click(screen.getByText("فتح التحليل"));
    fireEvent.click(screen.getByText("طلب تعديل الدخول"));
    expect(screen.getByText("أدخل سعر دخول موجباً قبل طلب التعديل.")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("سعر الدخول الجديد"), { target: { value: "70000" } });
    fireEvent.click(screen.getByText("طلب تعديل الدخول"));
    expect(screen.getByText("أدخل سعراً مختلفاً عن قيمة الدخول الحالية قبل طلب التعديل.")).toBeTruthy();
    expect(entryUpdateMutate).not.toHaveBeenCalled();
  });

  it("requires an in-range percentage and explicit confirmation before partial close", () => {
    Object.defineProperty(globalThis, "crypto", { configurable: true, value: { randomUUID: () => "partial-command-key-001" } });
    render(<Recommendations />);
    fireEvent.click(screen.getByText("فتح التحليل"));
    fireEvent.change(screen.getByLabelText("نسبة الإغلاق الجزئي"), { target: { value: "25" } });
    fireEvent.click(screen.getByText("طلب إغلاق جزئي"));
    expect(partialMutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("تأكيد الإغلاق الجزئي"));
    expect(partialMutate).toHaveBeenCalledWith({ publicRef: "USR-000012/T-0003", closePercent: 25, idempotencyKey: "partial-command-key-001" });
  });

  it("rejects a full or oversized percentage in the client before an action is requested", () => {
    render(<Recommendations />);
    fireEvent.click(screen.getByText("فتح التحليل"));
    fireEvent.change(screen.getByLabelText("نسبة الإغلاق الجزئي"), { target: { value: "100" } });
    fireEvent.click(screen.getByText("طلب إغلاق جزئي"));
    expect(screen.getByText("أدخل نسبة موجبة أقل من المتبقي (100%). الإغلاق الكامل له إجراء منفصل.")).toBeTruthy();
    expect(partialMutate).not.toHaveBeenCalled();
  });

  it("blocks first partial confirmation when a matching refresh makes its requested size invalid", () => {
    const view = render(<Recommendations />);
    fireEvent.click(screen.getByText("فتح التحليل"));
    const field = screen.getByLabelText("نسبة الإغلاق الجزئي") as HTMLInputElement;
    fireEvent.change(field, {target:{value:"25"}});
    fireEvent.click(screen.getByText("طلب إغلاق جزئي"));
    expect(screen.getByRole("button", {name:"تأكيد الإغلاق الجزئي"}).matches(":disabled")).toBe(false);
    detailState = {...detailState, data: {item:{...activeItem,open_size_percent:20}}};
    view.rerender(<Recommendations />);
    const confirm = screen.getByRole("button", {name:"تأكيد الإغلاق الجزئي"});
    fireEvent.click(confirm);
    expect(partialMutate).not.toHaveBeenCalled();
    expect(confirm.matches(":disabled")).toBe(true);
    expect(screen.getByText(/تغيّر الحجم المتبقي\. راجع النسبة/)).toBeTruthy();
    expect(screen.queryByText(/تأكيد مطلوب: سيغلق Core نسبة 25%/)).toBeNull();
    expect(field.value).toBe("25");
    fireEvent.change(field, {target:{value:"10"}});
    fireEvent.click(screen.getByText("طلب إغلاق جزئي"));
    fireEvent.click(screen.getByRole("button", {name:"تأكيد الإغلاق الجزئي"}));
    expect(partialMutate.mock.calls).toEqual([[{publicRef:activeItem.public_ref,closePercent:10,idempotencyKey:"close-command-key-0001"}]]);
  });

  it("only rechecks the exact partial attempt after size falls", async () => {
    const view = render(<Recommendations />);
    fireEvent.click(screen.getByText("فتح التحليل"));
    fireEvent.change(screen.getByLabelText("نسبة الإغلاق الجزئي"), {target:{value:"25"}});
    fireEvent.click(screen.getByText("طلب إغلاق جزئي"));
    fireEvent.click(screen.getByRole("button", {name:"تأكيد الإغلاق الجزئي"}));
    act(() => terminalCallbacks.partial.mock.calls.at(-1)![0].onError(new Error("CAPITALGUARD_CORE_TIMEOUT"), partialMutate.mock.calls[0][0]));
    detailState = {...detailState, data: {item:{...activeItem,open_size_percent:20}}};
    view.rerender(<Recommendations />);
    await screen.findByText("الحالة: غير مؤكدة");
    readCommandOutcome.mockClear();
    fireEvent.click(screen.getByRole("button", {name:"تحقق من إيصال المحاولة دون إعادة إرسال الأمر"}));
    await waitFor(() => expect(readCommandOutcome).toHaveBeenCalledWith({accountId:1,publicRef:activeItem.public_ref,action:"partial",reviewValue:25,idempotencyKey:"close-command-key-0001"}));
    expect(partialMutate).toHaveBeenCalledTimes(1);
  });

  it("requires explicit confirmation before moving an activated trade stop to Core-held breakeven", () => {
    Object.defineProperty(globalThis, "crypto", { configurable: true, value: { randomUUID: () => "breakeven-command-01" } });
    render(<Recommendations />);
    fireEvent.click(screen.getByText("فتح التحليل"));
    fireEvent.click(screen.getByText("طلب تحريك الوقف إلى التعادل"));
    expect(breakevenMutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("تأكيد التحريك إلى التعادل"));
    expect(breakevenMutate).toHaveBeenCalledWith({ publicRef: "USR-000012/T-0003", idempotencyKey: "breakeven-command-01" });
  });
  it.each([
    {status:"ACTIVATED", request:"طلب إغلاق جزئي", confirmation:"تأكيد الإغلاق الجزئي", effect:/25%.*من الحجم الأصلي/, irreversible:/لا يُعاد فتحه/, mutation:partialMutate, input:"نسبة الإغلاق الجزئي", amount:"25"},
    {status:"ACTIVATED", request:"طلب تحريك الوقف إلى التعادل", confirmation:"تأكيد التحريك إلى التعادل", effect:/69000.*70000/, irreversible:/لا يوجد زر تراجع/, mutation:breakevenMutate},
    {status:"ACTIVATED", request:"طلب إغلاق يدوي كامل", confirmation:"تأكيد الإغلاق الكامل", effect:/كامل الحجم المتبقي/, irreversible:/لا يمكن إعادة فتحه/, mutation:mutate},
    {status:"WATCHLIST", request:"طلب تعديل الدخول", confirmation:"تأكيد تعديل الدخول", effect:/70000.*71000/, irreversible:/فقط ما دام السجل غير مفعّل/, mutation:entryUpdateMutate, input:"سعر الدخول الجديد", amount:"71000"},
    {status:"PENDING_ACTIVATION", request:"طلب إلغاء التتبع", confirmation:"تأكيد الإلغاء", effect:/التتبع المعلق فقط/, irreversible:/لا يوجد استئناف/, mutation:cancelMutate},
  ])("shows state, size, effect and irreversibility before each write: $request", ({status,request,confirmation,effect,irreversible,mutation,input,amount}) => {
    detailState={...detailState,data:{as_of:"2026-12-19T02:35:20Z",item:{...activeItem,status,open_size_percent:63.75}}};
    render(<Recommendations/>);
    fireEvent.click(screen.getByText("فتح التحليل"));
    const panel=within(screen.getByRole("region",{name:"إدارة التوصية"}));
    fireEvent.click(screen.getByRole("button",{name:"انتقل إلى إدارة التوصية"}));
    expect(document.activeElement).toBe(panel.getByRole("heading",{name:"إدارة التوصية"}));
    if(input) fireEvent.change(panel.getByLabelText(input),{target:{value:amount}});
    fireEvent.click(panel.getByRole("button",{name:request}));
    const review=within(panel.getByRole("region",{name:"مراجعة إجراء الإدارة"}));
    const facts=review.getByText("الحالة عند المراجعة").parentElement!.parentElement!;
    expect(facts.textContent).toContain(status === "ACTIVATED" ? "صفقة مفعّلة" : status === "WATCHLIST" ? "قيد المتابعة" : "بانتظار التفعيل");
    expect(facts.textContent).toContain(status === "ACTIVATED" ? "63.75%" : "لا مركز مفتوح");
    expect(review.getByText("2026-12-19 02:35:20 UTC")).toBeTruthy();
    expect(review.getByRole("heading").parentElement!.textContent).toMatch(effect);
    expect(review.getByText(irreversible)).toBeTruthy();
    expect(review.getByRole("button",{name:confirmation})).toBeTruthy();
    expect(mutation).not.toHaveBeenCalled();
  });

  it("blocks full close when reviewed size changes even if the record is still active", () => {
    const view=render(<Recommendations/>);
    fireEvent.click(screen.getByText("فتح التحليل"));
    fireEvent.click(screen.getByText("طلب إغلاق يدوي كامل"));
    detailState={...detailState,data:{item:{...activeItem,open_size_percent:99}}};
    view.rerender(<Recommendations/>);
    expect(screen.getByText(/تغيّرت شروط السجل المعروضة/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button",{name:"تأكيد الإغلاق الكامل"}));
    expect(mutate).not.toHaveBeenCalled();
  });

  it("shows a journaled refusal after reload, without leaking raw backend text", async () => {
    render(<Recommendations/>);
    fireEvent.click(screen.getByText("فتح التحليل"));
    fireEvent.click(screen.getByText("طلب إغلاق يدوي كامل"));
    fireEvent.click(screen.getByText("تأكيد الإغلاق الكامل"));
    fireEvent.click(screen.getByText("تأكيد الإغلاق الكامل"));
    expect(mutate).toHaveBeenCalledTimes(1);
    readCommandOutcome.mockResolvedValue({state:"REFUSED",action:"close",receipt:null,reason:"internal detail"});
    act(() => terminalCallbacks.closed.mock.calls.at(-1)![0].onError(new Error("CAPITALGUARD_CORE_API_409:OWNED_TRADE_ATTEMPT_REFUSED"), mutate.mock.calls[0][0]));
    await screen.findByText("الحالة: مرفوض من Core");
    fireEvent.click(screen.getByRole("button", {name:"إغلاق التفاصيل"}));
    fireEvent.click(screen.getByText("فتح التحليل"));
    await screen.findByText("الحالة: مرفوض من Core");
    const panel=within(screen.getByRole("region",{name:"إيصال محاولة إدارة الصفقة"}));
    expect(panel.queryByText(/internal detail/)).toBeNull();
    expect(panel.queryByRole("button",{name:"أعد المحاولة بنفس الطلب"})).toBeNull();
    expect(mutate).toHaveBeenCalledTimes(1);
  });

  it("keeps the Core partial result visible even if refreshing the detail fails", async () => {
    detailState = {...detailState,refetch:vi.fn().mockRejectedValue(new Error("Offline"))};
    const view=render(<Recommendations/>);
    fireEvent.click(screen.getByText("فتح التحليل"));
    fireEvent.change(screen.getByLabelText("نسبة الإغلاق الجزئي"),{target:{value:"25"}});
    fireEvent.click(screen.getByText("طلب إغلاق جزئي"));
    fireEvent.click(screen.getByText("تأكيد الإغلاق الجزئي"));
    await act(async () => terminalCallbacks.partial.mock.calls.at(-1)![0].onSuccess({public_ref:activeItem.public_ref,closed_percent:25,partial_close_price:71111.123,remaining_open_size_percent:63.75,replayed:false}));
    expect(screen.getByText(/المتبقي 63.75%/)).toBeTruthy();
    detailState={...detailState,isError:true};
    view.rerender(<Recommendations/>);
    expect(screen.getByText(/سعر Core 71111.123/)).toBeTruthy();
    expect(screen.getByText("تعذر فتح هذه التوصية.")).toBeTruthy();
  });

  it("shows the stored phase, stop, ordered targets, shares and measured remaining together without deriving a result", () => {
    const a = {...activeItem, open_size_percent:63.75, targets:[{price:"71500.125",close_percent:"36.25"},{price:72900,percent:50},{price:73500}],
      timeline:[{event_type:"SOURCE_PARTIAL",event_timestamp:"2026-12-19T05:35:20+03:00"},{event_type:"TP1_HIT",event_timestamp:"2026-12-19T02:34:20Z"}]};
    const b = {...a,public_ref:"PENDING-COPY",display_ref:"PENDING-COPY",asset:"ETHUSDT",status:"PENDING_ACTIVATION",open_size_percent:100,timeline:[]};
    const c = {...a,public_ref:"CLOSED-COPY",display_ref:"CLOSED-COPY",asset:"SOLUSDT",status:"CLOSED",open_size_percent:0};
    recommendationState = {...recommendationState, data:{items:[a,b,c]}};
    render(<Recommendations/>);
    const cards = screen.getAllByRole("article");
    expect(cards.map(card => within(card).getByRole("heading",{level:2}).textContent)).toEqual(["BTCUSDT","ETHUSDT","SOLUSDT"]);
    const first = within(cards[0]);
    expect(first.queryByText(/مرحلة المتابعة المسجّلة|إغلاق جزئي تبعاً للمصدر|2026-12-19 02:35:20 UTC|العائد|المخاطرة|USR-000012/)).toBeNull();
    expect(first.getByText("وقف الخسارة").nextElementSibling?.textContent).toBe("69000");
    expect(first.queryByText(/المتبقي/)).toBeNull();
    const targets = within(first.getByRole("list", {name:"الأهداف بالترتيب المسجّل"})).getAllByRole("listitem");
    expect(targets.map(target=>target.firstElementChild?.textContent)).toEqual(["الهدف 1","الهدف 2","الهدف 3"]);
    expect(within(targets[0]).getByText("71500.125")).toBeTruthy();
    expect(within(targets[0]).getByText("36.25%")).toBeTruthy();
    expect(within(targets[1]).getByText("50%")).toBeTruthy();
    expect(within(targets[2]).getByText("الحصة: غير متاحة")).toBeTruthy();
    for (const card of cards) expect(within(card).queryByText(/العائد|المتبقي/)).toBeNull();
    expect(detailRead.mock.calls.every(([,options])=>!options.enabled)).toBe(true);
    detailState = {...detailState,data:{item:a}};
    fireEvent.click(first.getByRole("button",{name:"فتح التحليل"}));
    const detail = within(screen.getByRole("region",{name:"تفاصيل الصفقة والمتابعة"}));
    const result = within(detail.getByRole("region",{name:"أساس النتيجة"}));
    expect(result.getByText("الحجم المتبقي").nextElementSibling?.textContent).toBe("63.75%");
    expect(result.getByText(/العائد الجزئي أو الكلي: لا ترد القيمة أو أساسها/)).toBeTruthy();
    const timeline = within(detail.getByRole("region",{name:"الخط الزمني لدورة الحياة"}));
    expect(timeline.getByText("إغلاق جزئي تبعاً للمصدر")).toBeTruthy();
    expect(timeline.getByText("2026-12-19 02:35:20 UTC").getAttribute("dir")).toBe("ltr");
    for (const action of [mutate,cancelMutate,partialMutate,breakevenMutate,entryUpdateMutate]) expect(action).not.toHaveBeenCalled();
  });

  it("does not invent an amount, target or phase from partial prices and absent fields", () => {
    const item = {...activeItem,open_size_percent:undefined,stop_loss:0,targets:undefined,timeline:undefined};
    recommendationState = {...recommendationState,data:{items:[item]}};
    detailState = {...detailState,data:{item}};
    render(<Recommendations/>);
    const card = within(screen.getByRole("article"));
    expect(card.queryByText(/المتبقي/)).toBeNull();
    expect(card.getByText("وقف الخسارة").nextElementSibling?.textContent).toBe("غير متاح");
    expect(card.getByText("لا أهداف مسجلة")).toBeTruthy();
    expect(card.queryByText(/أحداث/)).toBeNull();
    fireEvent.click(card.getByRole("button",{name:"فتح التحليل"}));
    const sheet = within(screen.getByRole("region",{name:"تفاصيل الصفقة والمتابعة"}));
    expect(sheet.getByText("الحجم المتبقي").nextElementSibling?.textContent).toBe("غير متاح");
    expect(sheet.getByText("سجل الأحداث غير متاح في هذه القراءة.")).toBeTruthy();
    expect(sheet.getByRole("region",{name:"أساس النتيجة"}).textContent).not.toMatch(/0%|100%/);
  });

  it("shows only recorded personal level hits and presents Core tie order from oldest to newest", () => {
    const first = {event_type:"ACTIVATED",event_timestamp:"2026-12-19T02:34:20Z"};
    const sameInstantOlder = {event_type:"TP1_HIT",event_timestamp:"2026-12-19T05:35:20+03:00"};
    const sameInstantNewer = {event_type:"SOURCE_PARTIAL",event_timestamp:"2026-12-19T02:35:20Z"};
    const item = {...activeItem, open_size_percent:63.75, source:{public_ref:"SRC-123"},
      targets:[{price:71500,close_percent:36.25},{price:72900}], timeline:[sameInstantNewer,sameInstantOlder,first],
      protection:{mode:"TRAILING",active:true,trailing_value:3,break_even_after_profit_pct:null}};
    detailState = {...detailState,data:{item}};
    render(<Recommendations/>);
    fireEvent.click(screen.getByText("فتح التحليل"));
    const sheet = within(screen.getByRole("region", {name:"تفاصيل الصفقة والمتابعة"}));
    const firstTarget = within(sheet.getByText("الهدف 1").closest("li")!);
    expect(firstTarget.getByText("36.25%")).toBeTruthy();
    expect(firstTarget.getByText("تحقق مسجّل")).toBeTruthy();
    const secondTarget = within(sheet.getByText("الهدف 2").closest("li")!);
    expect(secondTarget.getAllByText("غير متاح")).toHaveLength(2);
    const stop = within(sheet.getByText("وقف الخسارة الحالي").closest("li")!);
    expect(stop.getByText("غير متاح")).toBeTruthy();
    expect(stop.getByText("وقف متحرك")).toBeTruthy();
    const timeline = within(sheet.getByRole("region", {name:"الخط الزمني لدورة الحياة"}));
    expect(timeline.getByText("SRC-123")).toBeTruthy();
    expect(timeline.getAllByRole("listitem").map(row=>row.firstElementChild?.textContent)).toEqual([
      "تفعيل الصفقة", "تحقق الهدف 1", "إغلاق جزئي تبعاً للمصدر",
    ]);
    expect(timeline.getAllByText("2026-12-19 02:35:20 UTC")).toHaveLength(2);
    const result = within(sheet.getByRole("region", {name:"أساس النتيجة"}));
    for(const title of ["أساس النتيجة الجزئية", "أساس النتيجة الكلية"]) expect(result.getByText(title).nextSibling?.textContent).toBe("غير متاح");
    expect(sheet.getByText("الحجم المتبقي").nextSibling?.textContent).toBe("63.75%");
    fireEvent.click(sheet.getByRole("button", {name:"انتقل إلى خطّ الزمن"}));
    expect(document.activeElement).toBe(timeline.getByRole("heading"));
    fireEvent.click(sheet.getByRole("button", {name:"انتقل إلى الرسم الكامل"}));
    expect(document.activeElement).toBe(sheet.getByRole("heading", {name:"الرسم الكامل"}));
    for (const action of [mutate,cancelMutate,partialMutate,breakevenMutate,entryUpdateMutate]) expect(action).not.toHaveBeenCalled();
  });

  it("passes the exact trade's optional recorded outcome to the existing chart without taking any action", () => {
    const item = {...activeItem, status:"CLOSED", open_size_percent:0, recorded_result:{
      closed:{value:"-1.2300",basis:"WEIGHTED_EXITS",coverage:"WEIGHTED_COMPLETE",reason:null},
      partial_exit:null, target_exits:[],
    }};
    detailState = {...detailState,data:{item}};
    render(<Recommendations/>);
    fireEvent.click(screen.getByText("فتح التحليل"));
    const sheet = within(screen.getByRole("region", {name:"تفاصيل الصفقة والمتابعة"}));
    const result = within(sheet.getByRole("region", {name:"أساس النتيجة"}));
    expect(result.getByText("-1.2300%")).toBeTruthy();
    expect(result.getByText(/خروجات موزونة/)).toBeTruthy();
    expect(result.getByText("الحجم المتبقي").nextElementSibling?.textContent).toBe("0%");
    for (const action of [mutate,cancelMutate,partialMutate,breakevenMutate,entryUpdateMutate]) expect(action).not.toHaveBeenCalled();
  });

  it("never attaches a hit to levels replaced later, or imports result fields or chart-only events", () => {
    const time = "2026-12-19T02:35:20Z";
    const item = {...activeItem, status:"CLOSED", open_size_percent:0,
      pnl_percentage:12.34, result_basis:"WEIGHTED_EXITS", targets:[{price:71500,close_percent:37.5},{price:72900,close_percent:62.5}],
      timeline:["MANUAL_CLOSE","TP2_HIT","SOURCE_TARGETS_UPDATED","SOURCE_SL_UPDATED","TP1_HIT","SL_HIT"].map(event_type=>({event_type,event_timestamp:time}))};
    detailState = {...detailState,data:{item}};
    const view=render(<Recommendations/>);
    fireEvent.click(screen.getByText("فتح التحليل"));
    const sheet = within(screen.getByRole("region", {name:"تفاصيل الصفقة والمتابعة"}));
    expect(within(sheet.getByText("الهدف 1").closest("li")!).getByText("غير متاح")).toBeTruthy();
    expect(within(sheet.getByText("الهدف 2").closest("li")!).getByText("تحقق مسجّل")).toBeTruthy();
    expect(within(sheet.getByText("وقف الخسارة الحالي").closest("li")!).getByText("غير متاح")).toBeTruthy();
    expect(sheet.getByText("تحقق الهدف 1")).toBeTruthy();
    expect(sheet.getByText("تحقق وقف الخسارة")).toBeTruthy();
    expect(sheet.getByText("الحجم المتبقي").nextSibling?.textContent).toBe("0%");
    expect(sheet.queryByText(/12.34|WEIGHTED_EXITS/)).toBeNull();
    detailState={...detailState,data:{item:{...item,timeline:[{event_type:"SL_HIT",event_timestamp:time}],
      chart:{...exampleChartPlan,events:[{event_type:"TP1_HIT",event_timestamp:time}]}}}};
    view.rerender(<Recommendations/>);
    expect(within(sheet.getByText("الهدف 1").closest("li")!).getByText("غير متاح")).toBeTruthy();
    expect(within(sheet.getByText("وقف الخسارة الحالي").closest("li")!).getByText("تحقق مسجّل")).toBeTruthy();
    expect(sheet.queryByText("تحقق الهدف 1")).toBeNull();
  });

  it("refreshes each existing read in place without opening a write or claiming a pending read is current", () => {
    const listRefresh = vi.fn(); const detailRefresh = vi.fn();
    recommendationState = {...recommendationState,refetch:listRefresh};
    detailState = {...detailState,refetch:detailRefresh};
    const view = render(<Recommendations/>);
    fireEvent.click(screen.getByRole("button",{name:"تحديث القائمة"}));
    expect(listRefresh).toHaveBeenCalledWith({cancelRefetch:false});
    expect(detailRefresh).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button",{name:"فتح التحليل"}));
    const sheet = within(screen.getByRole("region",{name:"تفاصيل الصفقة والمتابعة"}));
    fireEvent.click(sheet.getByRole("button",{name:"تحديث السجل"}));
    expect(detailRefresh).toHaveBeenCalledWith({cancelRefetch:false});
    expect(listRefresh).toHaveBeenCalledTimes(1);
    detailState = {...detailState,isFetching:true};
    view.rerender(<Recommendations/>);
    expect(sheet.getByText(/المعروض من القراءة السابقة/)).toBeTruthy();
    expect((sheet.getByRole("button",{name:"تحديث السجل"}) as HTMLButtonElement).disabled).toBe(true);
    for (const action of [mutate,cancelMutate,partialMutate,breakevenMutate,entryUpdateMutate]) expect(action).not.toHaveBeenCalled();
  });

});
