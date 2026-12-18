import React from "react";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

let queryState: Record<string, unknown>;
let recommendationsState: Record<string, unknown>;
let channelState: Record<string, unknown>;
let channelMutationPending: boolean;
const readChannels = vi.fn((_input: { afterId: number }) => channelState);
let ledgerState: Record<string, unknown>;
const ledgerRead = vi.fn((_input?: undefined, _options?: { refetchOnWindowFocus: boolean; retry: boolean }) => ledgerState);
const setFollowing = vi.fn();

vi.mock("@/components/DashboardLayout", () => ({ default: ({ children }: { children: React.ReactNode }) => <main>{children}</main> }));
vi.mock("@/components/CoreConnectionStatus", () => ({ default: () => <div>Core connected</div> }));
vi.mock("@/components/LiveSignalStatus", () => ({ default: () => <div>Signals live</div> }));
vi.mock("@/components/finance-ui", () => ({
  KpiCard: ({ label, value, change }: { label: string; value: string; change?: string }) => <div>{label}: {value} · {change}</div>,
  SectionTitle: ({ eyebrow, title, action }: { eyebrow?: string; title: string; action?: React.ReactNode }) => <div><h2>{eyebrow ? <span>{eyebrow}</span> : null}<span>{title}</span></h2>{action}</div>,
  StatusPill: ({ value }: { value: string }) => <span>{value}</span>,
}));
vi.mock("@/lib/trpc", () => ({
  trpc: { capitalguard: { core: { traderSnapshot: { useQuery: () => queryState } }, recommendations: { useQuery: () => recommendationsState }, privateLedgerSummary: { useQuery: (...args: Parameters<typeof ledgerRead>) => ledgerRead(...args) }, channelFollowing: { useQuery: (input: {afterId: number}) => readChannels(input) }, setChannelFollowing: { useMutation: () => ({ mutate: setFollowing, isPending: channelMutationPending }) } } },
}));

import Workspace from "./Workspace";

describe("Workspace R4.1 live read model", () => {
  afterEach(() => cleanup());

  beforeEach(() => {
    setFollowing.mockReset();
    readChannels.mockClear();
    channelMutationPending = false;
    ledgerRead.mockClear();
    ledgerState = {data: {row_count: 7, as_of_utc: "2026-12-17T00:00:00+00:00", scope: {kind: "ANALYST_SCALAR_RECOMMENDATIONS"}, outcome: {denominator: 4, wins: 3, losses: 0, breakeven: 1, win_rate_pct: "75.00", method: "summary_c_v1", basis_mix: {WEIGHTED_EXITS: 4}}}};
    channelState = { data: { items: [{ id: 7, title: "Fixture channel", following: true, version: "active-v1" }] } };
    queryState = {
      isLoading: false,
      isError: false,
      data: {
        ok: true,
        as_of: "2026-08-22T12:00:00Z",
        portfolio: { open_position_count: 1, positions: [{ id: 42, asset: "BTCUSDT", side: "LONG", entry: 70000, stop_loss: 69000, live_price: 70500, pnl_live_pct: 0.71, status: "ACTIVE", source_type: "RECOMMENDATION", targets: [{ price: 71000, percent: 100, hit: false }] }] },
        performance: {
          total_pnl_pct: 1.2,
          win_rate_pct: 75,
          result_contract: {
            value: "1.20",
            availability: "MEASURED",
            denominator: 4,
            not_capital_return: true,
            basis_mix: { WEIGHTED_EXITS: 3, LEGACY_LAST_EXIT: 1, EXITS_INCOMPLETE: 0 },
            excluded: { NO_RESULT: 2 },
            counts: { winning: 3, losing: 1, breakeven: 0 },
            win_rate_pct: { value: "75.00", numerator: 3, denominator: 4 },
          },
        },
        funnel: { activated: 3 },
      },
    };
    recommendationsState = {
      isLoading: false,
      isError: false,
      data: {
        items: [{ public_ref: "TRD-LIVE", display_ref: "TRD-LIVE", asset: "BTCUSDT", side: "LONG", status: "ACTIVATED", timeline: [{ event_type: "TRADE_ACTIVATED", event_timestamp: "2026-08-22T12:01:00Z" }] }],
      },
    };
  });

  it.each([false,true])("labels retained lifecycle counts and alerts only during refresh (retained rows: %s)", (hasRows) => {
    const prior = hasRows ? recommendationsState.data : {items:[]};
    recommendationsState = {fetchStatus:"fetching",isFetching:true,data:prior};
    const view = render(<Workspace/>);
    const lifecycle = () => within(screen.getByRole("heading",{name:/حالات سجلاتك/}).closest("article")!);
    const alerts = () => within(document.getElementById("workspace-read-alerts")!.closest("article")!);
    expect(alerts().getByRole("heading",{name:"تنبيهات آخر قراءة ناجحة"})).toBeTruthy();
    expect(lifecycle().getByText("آخر قراءة ناجحة")).toBeTruthy();
    expect(lifecycle().getAllByText(hasRows ? "1" : "0").length).toBeGreaterThan(0);
    expect(alerts().queryByText(/لا توجد حالياً/)).toBeNull();
    if (hasRows) expect(alerts().getByRole("link",{name:/BTCUSDT/}).getAttribute("href")).toBe("/recommendations?ref=TRD-LIVE");
    else expect(alerts().getByText("لم تُظهر آخر قراءة ناجحة سجلات مفتوحة أو معلقة تحتاج متابعة.")).toBeTruthy();

    recommendationsState = {fetchStatus:"idle",data:prior};view.rerender(<Workspace/>);
    expect(alerts().getByRole("heading",{name:"تنبيهات القراءة الحالية"})).toBeTruthy();
    expect(lifecycle().getByText("حالة المتابعة")).toBeTruthy();
    expect(lifecycle().queryByText("آخر قراءة ناجحة")).toBeNull();
    expect(lifecycle().getAllByText(hasRows ? "1" : "0").length).toBeGreaterThan(0);
    if (hasRows) expect(alerts().getByRole("link",{name:/BTCUSDT/})).toBeTruthy();
    else expect(alerts().getByText("لا توجد حالياً سجلات مفتوحة أو معلقة تحتاج متابعة.")).toBeTruthy();
  });

  const pauseNotice = /قراءة التوصيات المتتبعة متوقفة مؤقتاً/;
  it.each([
    ["paused", false, {fetchStatus:"paused"}, pauseNotice, pauseNotice],
    ["paused", true, {fetchStatus:"paused"}, pauseNotice, pauseNotice],
    ["failed", false, {fetchStatus:"idle",isError:true}, /تعذر تحميل حالات المتداول الآن/, /تنبيهات القراءة غير متاحة/],
    ["failed", true, {fetchStatus:"idle",isError:true}, /تعذر تحميل حالات المتداول الآن/, /تنبيهات القراءة غير متاحة/],
    ["first load", false, {fetchStatus:"fetching",isFetching:true,data:undefined}, /جارٍ تحميل/, /جارٍ تحميل/],
  ] as const)("never calls tracked alerts current when %s (retained rows: %s)", (_stateName, hasRows, state, lifecycleNotice, alertsNotice) => {
    const prior = hasRows ? recommendationsState.data : {items:[]};
    recommendationsState = {data:prior,...state};
    render(<Workspace/>);
    const lifecycle = within(screen.getByRole("heading",{name:/حالات سجلاتك/}).closest("article")!);
    const alerts = within(document.getElementById("workspace-read-alerts")!.closest("article")!);
    expect(alerts.getByRole("heading").textContent).not.toContain("الحالية");
    expect(alerts.getByRole("heading",{name:"تنبيهات السجلات المتتبعة"})).toBeTruthy();
    expect(lifecycle.queryByText(/^[01]$/)).toBeNull();
    expect(alerts.queryByRole("link",{name:/BTCUSDT/})).toBeNull();
    expect(alerts.queryByText(/لا توجد حالياً|لم تُظهر آخر قراءة/)).toBeNull();
    expect(lifecycle.getByText(lifecycleNotice)).toBeTruthy();
    expect(alerts.getByText(alertsNotice)).toBeTruthy();
  });

  it("opens the existing analyst directory without opening the private export summary", () => {
    render(<Workspace />);
    const directLink = screen.getByRole("link", {name: "ملفات المحللين والمقارنة"});
    expect(directLink.getAttribute("href")).toBe("/analysts");
    expect(ledgerRead).not.toHaveBeenCalled();
  });

  it("uses the private Core export scope and denominator verbatim, on demand", () => {
    const view = render(<Workspace />);
    expect(ledgerRead).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "عرض ملخص التصدير" }));
    expect(screen.getByText("صفوف النطاق: 7 · المقام: 4 مغلقة مقاسة")).toBeTruthy();
    expect(screen.getByText("75.00%")).toBeTruthy();
    expect(screen.getByText(/رابحة 3 · خاسرة 0 · متعادلة 1/)).toBeTruthy();
    ledgerState = {data: {row_count: 7, scope: {kind: "ANALYST_SCALAR_RECOMMENDATIONS"}, outcome: {denominator: 0, wins: 0, losses: 0, breakeven: 0, win_rate_pct: null, method: "summary_c_v1", basis_mix: {}}}};
    view.rerender(<Workspace />);
    expect(screen.getByText(/نسبة الفوز: لا نتيجة مقاسة/)).toBeTruthy();
    expect(screen.queryByText(/نسبة الفوز: 0%/)).toBeNull();
  });

  it("retries the same private summary in place and withholds numbers during failure and retry", () => {
    const successful = ledgerState.data;
    const refetch = vi.fn();
    ledgerState = {isError: true, data: successful, refetch};
    const view = render(<Workspace />);
    expect(ledgerRead).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", {name: "عرض ملخص التصدير"}));
    expect(screen.getByRole("alert").textContent).toContain("لم تُعرض أرقام جزئية");
    expect(screen.queryByText(/صفوف النطاق:/)).toBeNull();
    fireEvent.click(screen.getByRole("button", {name: "إعادة القراءة"}));
    expect(refetch.mock.calls).toEqual([[{cancelRefetch:false}]]);
    expect(ledgerRead).toHaveBeenLastCalledWith(undefined, {refetchOnWindowFocus:false, retry:false});
    ledgerState = {...ledgerState, isFetching:true};
    view.rerender(<Workspace />);
    expect(screen.getByRole("status").textContent).toContain("جارٍ قراءة ملخص التصدير");
    expect(screen.queryByText(/صفوف النطاق:/)).toBeNull();
    expect(screen.queryByRole("button", {name:"إعادة القراءة"})).toBeNull();
    ledgerState = {data:successful};
    view.rerender(<Workspace />);
    expect(screen.getByText("صفوف النطاق: 7 · المقام: 4 مغلقة مقاسة")).toBeTruthy();
    expect(screen.getByRole("button", {name:"إخفاء ملخص التصدير"}).getAttribute("aria-expanded")).toBe("true");
    expect(setFollowing).not.toHaveBeenCalled();
  });

  it("pauses and resumes channel following without changing the shown position", () => {
    const view = render(<Workspace />);
    fireEvent.click(screen.getByRole("button", { name: "إدارة متابعة القنوات" }));
    fireEvent.click(screen.getByRole("button", { name: "إيقاف متابعة الإشارات الجديدة" }));
    expect(setFollowing).toHaveBeenLastCalledWith({ watchId: 7, following: false, expectedVersion: "active-v1" });
    channelState = { data: { items: [{ id: 7, title: "Fixture channel", following: false, version: "paused-v2" }] } };
    view.rerender(<Workspace />);
    fireEvent.click(screen.getByRole("button", { name: "استئناف المتابعة" }));
    expect(setFollowing).toHaveBeenLastCalledWith({ watchId: 7, following: true, expectedVersion: "paused-v2" });
    expect(screen.getAllByText("UT-42").length).toBeGreaterThan(0);
  });

  it("retries the same failed channel page or returns to the previous cursor without changing following", () => {
    const refetch = vi.fn();
    const page1 = {items:[{id:50,title:"Fixture first",following:true,version:"one"}], next_after_id:50};
    const page2 = {items:[{id:100,title:"Fixture second",following:true,version:"two"}], next_after_id:100};
    const page3 = {items:[{id:101,title:"Fixture third",following:true,version:"three"}], next_after_id:null};
    channelState = {data:page1, fetchStatus:"idle", refetch};
    const view = render(<Workspace/>);
    expect(readChannels).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", {name:"إدارة متابعة القنوات"}));
    expect(readChannels).toHaveBeenLastCalledWith({afterId:0});
    fireEvent.click(screen.getByRole("button", {name:"المزيد من القنوات"}));
    expect(readChannels).toHaveBeenLastCalledWith({afterId:50});
    channelState = {...channelState, data:page2};
    view.rerender(<Workspace/>);
    fireEvent.click(screen.getByRole("button", {name:"المزيد من القنوات"}));
    expect(readChannels).toHaveBeenLastCalledWith({afterId:100});
    channelState = {...channelState, data:page3, isError:true};
    view.rerender(<Workspace/>);
    expect(screen.getByRole("alert").textContent).toContain("تعذر تحميل صفحة متابعة القنوات");
    expect(screen.queryByText(/Fixture third/)).toBeNull();
    expect(screen.queryByRole("button", {name:"إيقاف متابعة الإشارات الجديدة"})).toBeNull();
    fireEvent.click(screen.getByRole("button", {name:"إعادة القراءة"}));
    expect(refetch.mock.calls).toEqual([[{cancelRefetch:false}]]);
    expect(readChannels).toHaveBeenLastCalledWith({afterId:100});
    channelState = {...channelState, isFetching:true, fetchStatus:"fetching"};
    view.rerender(<Workspace/>);
    expect(screen.getByText("جارٍ تحميل صفحة متابعة القنوات…")).toBeTruthy();
    expect(screen.queryByRole("button", {name:"إعادة القراءة"})).toBeNull();
    fireEvent.click(screen.getByRole("button", {name:"صفحة القنوات السابقة"}));
    expect(readChannels).toHaveBeenLastCalledWith({afterId:50});
    channelState = {data:page2, fetchStatus:"idle", refetch};
    view.rerender(<Workspace/>);
    expect(screen.getByText(/Fixture second/)).toBeTruthy();
    expect(setFollowing).not.toHaveBeenCalled();
  });

  it("keeps a backward route from an empty channel page and disables navigation during a following mutation", () => {
    channelState = {data:{items:[{id:50,title:"Fixture first",following:true,version:"one"}],next_after_id:50},fetchStatus:"idle"};
    const view = render(<Workspace/>);
    fireEvent.click(screen.getByRole("button", {name:"إدارة متابعة القنوات"}));
    fireEvent.click(screen.getByRole("button", {name:"المزيد من القنوات"}));
    channelState = {data:{items:[],next_after_id:null},fetchStatus:"idle"};
    channelMutationPending = true;
    view.rerender(<Workspace/>);
    expect(screen.getByText("لا قنوات متابعة في هذه الصفحة.")).toBeTruthy();
    expect(screen.queryByRole("button", {name:"إعادة القراءة"})).toBeNull();
    const previous = screen.getByRole<HTMLButtonElement>("button", {name:"صفحة القنوات السابقة"});
    expect(previous.disabled).toBe(true);
    fireEvent.click(previous);
    expect(readChannels).toHaveBeenLastCalledWith({afterId:50});
    channelMutationPending = false;
    view.rerender(<Workspace/>);
    fireEvent.click(previous);
    expect(readChannels).toHaveBeenLastCalledWith({afterId:0});
    expect(setFollowing).not.toHaveBeenCalled();
  });

  it("renders owned live Core positions without preview portfolio data", () => {
    render(<Workspace />);
    expect(screen.getAllByText("UT-42").length).toBeGreaterThan(0);
    expect(screen.getAllByText("BTCUSDT").length).toBeGreaterThan(0);
    expect(screen.queryByText("إجمالي القيمة")).toBeNull();
  });

  it("localizes the position table and linked cards without turning missing prices into numbers", () => {
    const data = queryState.data as { portfolio: { positions: object[]; open_position_count: number } };
    const base = data.portfolio.positions[0];
    const cases = [
      { ...base, id: 41, asset: "BTCUSDT", side: "LONG", source_type: "ANALYST_RECOMMENDATION", protection: { active: true, mode: "TRAILING" }, entry: 0, stop_loss: null, targets: [{ price: 0, percent: 28 }, { price: 71234.56789, percent: 72 }, { price: NaN }] },
      { ...base, id: 42, asset: "ETHUSDT", side: "short", source_type: "TRADER_LOG", protection: { active: true, mode: "BREAK_EVEN" }, entry: 3000.61, stop_loss: 3100.92, targets: [{ price: 2755.13, percent: 100 }] },
      { ...base, id: 43, asset: "SOLUSDT", side: null, source_type: "NEW_SOURCE", protection: { active: true, mode: "NEW_MODE" }, entry: -2, stop_loss: Infinity, targets: undefined },
    ];
    data.portfolio = { open_position_count: cases.length, positions: cases };
    render(<Workspace />);
    const table = within(screen.getByRole("table"));
    expect(table.getByRole("columnheader", { name: "سعر الدخول" })).toBeTruthy();
    const rows = table.getAllByRole("row").slice(1).map(row => within(row).getAllByRole("cell"));
    expect(rows.map(cells => [cells[2].textContent, cells[4].textContent, cells[6].textContent])).toEqual([
      ["غير متاح", "توصية محلل", "وقف متحرك"], ["3000.61", "سجل متداول مباشر", "حماية بالتعادل"], ["غير متاح", "مصدر غير معروف", "نوع الحماية غير متاح"],
    ]);
    expect(rows.map(cells => cells[1].textContent)).toEqual(["BTCUSDTشراء", "ETHUSDTبيع", "SOLUSDTاتجاه غير معروف"]);
    const linked = screen.getByText("التوصيات المتصلة بمراكزك").closest("section")!;
    const [missing, valid, unknown] = within(linked).getAllByRole("article").map(card => within(card));
    expect(missing.getByText("شراء · توصية محلل")).toBeTruthy();
    expect(missing.getByText("سعر الدخول").nextElementSibling?.textContent).toBe("غير متاح");
    expect(missing.getByText("وقف الخسارة").nextElementSibling?.textContent).toBe("غير متاح");
    expect(missing.getByText("الأهداف: غير متاح · 71234.56789 · غير متاح")).toBeTruthy();
    expect(valid.getByText("بيع · سجل متداول مباشر")).toBeTruthy();
    expect(valid.getByText("3000.61")).toBeTruthy();
    expect(valid.getByText("3100.92")).toBeTruthy();
    expect(valid.getByText("الأهداف: 2755.13")).toBeTruthy();
    expect(valid.getByText("الحماية: حماية بالتعادل")).toBeTruthy();
    expect(unknown.getByText("اتجاه غير معروف · مصدر غير معروف")).toBeTruthy();
    expect(unknown.getByText("الأهداف: غير متاح")).toBeTruthy();
    expect(unknown.getByText("الحماية: نوع الحماية غير متاح")).toBeTruthy();
    expect(linked.textContent).not.toMatch(/Entry|Stop|Targets|NEW_SOURCE|NEW_MODE|NaN|Infinity|%/);
  });

  it.each([false, true])("distinguishes absent or invalid prices from measured PnL, stale=%s", (stale) => {
    const data = queryState.data as { portfolio: { positions: object[]; open_position_count: number } };
    const base = data.portfolio.positions[0];
    const cases = [
      { price: null, pnl: 0, display: "غير متاح", tone: "text-muted-foreground" },
      { price: undefined, pnl: 0, display: "غير متاح", tone: "text-muted-foreground" },
      { price: Infinity, pnl: 0, display: "غير متاح", tone: "text-muted-foreground" },
      { price: NaN, pnl: 0, display: "غير متاح", tone: "text-muted-foreground" },
      { price: 0, pnl: -100, display: "غير متاح", tone: "text-muted-foreground" },
      { price: -1, pnl: -100.01, display: "غير متاح", tone: "text-muted-foreground" },
      { price: 70000, priceDisplay: "70000", pnl: 0, display: "0.00%", tone: "text-muted-foreground" },
      { price: 70500, priceDisplay: "70500", pnl: 0.71, display: "+0.71%", tone: "text-emerald-300" },
      { price: 69500, priceDisplay: "69500", pnl: -0.71, display: "-0.71%", tone: "text-rose-300" },
      { price: 70000, priceDisplay: "70000", pnl: Infinity, display: "غير متاح", tone: "text-muted-foreground" },
    ];
    data.portfolio = { open_position_count: cases.length, positions: cases.map(({ price, pnl }, i) => ({ ...base, id: 100 + i, live_price: price, pnl_live_pct: pnl })) };
    queryState.isError = stale;
    render(<Workspace />);
    const table = within(screen.getByRole("table"));
    expect(table.getByRole("columnheader", { name: stale ? "PnL (آخر قراءة ناجحة)" : "PnL حي" })).toBeTruthy();
    const rows = table.getAllByRole("row").slice(1);
    expect(rows).toHaveLength(cases.length);
    rows.forEach((row, i) => {
      const cells = within(row).getAllByRole("cell");
      const price = cells[3];
      const pnl = cells[7];
      expect(price.textContent).toBe(cases[i].priceDisplay ?? "غير متاح");
      expect(pnl.textContent?.trim()).toBe(cases[i].display);
      expect(pnl.classList.contains(cases[i].tone)).toBe(true);
    });
  });

  it("an unsuccessful Core reply is a load failure, never an empty portfolio", () => {
    queryState = { isLoading: false, isError: false, data: { ok: false, error: { code: "INTERNAL_ERROR" } } };
    render(<Workspace />);
    expect(screen.getByText("تعذر تحميل القراءة الحية")).toBeTruthy();
    expect(screen.queryByText("مراكز مفتوحة: 0 · حسب آخر تحديث")).toBeNull();
  });

  it.each([
    {isLoading: false, isError: true},
    {isLoading: false, isError: false, data: {ok:false}},
    {isLoading: true, isError: false},
  ])("shows independently read tracked events with an unavailable snapshot (%j)", (snapshot) => {
    queryState = snapshot;
    render(<Workspace />);
    const events = screen.getByRole("heading", {name:/أحدث أحداثك/}).closest("section")!;
    expect(within(events).getByRole("link", {name:"TRD-LIVE"}).getAttribute("href")).toBe("/recommendations?ref=TRD-LIVE");
    expect(screen.getByRole("heading", {name:/حالات سجلاتك/})).toBeTruthy();
    expect(screen.queryByText(/مراكز مفتوحة:|CORE_LIVE|UT-42/)).toBeNull();
    expect(screen.queryByText("لا توجد مراكز مفتوحة في القراءة الحالية.")).toBeNull();
  });

  it.each([false,true])("marks retained tracked results during refresh, without reviving paused or failed rows (retained rows: %s)", (hasRows) => {
    const previous = hasRows ? recommendationsState.data : {items:[]};
    recommendationsState = {isFetching:true,fetchStatus:"fetching",data:previous};
    const view = render(<Workspace/>);
    const attention = () => within(screen.getByRole("heading",{name:/ما يحتاج انتباهك/}).closest("section")!);
    const events = () => within(screen.getByRole("heading",{name:/أحدث أحداثك/}).closest("section")!);
    expect(attention().getByText("آخر قراءة ناجحة")).toBeTruthy();
    expect(events().getByText("آخر قراءة ناجحة")).toBeTruthy();
    expect(attention().queryByText("الآن")).toBeNull();
    if(hasRows) {
      expect(attention().getByRole("link",{name:/BTCUSDT/})).toBeTruthy();
      expect(events().getByRole("link",{name:"TRD-LIVE"})).toBeTruthy();
    } else {
      expect(attention().getByText("لم تُظهر آخر قراءة ناجحة توصيات مفتوحة أو معلقة تحتاج قرارًا.")).toBeTruthy();
      expect(events().getByText("لا توجد أحداث متاحة في آخر قراءة ناجحة.")).toBeTruthy();
    }
    recommendationsState = {fetchStatus:"paused",data:previous};view.rerender(<Workspace/>);
    expect(events().getByText(/قراءة التوصيات المتتبعة متوقفة مؤقتاً/)).toBeTruthy();
    expect(attention().getByText(/قراءة التوصيات المتتبعة متوقفة مؤقتاً/)).toBeTruthy();
    expect(events().queryByRole("link",{name:"TRD-LIVE"})).toBeNull();
    expect(attention().queryByText(/لا توجد توصيات|لم تُظهر آخر قراءة/)).toBeNull();
    recommendationsState = {fetchStatus:"idle",isError:true,data:previous};view.rerender(<Workspace/>);
    expect(events().getByText("تعذر تحميل حالات المتداول الآن.")).toBeTruthy();
    expect(events().queryByRole("link",{name:"TRD-LIVE"})).toBeNull();
    expect(attention().queryByText(/لا توجد توصيات|لم تُظهر آخر قراءة/)).toBeNull();
    expect(screen.getByText("CORE_LIVE")).toBeTruthy(); // portfolio snapshot did not fail
    recommendationsState = {fetchStatus:"idle",data:{items:[]}};view.rerender(<Workspace/>);
    expect(attention().getByText("الآن")).toBeTruthy();
    expect(attention().getByText("لا توجد توصيات مفتوحة أو معلقة تحتاج قرارًا الآن.")).toBeTruthy();
    expect(events().getByText("لا توجد أحداث متاحة في القراءة الحالية.")).toBeTruthy();
    expect(events().queryByText("آخر قراءة ناجحة")).toBeNull();
  });

  it("does not render cached tracked events or zero assertions when the independent read failed", () => {
    queryState = {isLoading:false,isError:true};
    recommendationsState = {...recommendationsState, isError:true};
    render(<Workspace />);
    const events = screen.getByRole("heading", {name:/أحدث أحداثك/}).closest("section")!;
    expect(within(events).getByText("تعذر تحميل حالات المتداول الآن.")).toBeTruthy();
    expect(within(events).queryByRole("link", {name:"TRD-LIVE"})).toBeNull();
    expect(within(events).queryByText("لا توجد أحداث متاحة في القراءة الحالية.")).toBeNull();
  });

  it("labels retained portfolio prices, PnL and the Core badge as historical until a paused refresh completes", () => {
    const prior = queryState;
    queryState = {...prior,fetchStatus:"paused"};
    const view = render(<Workspace/>);
    expect(screen.queryByText("CORE_LIVE")).toBeNull();
    expect(screen.getByRole("status").textContent).toContain("قراءة المراكز متوقفة مؤقتاً");
    expect(screen.getByText("CORE_STALE")).toBeTruthy();
    expect(screen.getByText("السعر (آخر قراءة ناجحة)")).toBeTruthy();
    expect(screen.queryByText("PnL حي")).toBeNull();
    expect(screen.getByText("PnL (آخر قراءة ناجحة)")).toBeTruthy();
    expect(screen.getAllByText("UT-42").length).toBeGreaterThan(0);
    const events = screen.getByRole("heading",{name:/أحدث أحداثك/}).closest("section")!;
    expect(within(events).getByRole("link",{name:"TRD-LIVE"})).toBeTruthy();
    queryState = {...prior,fetchStatus:"fetching",isFetching:true};view.rerender(<Workspace/>);
    expect(screen.getByText("CORE_STALE")).toBeTruthy();
    expect(screen.queryByText("CORE_LIVE")).toBeNull();
    queryState = {...prior,fetchStatus:"idle"};view.rerender(<Workspace/>);
    expect(screen.getByText("CORE_LIVE")).toBeTruthy();
    expect(screen.queryByText("CORE_STALE")).toBeNull();
    expect(screen.getByText("السعر الحي")).toBeTruthy();
  });

  it("does not invent a portfolio on a first paused snapshot or call a retained empty snapshot current", () => {
    const empty = {...(queryState.data as object),portfolio:{open_position_count:0,positions:[]}};
    queryState = {fetchStatus:"paused",isLoading:false};
    const view = render(<Workspace/>);
    expect(screen.getByRole("status").textContent).toContain("قراءة المراكز متوقفة مؤقتاً");
    expect(screen.queryByText(/CORE_(LIVE|STALE)/)).toBeNull();
    expect(screen.queryByText("تعذر تحميل القراءة الحية")).toBeNull();
    queryState = {...queryState,data:empty};view.rerender(<Workspace/>);
    expect(screen.getByText("لا توجد مراكز مفتوحة في آخر قراءة ناجحة.")).toBeTruthy();
    expect(screen.queryByText("لا توجد مراكز مفتوحة في القراءة الحالية.")).toBeNull();
  });

  it("a failed refresh with cached data is labelled stale, not a silent success", () => {
    queryState = { ...queryState, isError: true };  // react-query keeps the last successful data on a failed refetch
    render(<Workspace />);
    expect(screen.getByText("تعذر تحميل القراءة الحية")).toBeTruthy();
    expect(screen.getAllByText(/من آخر قراءة ناجحة وقد تكون قديمة/).length).toBeGreaterThan(0);
    expect(screen.queryByText(/لم تُعرض أي بيانات بديلة\. تحقق/)).toBeNull();
    // stale chrome: nothing on the page may imply the numbers are current
    expect(screen.queryByText("مراكزي وتوصياتي")).toBeNull();
    expect(screen.getByText("مراكزي وتوصياتي · آخر قراءة ناجحة")).toBeTruthy();
    expect(screen.queryByText(/حسب آخر تحديث/)).toBeNull();
    expect(screen.getAllByText(/من آخر قراءة ناجحة/).length).toBeGreaterThan(0);
    expect(screen.queryByText("المراكز الشخصية الحية")).toBeNull();
    // the read-model badge must not claim CORE LIVE on a stale snapshot
    expect(screen.queryByText("CORE LIVE")).toBeNull();
    expect(screen.getByText("CORE_STALE")).toBeTruthy();
    // snapshot-fed live labels must not survive staleness
    expect(screen.queryByText("السعر الحي")).toBeNull();
    expect(screen.getByText("السعر (آخر قراءة ناجحة)")).toBeTruthy();
    expect(screen.queryByText("PnL حي")).toBeNull();
    expect(screen.getByText("PnL (آخر قراءة ناجحة)")).toBeTruthy();
    expect(screen.queryByText("نتائج التوصيات الحالية")).toBeNull();
    expect(screen.getByText("التوصيات المتصلة بمراكزك · آخر قراءة ناجحة")).toBeTruthy();
    // recommendations-fed panels keep their own fresh wording (the recs query succeeded)
    expect(screen.getAllByText(/الآن/).length).toBeGreaterThan(0);
  });

  it("a cached empty portfolio after a failed refetch never reads as a live success", () => {
    queryState = { isLoading: false, isError: true, data: { ...(queryState.data as object), portfolio: { open_position_count: 0, positions: [] } } };
    recommendationsState = { isLoading: false, isError: false, data: { items: [] } };
    render(<Workspace />);
    expect(screen.getByText("تعذر تحميل القراءة الحية")).toBeTruthy();
    expect(screen.queryByText("لا توجد مراكز مفتوحة في القراءة الحالية.")).toBeNull();
    expect(screen.getByText("لا توجد مراكز مفتوحة في آخر قراءة ناجحة.")).toBeTruthy();
    expect(screen.getByText("لا توجد أحداث متاحة في القراءة الحالية.")).toBeTruthy();  // events are recs-fed and the recs read is fresh
    expect(screen.getByText("لا توجد توصيات مفعلة في آخر قراءة ناجحة.")).toBeTruthy();  // positions-linked section is snapshot-fed
    expect(screen.queryByText("مراكزي وتوصياتي")).toBeNull();
  });

  it("a fresh successful read keeps the current-data wording", () => {
    render(<Workspace />);
    expect(screen.getByText("مراكزي وتوصياتي")).toBeTruthy();
    expect(screen.getAllByText(/حسب آخر تحديث/).length).toBeGreaterThan(0);
    expect(screen.getByText("المراكز الشخصية الحية")).toBeTruthy();
    expect(screen.getByText("CORE_LIVE")).toBeTruthy();
    expect(screen.getByText("السعر الحي")).toBeTruthy();
    expect(screen.getByText("PnL حي")).toBeTruthy();
    expect(screen.getByText("نتائج التوصيات الحالية")).toBeTruthy();
  });

  it("dependent trader panels never read as empty while loading or failed", () => {
    recommendationsState = { isLoading: true, isError: false, data: undefined };
    const { unmount } = render(<Workspace />);
    expect(screen.queryByText("لا توجد حالياً سجلات مفتوحة أو معلقة تحتاج متابعة.")).toBeNull();
    expect(screen.queryByText("لا توجد أحداث متاحة في القراءة الحالية.")).toBeNull();
    expect(screen.getAllByText("جارٍ تحميل حالات المتداول…").length).toBeGreaterThan(0);
    unmount();
    recommendationsState = { isLoading: false, isError: true, data: undefined };
    render(<Workspace />);
    expect(screen.queryByText("لا توجد حالياً سجلات مفتوحة أو معلقة تحتاج متابعة.")).toBeNull();
    expect(screen.getAllByText("تعذر تحميل حالات المتداول الآن.").length).toBeGreaterThan(0);
  });

  it("renders an explicit empty state when Core reports no open positions", () => {
    queryState = { ...queryState, data: { ...(queryState.data as object), portfolio: { open_position_count: 0, positions: [] } } };
    render(<Workspace />);
    expect(screen.getByText("لا توجد مراكز مفتوحة في القراءة الحالية.")).toBeTruthy();
  });

  it("renders the A1 result contract with explicit denominator, basis mix and exclusions", () => {
    render(<Workspace />);
    expect(screen.getByText("أساس نتيجة الأداء")).toBeTruthy();
    expect(screen.getByText(/مجموع نسب العائد السعري للصفقات المغلقة: 1.20%.*4 صفقة مفعّلة مغلقة مقاسة · ليس عائد رأس المال/)).toBeTruthy();
    expect(screen.getByText(/نسبة الفوز: 75.00%.*3 من 4 صفقة مفعّلة مغلقة مقاسة/)).toBeTruthy();
    expect(screen.getByText(/موزونة الخروجات 3 · آخر خروج قديم 1 · خروجات غير مكتملة 0/)).toBeTruthy();
    expect(screen.getByText(/مستبعدة بلا نتيجة مقاسة: 2/)).toBeTruthy();
    expect(screen.getByText(/ليس عائد رأس مال/)).toBeTruthy();
  });

  it("states an empty denominator when the contract has no measured result", () => {
    const data = queryState.data as { performance: Record<string, unknown> };
    // legacy 0% values are present in the payload but must never surface once the contract exists
    data.performance = { total_pnl_pct: 0, win_rate_pct: 0, result_contract: { value: null, availability: "NO_RESULT", denominator: 0, not_capital_return: true, basis_mix: { WEIGHTED_EXITS: 0, LEGACY_LAST_EXIT: 0, EXITS_INCOMPLETE: 0 }, excluded: {}, counts: { winning: 0, losing: 0, breakeven: 0 }, win_rate_pct: { value: null, numerator: 0, denominator: 0 } } };
    render(<Workspace />);
    expect(screen.getByText("لا نتيجة مقاسة بعد؛ المقام صفر صفقة مفعلة مغلقة.")).toBeTruthy();
    expect(screen.getAllByText(/لا نتيجة/).length).toBeGreaterThanOrEqual(3); // section + both KPI cards
    expect(screen.queryByText(/0%/)).toBeNull(); // no bare percentage without a real denominator
  });

  it("does not substitute a legacy percentage for missing scoped performance", () => {
    const data = queryState.data as { performance: Record<string, unknown> };
    data.performance = { aggregate_score: "0.00%", win_rate_pct: "0.00%" };
    render(<Workspace />);
    expect(screen.getByText(/مجموع نسب العائد السعري للصفقات المغلقة: غير متاح/)).toBeTruthy();
    expect(screen.getByText(/نسبة الفوز: غير متاح/)).toBeTruthy();
    expect(screen.queryByText(/0.00%|Activated Portfolio Only/)).toBeNull();
    expect(screen.getByText(/مراكز مفتوحة: 1/)).toBeTruthy();
  });

  it("keeps a measured zero and does not display a win rate with an inconsistent denominator", () => {
    const snapshot = queryState.data as { performance: {result_contract: Record<string, unknown>} };
    const contract = snapshot.performance.result_contract;
    contract.value = "0.00";
    contract.win_rate_pct = {value: "0.00", numerator: 0, denominator: 4};
    const view = render(<Workspace />);
    expect(screen.getByText(/مجموع نسب العائد السعري للصفقات المغلقة: 0.00%/)).toBeTruthy();
    expect(screen.getByText(/نسبة الفوز: 0.00%.*0 من 4/)).toBeTruthy();
    contract.win_rate_pct = {value: "0.00", numerator: 0, denominator: 0};
    view.rerender(<Workspace />);
    expect(screen.getByText(/مجموع نسب العائد السعري للصفقات المغلقة: 0.00%/)).toBeTruthy();
    expect(screen.getByText(/نسبة الفوز: غير متاح/)).toBeTruthy();
  });

  it("links recorded events to their exact tracked reference, including a closed record", () => {
    const timeline = [{event_type: "TRADE_ACTIVATED", event_timestamp: "2026-08-22T12:01:00Z"}];
    recommendationsState = {isLoading: false, isError: false, data: {items: [
      {public_ref: "USR-TEST/T-0003", display_ref: "T-0003", asset: "BTCUSDT", side: "LONG", status: "CLOSED", timeline},
      {public_ref: "USR-TEST/T-0004", display_ref: "T-0004", asset: "ETHUSDT", side: "SHORT", status: "CANCELLED", timeline},
    ]}};
    const view = render(<Workspace />);
    expect(screen.getByRole("link", {name:"T-0003"}).getAttribute("href")).toBe("/recommendations?ref=USR-TEST%2FT-0003");
    expect(screen.getByRole("link", {name:"T-0004"}).getAttribute("href")).toBe("/recommendations?ref=USR-TEST%2FT-0004");
    expect(screen.getAllByRole("link", {name:"التوصيات المتتبعة"}).some(link => link.getAttribute("href") === "/recommendations")).toBe(true);
    recommendationsState = {...recommendationsState, isError: true};
    view.rerender(<Workspace />);
    expect(screen.queryByRole("link", {name:"T-0003"})).toBeNull();
  });

  it("renders Core-backed lifecycle alerts and timeline events", () => {
    render(<Workspace />);
    expect(screen.getByText("حالات سجلاتك")).toBeTruthy();
    expect(screen.getByText("تنبيهات القراءة الحالية")).toBeTruthy();
    expect(screen.getByText("TRADE ACTIVATED · BTCUSDT")).toBeTruthy();
    expect(screen.getAllByText("مفعلة").length).toBeGreaterThan(0);
  });

  it("shows only denominated Core funnel rates and localizes known and unknown exclusions", () => {
    const data = queryState.data as {funnel:Record<string,unknown>; performance:{result_contract:{excluded:Record<string,number>}}};
    data.funnel = {total_logged:8,activated:4,closed_activated:2,watchlist_to_activated_rate_pct:50,activated_to_closed_rate_pct:50};
    data.performance.result_contract.excluded = {NO_RESULT:2,PRIVATE_FUTURE_REASON:1};
    render(<Workspace />);
    const funnel=within(screen.getByRole("region", {name:"مراحل دورة حياة السجلات"}));
    expect(funnel.getByText(/50% · 4 مفعّلة من 8 سجلات مسجّلة/)).toBeTruthy();
    expect(funnel.getByText(/50% · 2 أُغلقت من 4 سجلات مفعّلة/)).toBeTruthy();
    expect(screen.getByText(/لا توجد نتيجة قابلة للقياس: 2/)).toBeTruthy();
    expect(screen.getByText(/سبب غير معروف: 1/)).toBeTruthy();
    expect(screen.queryByText(/Funnel|Read Alerts|PRIVATE_FUTURE_REASON|NO_RESULT/)).toBeNull();
  });

  it("distinguishes a successful empty read from unavailable funnel, alerts and exclusions", () => {
    const data = queryState.data as {funnel?:Record<string,unknown>; performance:{result_contract:{excluded?:Record<string,number>}}};
    data.funnel = {total_logged:0,activated:0,closed_activated:0,watchlist_to_activated_rate_pct:0,activated_to_closed_rate_pct:0};
    data.performance.result_contract.excluded = {};
    recommendationsState = {data:{items:[]}};
    const view=render(<Workspace />);
    const funnel=() => within(screen.getByRole("region", {name:"مراحل دورة حياة السجلات"}));
    const alerts=() => within(document.getElementById("workspace-read-alerts")!.closest("article")!);
    expect(funnel().getByText(/لا سجلات في قراءة دورة الحياة الحالية/)).toBeTruthy();
    expect(funnel().queryByText(/0%/)).toBeNull();
    expect(alerts().getByText(/لا توجد حالياً سجلات مفتوحة/)).toBeTruthy();
    expect(screen.getByText("لا استبعادات مسجلة في هذه القراءة.")).toBeTruthy();
    delete data.funnel;
    delete data.performance.result_contract.excluded;
    view.rerender(<Workspace />);
    expect(funnel().getByText(/دورة الحياة غير متاحة/)).toBeTruthy();
    expect(screen.getByText(/أسباب الاستبعاد غير متاحة/)).toBeTruthy();
    queryState = {...queryState,isError:true};
    recommendationsState = {...recommendationsState,isError:true};
    view.rerender(<Workspace />);
    expect(funnel().getByText(/دورة الحياة غير متاحة/)).toBeTruthy();
    expect(screen.getByText(/أسباب الاستبعاد غير متاحة/)).toBeTruthy();
    expect(alerts().getByText(/تنبيهات القراءة غير متاحة/)).toBeTruthy();
    expect(alerts().queryByText(/لا توجد حالياً سجلات/)).toBeNull();
  });

});
