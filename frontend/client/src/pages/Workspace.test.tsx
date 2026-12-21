import React from "react";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

let authUser: {role: string; canCreateRecommendation: boolean};
let analystState: Record<string, unknown>;
const analystRead = vi.fn((_input?: undefined, _options?: {enabled: boolean}) => analystState);
let queryState: Record<string, unknown>;
let recommendationsState: Record<string, unknown>;
let alertState: Record<string, unknown>;
let archiveState: Record<string, unknown>;
const archiveRead=vi.fn((input?: {accountId:number}, _options?: {retry:boolean;refetchOnWindowFocus:unknown})=>({
  fetchStatus:"idle", isFetchedAfterMount:true, isSuccess:!archiveState.isError, isPending:false,
  ...archiveState,
  data:archiveState.data ? {accountId:input?.accountId, ...(archiveState.data as object)} : undefined,
}));
let channelState: Record<string, unknown>;
let channelMutationPending: boolean;
const readChannels = vi.fn((_input: { afterId: number }) => channelState);
let ledgerState: Record<string, unknown>;
const ledgerRead = vi.fn((_input?: undefined, _options?: { refetchOnWindowFocus: boolean; retry: boolean }) => ledgerState);
const setFollowing = vi.fn();

vi.mock("@/_core/hooks/useAuth", () => ({useAuth: () => ({user: {id:71,openId:"telegram:10171",...authUser}})}));
vi.mock("@/components/DashboardLayout", () => ({ default: ({ children }: { children: React.ReactNode }) => <main>{children}</main> }));
vi.mock("@/components/CoreConnectionStatus", () => ({ default: () => <div>Core connected</div> }));
vi.mock("@/components/LiveSignalStatus", () => ({ default: () => <div>Signals live</div> }));
vi.mock("@/components/finance-ui", async () => ({
  KpiCard: ({ label, value, change }: { label: string; value: string; change?: string }) => <div>{label}: {value} · {change}</div>,
  SectionTitle: ({ eyebrow, title, action }: { eyebrow?: string; title: string; action?: React.ReactNode }) => <div><h2>{eyebrow ? <span>{eyebrow}</span> : null}<span>{title}</span></h2>{action}</div>,
  StatusPill: ({ value, label, showTechnicalTitle = true }: { value: string; label?: string; showTechnicalTitle?: boolean }) => <span title={showTechnicalTitle ? value : undefined}>{label ?? value}</span>,
  qualifiedDisplayRef: (await vi.importActual<typeof import("@/lib/qualified-display-ref")>("@/lib/qualified-display-ref")).qualifiedDisplayRef,
}));
vi.mock("@/lib/trpc", () => ({
  trpc: { capitalguard: { analyst: { dashboard: { useQuery: (...args: Parameters<typeof analystRead>) => analystRead(...args) } }, core: { traderSnapshot: { useQuery: () => ({...queryState,data:queryState.data ? {authorization:{accountId:71},user:{telegram_id:10171},...(queryState.data as object)} : undefined}) } }, recommendations: { useQuery: () => recommendationsState }, myAlerts: { useQuery: () => alertState }, closedResultsArchive: {useQuery: (...args: Parameters<typeof archiveRead>) => archiveRead(...args)}, privateLedgerSummary: { useQuery: (...args: Parameters<typeof ledgerRead>) => ledgerRead(...args) }, channelFollowing: { useQuery: (input: {afterId: number}) => readChannels(input) }, setChannelFollowing: { useMutation: () => ({ mutate: setFollowing, isPending: channelMutationPending }) } } },
}));

import Workspace from "./Workspace";

describe("Workspace R4.1 live read model", () => {
  afterEach(() => cleanup());

  beforeEach(() => {
    authUser = {role:"trader", canCreateRecommendation:false};
    analystRead.mockClear();
    analystState = {};
    alertState = {data:{state:"unavailable"}};
    archiveState={data:{state:"unavailable"}};
    archiveRead.mockClear();
    setFollowing.mockReset();
    readChannels.mockClear();
    channelMutationPending = false;
    ledgerRead.mockClear();
    ledgerState = {data: {row_count: 7, as_of_utc: "2026-12-17T00:00:00+00:00", scope: {kind: "ANALYST_SCALAR_RECOMMENDATIONS",period:"ALL",market:"ALL"}, outcome: {unit:"PRICE_RETURN_PCT",denominator: 4, wins: 3, losses: 0, breakeven: 1, win_rate_pct: "75.00", method: "summary_c_v1", basis_mix: {WEIGHTED_EXITS: 4}}}};
    channelState = { data: { items: [{ id: 7, title: "Fixture channel", following: true, version: "active-v1" }] } };
    queryState = {
      isLoading: false,
      isError: false,
      data: {
        ok: true,
        as_of: "2026-08-22T12:00:00Z",
        portfolio: { open_position_count: 1, positions: [{ id: 42, public_ref: "TR-LIVE-42", display_ref: "TR-LIVE-42", asset: "BTCUSDT", side: "LONG", entry: 70000, stop_loss: 69000, live_price: 70500, pnl_live_pct: 0.71, status: "ACTIVE", source_type: "RECOMMENDATION", targets: [{ price: 71000, percent: 100, hit: false }] }] },
        performance: {
          total_pnl_pct: 1.2,
          win_rate_pct: 75,
          result_contract: {
            contract_version:"A1", scope:"PERSONAL_CLOSED_ACTIVATED", unit:"PRICE_RETURN_PCT",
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
        as_of:"2026-08-22T12:10:00Z",
        items: [{ public_ref: "TRD-LIVE", display_ref: "TRD-LIVE", asset: "BTCUSDT", side: "LONG", status: "ACTIVATED", timeline: [{ event_type: "TRADE_ACTIVATED", event_timestamp: "2026-08-22T12:01:00Z" }] }],
      },
    };
  });

  it("opens one closed-only archive with independently scoped results, actual zero and honest incomplete basis", () => {
    const row = {public_ref:"USR-LAB/T-1",detail_ref:"USR-LAB/T-1",asset:"BTCUSDT",market:"Spot",closed_at:"2026-12-19T08:40:00+03:00",value:"0.0000",basis:"WEIGHTED_EXITS",coverage:"WEIGHTED_COMPLETE",reason:null};
    archiveState={data:{state:"ready",read:{as_of:"2026-12-19T05:55:00Z",coverage:{limit_per_scope:40},reports:[
      {scope:"PERSONAL_CLOSED_TRADES",closed_count:3,denominator:2,basis_mix:{WEIGHTED_EXITS:1,EXITS_INCOMPLETE:1},has_more:true,items:[row,
       {...row,public_ref:"USR-LAB/T-2",detail_ref:"USR-LAB/T-2",value:"1.25",basis:"EXITS_INCOMPLETE",coverage:"EXITS_INCOMPLETE"},
       {...row,public_ref:null,detail_ref:null,closed_at:null,value:null,basis:null,coverage:"NO_RESULT",reason:"NOT_ACTIVATED"}]},
      {scope:"OWN_ANALYST_CLOSED_RECOMMENDATIONS",closed_count:1,denominator:1,basis_mix:{LEGACY_LAST_EXIT:1},items:[{...row,public_ref:"REC-LAB-3",detail_ref:null,value:"12.5",basis:"LEGACY_LAST_EXIT",coverage:"LAST_EXIT_ONLY"}]},
    ]}}};
    const view=render(<Workspace/>);
    const anchor=screen.getByRole("link",{name:"أرشيف نتائجي المغلقة"});
    expect(anchor.getAttribute("href")).toBe("#closed-results");
    expect(archiveRead).not.toHaveBeenCalled();
    fireEvent.click(anchor);
    const archive=()=>within(screen.getByRole("region",{name:"أرشيف نتائجي المغلقة"}));
    expect(archive().getByText("2026-12-19 05:55:00 UTC")).toBeTruthy();
    const own=within(archive().getByRole("region",{name:"صفقاتي الشخصية المغلقة"}));
    expect(own.getByText("0.0000%")).toBeTruthy();
    expect(own.getAllByText("2026-12-19 05:40:00 UTC")).toHaveLength(2);
    expect(own.getByText(/خروجات غير مكتملة؛ الكلي غير متاح/)).toBeTruthy();
    expect(own.getByText(/لا تفعيل مسجّل/)).toBeTruthy();
    expect(own.getByText("وقت الإغلاق: غير متاح")).toBeTruthy();
    expect(own.getAllByRole("link")[0].getAttribute("href")).toBe("/recommendations?ref=USR-LAB%2FT-1");
    const analyst=within(archive().getByRole("region",{name:"توصياتي المغلقة"}));
    expect(analyst.getByText("12.5%")).toBeTruthy();
    expect(analyst.queryByRole("link")).toBeNull();
    expect(analyst.queryByText("0.0000%")).toBeNull();
    archiveState={...archiveState,isError:true};view.rerender(<Workspace/>);
    expect(archive().getByText("تعذر تحميل أرشيف النتائج من Core.")).toBeTruthy();
    expect(archive().queryByText("0.0000%")).toBeNull();
    expect(screen.getByText(/مراكز مفتوحة: 1/)).toBeTruthy();
  });

  it.each(["", "#closed-results"])("opens a valid return on the real Workspace and focuses only its exact scoped row (%s)", suffix => {
    const original=window.location.pathname+window.location.search+window.location.hash;
    window.history.replaceState(null,"",`/portfolio?closedScope=OWN_ANALYST_CLOSED_RECOMMENDATIONS&ref=SAME%2FREF${suffix}`);
    try {
      const item={public_ref:"SAME/REF",detail_ref:"SAME/REF",asset:"PERSONAL-SAME-REF",market:"Spot",closed_at:null,
        value:"0",basis:"WEIGHTED_EXITS",coverage:"WEIGHTED_COMPLETE",reason:null};
      archiveState={data:{state:"ready",read:{as_of:"2026-12-19T05:55:00Z",evidence_version:"closed-result-evidence.1",coverage:{limit_per_scope:40},reports:[
        {scope:"PERSONAL_CLOSED_TRADES",closed_count:1,denominator:1,basis_mix:{WEIGHTED_EXITS:1},items:[item]},
        {scope:"OWN_ANALYST_CLOSED_RECOMMENDATIONS",closed_count:1,denominator:1,basis_mix:{WEIGHTED_EXITS:1},items:[{...item,detail_ref:null,asset:"SCOPED-ANALYST"}]},
      ]}}};
      render(<Workspace/>);
      expect(screen.getByRole("button",{name:"إخفاء الأرشيف"})).toBeTruthy();
      const restored=screen.getByText("SCOPED-ANALYST").closest("li");
      expect(document.activeElement).toBe(restored);
      expect(restored?.getAttribute("aria-current")).toBe("true");
      expect(screen.getByText("PERSONAL-SAME-REF").closest("li")?.hasAttribute("aria-current")).toBe(false);
    } finally {
      cleanup(); window.history.replaceState(null,"",original);
    }
  });

  it.each(["", "#closed-results", "?closedScope=NOPE&ref=SAME#closed-results",
    "?closedScope=PERSONAL_CLOSED_TRADES&ref=ONE&ref=TWO#closed-results",
    "?closedScope=PERSONAL_CLOSED_TRADES&closedScope=PERSONAL_CLOSED_TRADES&ref=ONE#closed-results",
    "?ref=ONE#closed-results"])("keeps normal manual archive entry without a valid return (%s)", suffix => {
    const original=window.location.pathname+window.location.search+window.location.hash;
    window.history.replaceState(null,"",`/portfolio${suffix}`);
    try {
      render(<Workspace/>);
      expect(archiveRead).not.toHaveBeenCalled();
      expect(screen.getByRole("button",{name:"عرض الأرشيف"}).getAttribute("aria-expanded")).toBe("false");
      fireEvent.click(screen.getByRole("link",{name:"أرشيف نتائجي المغلقة"}));
      expect(archiveRead).toHaveBeenCalledTimes(1);
      expect(screen.getByRole("button",{name:"إخفاء الأرشيف"})).toBeTruthy();
    } finally {
      cleanup(); window.history.replaceState(null,"",original);
    }
  });

  it("distinguishes empty archive, gated archive and identity refusal", () => {
    const view=render(<Workspace/>);
    fireEvent.click(screen.getByRole("button",{name:"عرض الأرشيف"}));
    const archive=()=>within(screen.getByRole("region",{name:"أرشيف نتائجي المغلقة"}));
    expect(archive().getByText("أرشيف النتائج: غير متاح.")).toBeTruthy();
    archiveState={data:{state:"ready",read:{as_of:"2026-12-19T05:55:00Z",coverage:{limit_per_scope:40},reports:[{scope:"PERSONAL_CLOSED_TRADES",closed_count:0,denominator:0,basis_mix:{},items:[]}]}}};
    view.rerender(<Workspace/>);
    expect(archive().getByText("لا سجلات مغلقة في هذا النطاق.")).toBeTruthy();
    expect(archive().queryByText("أرشيف النتائج: غير متاح.")).toBeNull();
    archiveState={...archiveState,isError:true,error:{data:{code:"FORBIDDEN"}}};view.rerender(<Workspace/>);
    expect(archive().getByText(/تعذر التحقق من هوية حساب الأرشيف/)).toBeTruthy();
    expect(archive().queryByRole("button",{name:"إعادة القراءة"})).toBeNull();
  });

  it("offers two distinct position journeys once and does not read the private export until requested", () => {
    const { container } = render(<Workspace />);
    expect(screen.getByRole("link", {name: "التوصيات المتتبعة"}).getAttribute("href")).toBe("/recommendations");
    expect(screen.getByRole("link", {name: "اكتشاف الإشارات المنشورة"}).getAttribute("href")).toBe("/signal-discovery");
    expect(container.querySelectorAll('a[href="/recommendations"]')).toHaveLength(1);
    expect(container.querySelectorAll('a[href="/signal-discovery"]')).toHaveLength(1);
    expect(container.querySelector('a[href="/analysts"]')).toBeNull();
    expect(screen.queryByRole("button", {name: ""})).toBeNull();
    expect(ledgerRead).not.toHaveBeenCalled();
  });

  it("uses the private Core export scope and denominator verbatim, on demand", () => {
    const view = render(<Workspace />);
    expect(ledgerRead).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "عرض ملخص التصدير" }));
    expect(screen.getByText("صفوف النطاق: 7 · المقام: 4 مغلقة مقاسة")).toBeTruthy();
    expect(screen.getByText("75.00%")).toBeTruthy();
    expect(screen.getByText(/رابحة 3 من 4 · خاسرة 0 · متعادلة 1/)).toBeTruthy();
    ledgerState = {data: {row_count: 7, as_of_utc:"2026-12-17T00:00:00Z", scope: {kind: "ANALYST_SCALAR_RECOMMENDATIONS",period:"ALL",market:"ALL"}, outcome: {unit:"PRICE_RETURN_PCT",denominator: 0, wins: 0, losses: 0, breakeven: 0, win_rate_pct: null, method: "summary_c_v1", basis_mix: {}}}};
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
    expect(screen.getAllByText("TR-LIVE-42").length).toBeGreaterThan(0);
    expect(screen.queryByText(/UT-42/)).toBeNull();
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

  it("opens one owned channel-follow surface and declares absent links and read time without using row identifiers", () => {
    channelState = {data:{items:[
      {id:51,title:"مختبر قناة ألف",following:true,version:"private-version-1"},
      {id:52,title:"مختبر قناة باء",following:false,version:"private-version-2"},
      {id:53,title:null,following:undefined,version:"private-version-3"},
    ],next_after_id:null}};
    render(<Workspace />);
    const section = screen.getByRole("region",{name:"قنواتي ومتابعاتي"});
    const entry = screen.getByRole("link",{name:"قنواتي ومتابعاتي"});
    expect(entry.getAttribute("href")).toBe("#my-channels");
    expect(section.closest("[dir]")?.getAttribute("dir")).toBe("rtl");
    expect(readChannels).not.toHaveBeenCalled();
    fireEvent.click(entry);
    const view = within(section);
    expect(readChannels).toHaveBeenLastCalledWith({afterId:0});
    expect(view.getByRole("button",{name:"إخفاء المتابعة"}).getAttribute("aria-expanded")).toBe("true");
    expect(view.getAllByRole("listitem")).toHaveLength(3);
    expect(view.getByText("المتابعة مستمرة")).toBeTruthy();
    expect(view.getByText("المتابعة الجديدة متوقفة")).toBeTruthy();
    expect(view.getByText("اسم القناة: غير متاح")).toBeTruthy();
    expect(view.getByText("حالة المتابعة: غير متاح")).toBeTruthy();
    expect(view.getByText("تغيير المتابعة: غير متاح")).toBeTruthy();
    expect(view.getAllByText("رابط القناة: غير متاح")).toHaveLength(3);
    expect(view.getByText("غير متاح",{exact:true})).toBeTruthy();
    expect(view.queryByRole("link")).toBeNull();
    expect(section.textContent).not.toMatch(/private-version|51|52|53/);
    expect(setFollowing).not.toHaveBeenCalled();
  });

  it("opens the existing surface from a direct fragment and withholds a paused page without hiding other reads", () => {
    const original = window.location.href;
    window.history.replaceState(null,"","#my-channels");
    try {
      channelState = {...channelState,fetchStatus:"paused"};
      const view = render(<Workspace />);
      const channels = () => within(screen.getByRole("region",{name:"قنواتي ومتابعاتي"}));
      expect(readChannels).toHaveBeenLastCalledWith({afterId:0});
      expect(channels().getByText("قراءة متابعة القنوات غير متاحة دون اتصال.")).toBeTruthy();
      expect(channels().queryByText("Fixture channel")).toBeNull();
      expect(screen.getByText(/مراكز مفتوحة: 1/)).toBeTruthy();
      queryState = {...queryState, data:undefined, isError:true};
      channelState = {...channelState, fetchStatus:"idle"};
      view.rerender(<Workspace/>);
      expect(screen.getByText("تعذر تحميل القراءة الحية")).toBeTruthy();
      expect(channels().getByText("Fixture channel")).toBeTruthy();
      expect(setFollowing).not.toHaveBeenCalled();
    } finally {
      window.history.replaceState(null,"",original);
    }
  });

  it("renders owned live Core positions without preview portfolio data", () => {
    render(<Workspace />);
    expect(screen.getAllByText("TR-LIVE-42").length).toBeGreaterThan(0);
    expect(screen.queryByText(/UT-42/)).toBeNull();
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

  it.each([false, true])("distinguishes absent or invalid prices from measured price return, stale=%s", (stale) => {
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
    queryState.isFetching = stale;
    render(<Workspace />);
    const element = screen.getByRole("table");
    const table = within(element);
    expect(table.getByRole("columnheader", { name: stale ? "السعر (آخر قراءة ناجحة)" : "السعر في القراءة" })).toBeTruthy();
    expect(table.getByRole("columnheader", { name: stale ? "العائد السعري (آخر قراءة ناجحة)" : "العائد السعري" })).toBeTruthy();
    expect(table.queryByRole("columnheader", { name: /PnL|السعر الحي/ })).toBeNull();
    const note = screen.getByText("العائد السعري يقيس تغيّر السعر من الدخول بحسب اتجاه المركز، ولا يمثّل ربحاً أو خسارة نقدية. وقت القراءة لا يبيّن وقت رصد كل سعر.");
    expect(element.getAttribute("aria-describedby")).toBe(note.id);
    expect(screen.getByText(stale ? "المراكز الشخصية · آخر قراءة ناجحة" : "المراكز الشخصية · القراءة الحالية")).toBeTruthy();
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
    expect(screen.getByRole("heading", {name:/توصياتك المتتبعة/})).toBeTruthy();
    expect(screen.queryByText(/مراكز مفتوحة:|CORE_LIVE|UT-42/)).toBeNull();
    expect(screen.queryByText("لا توجد مراكز مفتوحة في القراءة الحالية.")).toBeNull();
  });

  it("shows known trader states in Arabic without technical tooltips or changing the tracked links", () => {
    recommendationsState = {data:{as_of:"2026-08-22T12:10:00Z",items:[
      {public_ref:"TRD-WATCH",asset:"BTCUSDT",status:"WATCHLIST",timeline:[]},
      {public_ref:"TRD-PENDING",asset:"ETHUSDT",status:"PENDING_ACTIVATION",timeline:[]},
      {public_ref:"TRD-ACTIVE",asset:"SOLUSDT",status:"ACTIVATED",open_size_percent:60,timeline:[]},
    ]}};
    render(<Workspace/>);
    const area = within(screen.getByRole("region",{name:/ما يحتاج انتباهك/}));
    const rows = area.getAllByRole("link");
    expect(rows.map(row=>row.getAttribute("href"))).toEqual(["/recommendations?ref=TRD-WATCH","/recommendations?ref=TRD-PENDING","/recommendations?ref=TRD-ACTIVE"]);
    expect(within(rows[0]).getByText("قيد المتابعة")).toBeTruthy();
    expect(within(rows[0]).getByText("لا مركز مفتوح")).toBeTruthy();
    expect(within(rows[1]).getByText("بانتظار التفعيل")).toBeTruthy();
    expect(within(rows[2]).getByText("صفقة مفعّلة")).toBeTruthy();
    expect(within(rows[2]).getByText("60%")).toBeTruthy();
    for (const code of ["WATCHLIST","PENDING_ACTIVATION","ACTIVATED"]) expect(area.queryByTitle(code)).toBeNull();
  });

  it.each([false,true])("marks retained tracked results during refresh, without reviving paused or failed rows (retained rows: %s)", (hasRows) => {
    const previous = hasRows ? recommendationsState.data : {items:[]};
    recommendationsState = {isFetching:true,fetchStatus:"fetching",data:previous};
    const view = render(<Workspace/>);
    const attention = () => within(screen.getByRole("heading",{name:/ما يحتاج انتباهك/}).closest("section")!);
    const events = () => within(screen.getByRole("heading",{name:/أحدث أحداثك/}).closest("section")!);
    expect(attention().getByText(/آخر قراءة ناجحة:/)).toBeTruthy();
    expect(events().getByText(/آخر قراءة ناجحة:/)).toBeTruthy();
    expect(attention().queryByText("الآن")).toBeNull();
    if(hasRows) {
      expect(attention().getByRole("link",{name:/BTCUSDT/})).toBeTruthy();
      expect(events().getByRole("link",{name:"TRD-LIVE"})).toBeTruthy();
    } else {
      expect(attention().getByText("لم تُظهر آخر قراءة ناجحة سجلات مفعّلة أو معلقة في هذا النطاق.")).toBeTruthy();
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
    expect(attention().getByText(/وقت القراءة:/)).toBeTruthy();
    expect(attention().getByText("لا توجد سجلات مفعّلة أو معلقة في القراءة الحالية.")).toBeTruthy();
    expect(events().getByText("لا توجد أحداث متاحة في القراءة الحالية.")).toBeTruthy();
    expect(events().queryByText(/آخر قراءة ناجحة:/)).toBeNull();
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

  it("withholds private snapshot values after a pause or refusal and renders only the next accepted account", () => {
    const prior = queryState;
    const old = prior.data as {portfolio:{positions:{id:number;asset:string}[]}};
    const view = render(<Workspace/>);
    expect(screen.getAllByText("TR-LIVE-42").length).toBeGreaterThan(0);
    expect(screen.queryByText(/UT-42/)).toBeNull();
    queryState = {...prior,fetchStatus:"paused"}; view.rerender(<Workspace/>);
    expect(screen.getByRole("status").textContent).toContain("قراءة المراكز متوقفة مؤقتاً");
    expect(screen.queryByText("TR-LIVE-42")).toBeNull();
    expect(screen.queryByText(/CORE_(LIVE|STALE)/)).toBeNull();
    queryState = {...prior,fetchStatus:"idle",isError:true}; view.rerender(<Workspace/>);
    expect(screen.getByText("تعذر تحميل القراءة الحية")).toBeTruthy();
    expect(screen.queryByText("TR-LIVE-42")).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByText(/العائد السعري يقيس تغيّر السعر/)).toBeNull();
    queryState = {...prior,fetchStatus:"idle",data:{...old,portfolio:{...old.portfolio,positions:[{...old.portfolio.positions[0],id:77,public_ref:"TR-LIVE-77",display_ref:"TR-LIVE-77",asset:"ETHUSDT"}]}}};
    view.rerender(<Workspace/>);
    expect(screen.queryByText("TR-LIVE-42")).toBeNull();
    expect(screen.getAllByText("ETHUSDT").length).toBeGreaterThan(0);
    expect(screen.getAllByText("TR-LIVE-77").length).toBeGreaterThan(0);
    expect(screen.queryByText(/UT-77/)).toBeNull();
  });

  it("does not call a cached empty snapshot current after losing authority", () => {
    const empty = {...(queryState.data as object),portfolio:{open_position_count:0,positions:[]}};
    queryState = {fetchStatus:"paused",isLoading:false,data:empty};
    const view = render(<Workspace/>);
    expect(screen.getByRole("status").textContent).toContain("قراءة المراكز متوقفة مؤقتاً");
    expect(screen.queryByText(/لا توجد مراكز مفتوحة/)).toBeNull();
    queryState = {...queryState,fetchStatus:"idle",isError:true}; view.rerender(<Workspace/>);
    expect(screen.getByText("تعذر تحميل القراءة الحية")).toBeTruthy();
    expect(screen.queryByText(/لا توجد مراكز مفتوحة/)).toBeNull();
  });

  it("a fresh successful read keeps the current-data wording", () => {
    render(<Workspace />);
    expect(screen.getByText("مراكزي وتوصياتي")).toBeTruthy();
    expect(screen.getAllByText(/حسب آخر تحديث/).length).toBeGreaterThan(0);
    expect(screen.getByText("المراكز الشخصية · القراءة الحالية")).toBeTruthy();
    expect(screen.getByText("CORE_LIVE")).toBeTruthy();
    expect(screen.getByText("السعر في القراءة")).toBeTruthy();
    expect(screen.getByText("العائد السعري")).toBeTruthy();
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
    expect(screen.getByText(/لا توجد نتيجة قابلة للقياس: 2/)).toBeTruthy();
    expect(screen.getByText(/ليس عائد رأس مال/)).toBeTruthy();
  });

  it("unifies account, analyst and channel scopes without substituting open, analyst or channel basis", () => {
    authUser={role:"analyst",canCreateRecommendation:true};
    analystState={data:{ok:true,as_of:"2026-08-22T10:45:00Z",profile:{analyst_code:"LAB-53"},health:{active_recommendations:6,sample_size:987,win_rate_pct:12.3,total_pnl_pct:888}}};
    const view=render(<Workspace/>);
    const top=screen.getByRole("region",{name:"تقارير الأداء الموحدة"});
    const report=within(top);
    expect(screen.getByRole("link",{name:"تقارير الأداء"}).getAttribute("href")).toBe(`#${top.id}`);
    expect(top.closest("[dir]")?.getAttribute("dir")).toBe("rtl");
    expect(report.getByText(/عائد جزئي محقّق للمراكز المفتوحة: غير متاح/)).toBeTruthy();
    expect(report.getByText(/ليس إثبات اكتمال الخروجات|لا إثبات اكتمال الخروجات/)).toBeTruthy();
    const account = within(report.getByRole("region",{name:"ملخص سجل الحساب"}));
    expect(account.getByText(/1.20%.*4 صفقة/)).toBeTruthy();
    const channel = within(report.getByRole("region",{name:"أداء قناة بعينها"}));
    expect(channel.getByText("غير متاح من قراءات Web الحالية.")).toBeTruthy();
    expect(channel.queryByText(/1.20|987|12.3|888/)).toBeNull();
    const analyst=within(report.getByRole("region",{name:"سجل توصيات المحلل"}));
    expect(analyst.getByText("987")).toBeTruthy();
    expect(analyst.getByText("2026-08-22 10:45:00 UTC")).toBeTruthy();
    expect(analyst.getByRole("link",{name:/عرض سجل توصياتي/}).getAttribute("href")).toBe("/analysts/LAB-53#analyst-recommendations");
    expect(report.queryByText(/12.3%|888%/)).toBeNull();
    expect(ledgerRead).not.toHaveBeenCalled();
    fireEvent.click(report.getByRole("button",{name:"عرض ملخص التصدير"}));
    expect(report.getByRole("region",{name:"نطاق تصدير سجل الأداء"}).textContent).toMatch(/توصياتي الفردية.*كامل الفترة.*4 مغلقة مقاسة/);
    queryState = {...queryState,isError:true}; view.rerender(<Workspace/>);
    expect(account.queryByText(/1.20%/)).toBeNull();
    expect(analyst.getByText("987")).toBeTruthy();
    expect(report.getByText("75.00%")).toBeTruthy();
  });

  it("withholds a result labelled as another scope even when Core attached finite numbers", () => {
    const data=queryState.data as {performance:{result_contract:{scope:string}}};
    data.performance.result_contract.scope="PERSONAL_CLOSED_ACTIVATED_BY_CHANNEL";
    render(<Workspace/>);
    const account=within(screen.getByRole("region",{name:"ملخص سجل الحساب"}));
    expect(account.queryByText(/1.20%|75.00%/)).toBeNull();
    expect(account.getByText(/العائد السعري للصفقات المغلقة: غير متاح/)).toBeTruthy();
  });

  it("states an empty denominator when the contract has no measured result", () => {
    const data = queryState.data as { performance: Record<string, unknown> };
    // legacy 0% values are present in the payload but must never surface once the contract exists
    data.performance = { total_pnl_pct: 0, win_rate_pct: 0, result_contract: { contract_version:"A1",scope:"PERSONAL_CLOSED_ACTIVATED",unit:"PRICE_RETURN_PCT",value: null, availability: "NO_RESULT", denominator: 0, not_capital_return: true, basis_mix: { WEIGHTED_EXITS: 0, LEGACY_LAST_EXIT: 0, EXITS_INCOMPLETE: 0 }, excluded: {}, counts: { winning: 0, losing: 0, breakeven: 0 }, win_rate_pct: { value: null, numerator: 0, denominator: 0 } } };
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

  it("shows recorded personal events without presenting them as delivered notifications", () => {
    render(<Workspace />);
    const events = within(screen.getByRole("region",{name:"أحدث أحداثك المسجّلة"}));
    expect(events.getByText("تفعيل الصفقة ·")).toBeTruthy();
    expect(events.getByText(/ليست إيصالات تنبيه للحساب/)).toBeTruthy();
    expect(events.queryByText(/TRADE ACTIVATED/)).toBeNull();
    expect(screen.getByText("المسودات وما بانتظار المراجعة")).toBeTruthy();
    expect(screen.getByText(/لا تعيد قراءة Core القائمة قائمةً لمسودات/)).toBeTruthy();
  });

  it("opens the single Arabic My Alerts section on this page with an explicit missing contract", () => {
    render(<Workspace />);
    const link = screen.getByRole("link", {name:"تنبيهاتي"});
    const section = screen.getByRole("region", {name:"تنبيهاتي"});
    expect(section.id).toBe("my-alerts");
    expect(link.getAttribute("href")).toBe(`#${section.id}`);
    expect(section.closest("[dir]")?.getAttribute("dir")).toBe("rtl");
    expect(within(section).getByText(/سجل تنبيهات هذا الحساب/).textContent).toContain("غير متاح");
    expect(within(section).getByText("غير متاح",{exact:true})).toBeTruthy();
    expect(within(section).getByText(/لا يعني ذلك عدم وجود تنبيهات/)).toBeTruthy();
    expect(within(section).queryByRole("link")).toBeNull();
    expect(within(section).queryByRole("list")).toBeNull();
  });

  it("does not change My Alerts when the recommendation read is empty or when another read fails", () => {
    const view = render(<Workspace />);
    const section = () => screen.getByRole("region", {name:"تنبيهاتي"});
    const events = () => within(screen.getByRole("region", {name:"أحدث أحداثك المسجّلة"}));
    const note = section().textContent;
    expect(events().getByText("تفعيل الصفقة ·")).toBeTruthy();
    queryState = {...queryState, data:undefined, isError:true};
    view.rerender(<Workspace />);
    expect(screen.getByText("تعذر تحميل القراءة الحية")).toBeTruthy();
    expect(events().getByText("تفعيل الصفقة ·")).toBeTruthy();
    expect(section().textContent).toBe(note);
    recommendationsState = {data:{as_of:"2026-08-22T12:00:00Z",items:[]}};
    view.rerender(<Workspace />);
    expect(events().getByText("لا توجد أحداث متاحة في القراءة الحالية.")).toBeTruthy();
    expect(section().textContent).toBe(note);
    recommendationsState = {isError:true};
    view.rerender(<Workspace />);
    expect(events().getByText("تعذر تحميل حالات المتداول الآن.")).toBeTruthy();
    expect(section().textContent).toBe(note);
  });

  it("groups real receipts by the source reference and links only an owned detail; each read fails independently", () => {
    const receipt = {recommendation_ref:"REC-LAB-A",detail_ref:"USR-LAB/T-1",alert_type:"تنبيه متابعة",source:"مراجعة تاريخية لسجل التوصية",
      delivery_state:"SENT",delivery_state_label:"إرسال مسجّل",created_at:"2026-08-22T09:01:00Z",sent_at:"2026-08-22T12:04:00+03:00",read_at:null};
    const read = {as_of:"2026-08-22T09:15:00Z",coverage:{limit:100},items:[receipt,
      {...receipt, recommendation_ref:"REC-LAB-B", detail_ref:null, alert_type:"رصد تعديل منشور", source:"تدقيق منشور التوصية في تيليجرام", delivery_state:"FAILED", delivery_state_label:"فشل مسجّل",sent_at:null},
      {...receipt, alert_type:"تعذّر الوصول إلى منشور", delivery_state:"PENDING", delivery_state_label:"بانتظار الإرسال", sent_at:null},
      {...receipt, recommendation_ref:null, detail_ref:null}]};
    alertState = {data:{state:"ready",read}};
    const view=render(<Workspace />);
    const group = within(screen.getByRole("region",{name:"تنبيهات REC-LAB-A"}));
    expect(group.getAllByRole("listitem")).toHaveLength(2);
    expect(group.getByRole("link",{name:"تفاصيل التوصية"}).getAttribute("href")).toBe("/recommendations?ref=USR-LAB%2FT-1");
    expect(group.getByText("2026-08-22 09:04:00 UTC")).toBeTruthy();
    expect(group.getAllByText("غير متاح")).toHaveLength(3);
    const alerts = () => within(screen.getByRole("region",{name:"تنبيهاتي"}));
    expect(alerts().getByText("2026-08-22 09:15:00 UTC")).toBeTruthy();
    expect(alerts().getByText("فشل مسجّل")).toBeTruthy();
    expect(alerts().getAllByText("رابط التفاصيل: غير متاح")).toHaveLength(2);
    expect(alerts().getByText("مرجع التوصية: غير متاح")).toBeTruthy();
    expect(alerts().queryByText("SENT")).toBeNull();
    recommendationsState = {isError:true}; view.rerender(<Workspace/>);
    expect(alerts().getByText("فشل مسجّل")).toBeTruthy();
    alertState = {...alertState,isError:true}; view.rerender(<Workspace/>);
    expect(alerts().getByText("تعذر تحميل إيصالات التنبيهات من Core.")).toBeTruthy();
    expect(alerts().queryByText("فشل مسجّل")).toBeNull();
    alertState = {data:{state:"ready",read:{...read,items:[]}}}; view.rerender(<Workspace/>);
    expect(alerts().getByText(/لا توجد إيصالات تنبيهات مسجّلة لهذا الحساب/)).toBeTruthy();
    expect(alerts().queryByText(/قراءة إيصالات التنبيهات غير متاحة الآن/)).toBeNull();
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
    const alerts=() => within(screen.getByRole("region", {name:"توصياتك المتتبعة · ما يحتاج انتباهك"}));
    expect(funnel().getByText(/لا سجلات في قراءة دورة الحياة الحالية/)).toBeTruthy();
    expect(funnel().queryByText(/0%/)).toBeNull();
    expect(alerts().getByText(/لا توجد سجلات مفعّلة أو معلقة/)).toBeTruthy();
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
    expect(alerts().getByText("تعذر تحميل حالات المتداول الآن.")).toBeTruthy();
    expect(alerts().queryByText(/لا توجد سجلات مفعّلة أو معلقة/)).toBeNull();
  });


  it("links creation only with the existing role and grant, separates the analyst read, and keeps its scope explicit", () => {
    analystState={data:{ok:true,as_of:"2026-08-22T10:45:00Z",profile:{analyst_code:"LAB-53"},health:{active_recommendations:19,sample_size:73}}};
    const view=render(<Workspace/>);
    expect(analystRead).toHaveBeenLastCalledWith(undefined,expect.objectContaining({enabled:false}));
    expect(screen.queryByRole("link",{name:"ابدأ إنشاء توصية"})).toBeNull();
    expect(screen.queryByText("73")).toBeNull();
    authUser={role:"analyst",canCreateRecommendation:false};view.rerender(<Workspace/>);
    expect(analystRead).toHaveBeenLastCalledWith(undefined,expect.objectContaining({enabled:true}));
    const analyst=()=>within(screen.getByRole("region",{name:"سجل توصيات المحلل"}));
    expect(analyst().getByText("2026-08-22 10:45:00 UTC")).toBeTruthy();
    expect(analyst().getByText("19")).toBeTruthy();
    expect(analyst().getByText("73")).toBeTruthy();
    expect(analyst().getByRole("link",{name:"عرض سجل توصياتي بحسب السوق والفترة"}).getAttribute("href")).toBe("/analysts/LAB-53#analyst-recommendations");
    expect(analyst().getByText(/تفاصيل توصيات النشر الفردية.*غير متاحة/)).toBeTruthy();
    expect(screen.queryByRole("link",{name:"ابدأ إنشاء توصية"})).toBeNull();
    authUser={role:"analyst",canCreateRecommendation:true};view.rerender(<Workspace/>);
    expect(screen.getByRole("link",{name:"ابدأ إنشاء توصية"}).getAttribute("href")).toBe("/analyst/workspace");
    analystState={...analystState,isError:true};view.rerender(<Workspace/>);
    expect(analyst().queryByText("73")).toBeNull();
    expect(analyst().getByText("قراءة سجل المحلل غير متاحة.")).toBeTruthy();
    expect(screen.getByText(/مراكز مفتوحة: 1/)).toBeTruthy();
  });

  it("shows separately timed recorded size, event and ledger data and never treats pending as a position", () => {
    const row={public_ref:"USR-TEST/T-0003",display_ref:"T-0003",asset:"BTCUSDT",status:"ACTIVATED",open_size_percent:63.75,
      timeline:[{event_type:"TP1_HIT",event_timestamp:"2026-08-22T12:01:00+03:00"}]};
    recommendationsState={data:{as_of:"2026-08-22T12:10:00Z",items:[row,
      {...row,public_ref:"USR-TEST/T-0004",display_ref:"T-0004",asset:"ETHUSDT",status:"PENDING_ACTIVATION",open_size_percent:100,
        timeline:[{event_type:"MANUAL_PENDING_ENTRY_UPDATED",event_timestamp:"2026-08-22T11:55:00Z"}]},
      {...row,public_ref:" ",display_ref:"INVALID",asset:"SOLUSDT"}]}};
    const view=render(<Workspace/>);
    const attention=()=>within(screen.getByRole("region",{name:"توصياتك المتتبعة · ما يحتاج انتباهك"}));
    const active=attention().getByRole("link",{name:/BTCUSDT/});
    expect(active.getAttribute("href")).toBe("/recommendations?ref=USR-TEST%2FT-0003");
    expect(active.textContent).toMatch(/63.75%.*تحقق الهدف 1.*09:01:00 UTC/);
    expect(attention().getByText("2026-08-22 12:10:00 UTC")).toBeTruthy();
    expect(attention().getByRole("link",{name:/ETHUSDT/}).textContent).toMatch(/لا مركز مفتوح/);
    expect(attention().queryByRole("link",{name:/SOLUSDT/})).toBeNull();
    const events=within(screen.getByRole("region",{name:"أحدث أحداثك المسجّلة"}));
    expect(events.getAllByRole("link").map(link=>link.textContent)).toEqual(["T-0004","T-0003"]);
    const record=within(screen.getByRole("region",{name:"ملخص سجل الحساب"}));
    expect(record.getByText("2026-08-22 12:00:00 UTC")).toBeTruthy();
    recommendationsState={data:{items:[row]}};view.rerender(<Workspace/>);
    expect(attention().getByText("غير متاح",{selector:"bdi"})).toBeTruthy();
    expect(attention().queryByText("63.75%")).toBeNull();
  });

});
