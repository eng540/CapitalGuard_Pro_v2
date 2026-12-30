import React from "react";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import type { CoreAnalystPublicationStatus, CoreAnalystRecommendationConfirmation } from "../../../server/core-adapter";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({
  quote: undefined as undefined | Record<string, unknown>, updated: 0, options: {} as Record<string, any>,
  assets: undefined as undefined | Array<{symbol:string}>,
  refresh: vi.fn(), noop: vi.fn(), preview: {} as Record<string, unknown>,
  confirmError: undefined as undefined | { message: string; data?: unknown },
  previewError: undefined as undefined | { message: string; data?: unknown },
  recovery: undefined as undefined | {state:string; confirmation?: CoreAnalystRecommendationConfirmation},
  pubRead: {} as Record<string, unknown>, pubRefetch:vi.fn(),
  pub: undefined as CoreAnalystPublicationStatus | undefined,
  pubInput: undefined as {publicRef: string} | undefined,
  pubPolicy: undefined as ((query: {state:{data: CoreAnalystPublicationStatus | undefined}}) => number | false) | undefined, channels: undefined as undefined | Array<{id:number;title:string}>,
  dashboardRead: {} as Record<string, unknown>, dashboardRefetch: vi.fn(),
  channelRead: {isError:false,isLoading:false,isFetching:false}, channelRefetch:vi.fn(),
  deferPreview: false, resolvePreview: undefined as (() => void) | undefined,
}));
vi.mock("@/components/DashboardLayout", () => ({default: ({children}: {children: React.ReactNode}) => <div>{children}</div>}));
vi.mock("@/lib/trpc", () => ({trpc: {
  auth: {me: {useQuery: () => ({data: {openId:"fixture-analyst"}})}},
  capitalguard: {
    core: {price: {useQuery: (_input: unknown, options: Record<string, any>) => {
      h.options = options;
      return {data:h.quote, dataUpdatedAt:h.updated, refetch:h.refresh, isLoading:false};
    }}},
    recommendationChartMarket: {useQuery: () => ({})},
    analyst: {
      dashboard:{useQuery: () => ({...h.dashboardRead,refetch:h.dashboardRefetch})}, assets:{useQuery: () => ({data:h.assets})}, publicationChannels:{useQuery: () => ({data:h.channels,...h.channelRead,refetch:h.channelRefetch})},
      recommendationAttempt:{useQuery: () => ({data:h.recovery})}, recommendationPublication:{useQuery: (input: {publicRef:string}, options: {refetchInterval: NonNullable<typeof h.pubPolicy>}) => {
        h.pubInput = input; h.pubPolicy = options.refetchInterval;
        return {data:h.pub, ...h.pubRead, refetch:h.pubRefetch};
      }},
      previewRecommendation:{useMutation: ({onSuccess,onSettled}: {onSuccess:(result:unknown,input:unknown)=>void;onSettled:()=>void}) => ({get error() { return h.previewError; }, mutate:(input:unknown) => {
        h.noop(input);
        if (h.previewError) { onSettled(); return; }
        const submitted = input as { asset: string; orderType: string; market: string; side: string; notes: string; channelIds: number[] };
        const channelIds = submitted.channelIds;
        const deliver = () => {
          onSuccess({preview_token:"fixture-preview",asset:submitted.asset,market:submitted.market,side:submitted.side,order_type:submitted.orderType,
            entry:"104",stop_loss:"90",targets:[{price:"110",close_percent:100}],leverage_x:null,notes:submitted.notes,
            initial_lifecycle_status:submitted.orderType === "MARKET" ? "ACTIVE" : "PENDING",
            market_slippage_pct:"0.10", market_review_observed_at:new Date(Date.now()).toISOString(),
            market_entry_band:{min:"103.896",max:"104.104"},market_review_expires_at:new Date(Date.now()+10_000).toISOString(),
            publication:{eligible_channel_count:channelIds.length,channels:channelIds.map(id => ({id,title:"Fixture channel"}))},...h.preview},input);
          onSettled();
        };
        if (h.deferPreview) h.resolvePreview = deliver;
        else deliver();
      }})},
      confirmRecommendation:{useMutation: ({onError,onSettled}: {onError:(error:unknown)=>void;onSettled:()=>void}) => ({error:h.confirmError,mutate:(input:unknown) => {
        h.noop(input);
        if (h.confirmError) { onError(h.confirmError); onSettled(); }
      }})},
    },
  },
}}));
import AnalystWorkspace from "./AnalystWorkspace";

const start = Date.parse("2026-12-17T11:00:00Z");
function quote(stamp: number, fetched: number, remaining: number, market = "Futures") {
  h.quote = {symbol:"BTCUSDT",market,source:"venue_only",status:"available",clock_basis:"venue",
    price:104,price_exact:"104",observed_at:new Date(stamp).toISOString(),remaining_ms:remaining};
  h.updated=fetched;
}
function openMarket(market = "Futures") {
  const view = render(<AnalystWorkspace/>);
  if (market === "Spot") fireEvent.change(screen.getByRole("combobox", {name:"تبديل السوق"}), {target:{value:"Spot"}});
  for (const [label, value] of [["أدنى دخول MARKET", "103.90"], ["أعلى دخول MARKET", "104.10"]]) {
    const field = screen.queryByLabelText(label);
    if (field) fireEvent.change(field, {target:{value}});
  }
  fireEvent.change(screen.getByRole("textbox", {name:"وقف الخسارة"}), {target:{value:"90"}});
  fireEvent.change(screen.getByPlaceholderText("هدف 1"), {target:{value:"110"}});
  return view;
}
function delay() {
  const policy=h.options.refetchInterval;
  return typeof policy === "function" ? policy({state:{data:h.quote,dataUpdatedAt:h.updated}}) : policy;
}
beforeEach(() => {h.dashboardRead={}; h.dashboardRefetch.mockClear(); window.sessionStorage.clear(); window.localStorage.clear(); h.preview={}; h.confirmError=undefined; h.previewError=undefined; h.recovery=undefined; h.assets=undefined; h.pub=undefined; h.pubRead={}; h.pubRefetch.mockClear(); h.pubInput=undefined; h.pubPolicy=undefined; h.channels=[{id:101,title:"Fixture channel"}]; h.channelRead={isError:false,isLoading:false,isFetching:false}; h.channelRefetch.mockClear(); window.localStorage.setItem("cg-analyst-create-preferences:fixture-analyst", JSON.stringify({channelIds:[101]})); h.deferPreview=false; h.resolvePreview=undefined; vi.stubGlobal("React", React); vi.useFakeTimers(); vi.setSystemTime(start); quote(start,start,10_000);});
afterEach(() => {cleanup(); vi.unstubAllGlobals(); vi.useRealTimers(); vi.restoreAllMocks(); h.refresh.mockClear(); h.noop.mockClear();});

const performance = {eligible_for_ranking:false, sample_size:2, win_rate_pct:50, total_pnl_pct:1, profit_factor:1,
  max_drawdown_pct:1, risk_exposure_pct:0, signal_health:{avg_minutes_to_first_target:4,target_observation_count:1,reversed_before_entry_count:0}};

it("distinguishes unavailable dashboard data from a genuinely insufficient sample and retries only that read", () => {
  const health = performance;
  h.dashboardRead = {isLoading:true,isFetching:true,fetchStatus:"fetching"};
  const view = openMarket();
  const summary = screen.getByRole("button", {name:"أداء سجل توصياتك"});
  fireEvent.click(summary);
  const panel = within(screen.getByRole("dialog", {name:"أداء سجل توصياتك"}));
  expect(panel.getByRole("status").textContent).toContain("جارٍ تحميل أداء سجل توصياتك");
  expect(panel.queryByText("عينة غير كافية")).toBeNull();

  h.dashboardRead = {isError:true,fetchStatus:"idle",data:{health}};
  view.rerender(<AnalystWorkspace/>);
  expect(panel.getByRole("alert").textContent).toContain("يمكنك متابعة إنشاء التوصية");
  expect(panel.queryByText("عينة غير كافية")).toBeNull();
  expect(panel.queryByText("50.0%")).toBeNull();
  expect(screen.getByRole<HTMLButtonElement>("button", {name:"معاينة آمنة"}).disabled).toBe(false);
  fireEvent.click(panel.getByRole("button", {name:"إعادة القراءة"}));
  expect(h.dashboardRefetch.mock.calls).toEqual([[{cancelRefetch:false}]]);
  expect(h.channelRefetch).not.toHaveBeenCalled();
  expect(h.noop).not.toHaveBeenCalled();

  h.dashboardRead = {...h.dashboardRead,isFetching:true,fetchStatus:"fetching"};
  view.rerender(<AnalystWorkspace/>);
  expect(panel.queryByRole("button", {name:"إعادة القراءة"})).toBeNull();
  expect(panel.queryByText("عينة غير كافية")).toBeNull();
  h.dashboardRead = {fetchStatus:"idle",data:{health}};
  view.rerender(<AnalystWorkspace/>);
  expect(panel.getByText("عينة غير كافية")).toBeTruthy();
  expect(panel.getByText("50.0%")).toBeTruthy();
  expect(screen.getByRole<HTMLInputElement>("textbox", {name:"وقف الخسارة"}).value).toBe("90");
  expect(screen.getByRole("button", {name:"معاينة آمنة"})).toBeTruthy();

  h.dashboardRead = {fetchStatus:"idle",data:{health:{...health,eligible_for_ranking:true}}};
  view.rerender(<AnalystWorkspace/>);
  expect(panel.getByText("مؤهل للترتيب")).toBeTruthy();
  expect(panel.queryByText("عينة غير كافية")).toBeNull();
});

it("does not display default performance zeros or a ranking judgment for a confirmed empty sample", () => {
  const zeroResults = {...performance, win_rate_pct:0, total_pnl_pct:0, profit_factor:0, max_drawdown_pct:0,
    risk_exposure_pct:2.5, signal_health:{avg_minutes_to_first_target:null,target_observation_count:0,reversed_before_entry_count:7}};
  h.dashboardRead = {fetchStatus:"idle",data:{health:{...zeroResults,sample_size:0}}};
  const view = openMarket();
  const summary = screen.getByRole("button", {name:"أداء سجل توصياتك"});
  fireEvent.click(summary);
  const panel = within(screen.getByRole("dialog", {name:"أداء سجل توصياتك"}));
  expect(panel.getByRole("status").textContent).toBe("لا نتائج أداء مقاسة. عدد التوصيات المغلقة ذات النتيجة المقاسة: 0.");
  expect(panel.queryByText("عينة غير كافية")).toBeNull();
  expect(panel.queryByText("مؤهل للترتيب")).toBeNull();
  expect(panel.queryByText("0.0%")).toBeNull();
  expect(panel.queryByText("0.00%")).toBeNull();
  expect(panel.queryByText("معامل الربح")).toBeNull();
  expect(panel.queryByRole("button", {name:"إعادة القراءة"})).toBeNull();
  expect(panel.getByText("مؤشرات خارج عينة الأداء المقاسة")).toBeTruthy();
  expect(panel.getByText("2.50%")).toBeTruthy();
  expect(panel.getByText(/كل مسافة نسبة إلى سعر الدخول الفعلي/)).toBeTruthy();
  expect(screen.getByText("مساحة عمل المحلل · إنشاء موجّه")).toBeTruthy();

  h.dashboardRead = {fetchStatus:"idle",data:{health:{...zeroResults,sample_size:0,risk_exposure_pct:0,active_recommendations:4}}};
  view.rerender(<AnalystWorkspace/>);
  expect(panel.getByText("غير متاح")).toBeTruthy();
  expect(panel.getByText(/لا عدد موثّق للتوصيات المفعّلة ذات سعر دخول صالح/)).toBeTruthy();
  expect(panel.queryByText("0.00%")).toBeNull();
  expect(panel.getByText("7")).toBeTruthy();
  expect(screen.getByRole<HTMLButtonElement>("button", {name:"معاينة آمنة"}).disabled).toBe(false);

  h.dashboardRead = {fetchStatus:"idle",data:{health:{...zeroResults,sample_size:3}}};
  view.rerender(<AnalystWorkspace/>);
  expect(panel.queryByText(/لا نتائج أداء مقاسة/)).toBeNull();
  expect(panel.getByText("عينة غير كافية")).toBeTruthy();
  expect(panel.getByText("0.0%")).toBeTruthy();
  expect(panel.getByText("عدد التوصيات المقاسة: 3")).toBeTruthy();
  expect(panel.getByText("عدد التوصيات المقاسة: 3 · مجموع عوائد السعر، لا عائد رأس المال.")).toBeTruthy();
  expect(panel.getByText("عدد التوصيات المقاسة: 3 · محسوب من مجموع عوائد السعر، لا من رأس المال.")).toBeTruthy();
  expect(panel.getAllByText("0.00%")).toHaveLength(2);
});

it.each([undefined, -1, 0.5, "0"])("does not turn an invalid sample size (%s) into an empty or measured result", sample_size => {
  h.dashboardRead = {fetchStatus:"idle",data:{health:{...performance,sample_size}}};
  openMarket();
  const summary = screen.getByRole("button", {name:"أداء سجل توصياتك"});
  fireEvent.click(summary);
  const panel = within(screen.getByRole("dialog", {name:"أداء سجل توصياتك"}));
  expect(panel.getByRole("alert").textContent).toContain("تعذّر تحميل أداء سجل توصياتك");
  expect(panel.getByRole("button", {name:"إعادة القراءة"})).toBeTruthy();
  expect(panel.queryByText(/لا نتائج أداء مقاسة/)).toBeNull();
  expect(panel.queryByText("50.0%")).toBeNull();
});

it("refreshes a visible MARKET workspace well before the hard expiry on each healthy polling cycle", () => {
  const view=openMarket();
  for (let i=0;i<4;i++) {
    const current=Date.now();
    const delayMs=delay();
    expect(delayMs).toBeGreaterThanOrEqual(1200);
    expect(delayMs).toBeLessThanOrEqual(4000);
    act(() => vi.advanceTimersByTime(delayMs + 250));
    expect(screen.getByText("104")).toBeTruthy(); // old quote remained usable until response
    quote(current+delayMs,Date.now(),9750);
    view.rerender(<AnalystWorkspace/>);
  }
  quote(Date.now()-7400,Date.now(),2600);
  view.rerender(<AnalystWorkspace/>);
  expect(delay()).toBe(1200); // remaining life can shorten, never spin
});

it("moves a fresh signed review before the same confirm control, and focuses its heading without confirming", () => {
  const view = openMarket();
  const confirm = screen.getByRole("button", { name: "تأكيد وإنشاء" }) as HTMLButtonElement;
  expect(confirm.disabled).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "معاينة آمنة" }));
  const review = screen.getByRole("region", { name: "تفاصيل المعاينة" });
  const heading = screen.getByRole("heading", { name: "مراجعة التوصية قبل النشر" });
  expect(review.contains(confirm)).toBe(true);
  expect(review.textContent).toMatch(/110.*Fixture channel/);
  expect(within(review).getByText("نوع الدخول").nextElementSibling?.textContent).toBe("MARKET");
  expect(within(review).getByText("سعر المعاينة الموقّع")).toBeTruthy();
  expect(review.textContent).toContain("MARKET"); // 2k English financial terms
  expect(document.activeElement).toBe(heading);
  expect(confirm.disabled).toBe(false);
  expect(h.noop).toHaveBeenCalledOnce(); // Preview only; focus never commits.
  confirm.focus();
  view.rerender(<AnalystWorkspace/>);
  expect(document.activeElement).toBe(confirm); // A refresh must not steal focus back.
});

it("moves focus from the signed review to a channel without changing its selection or triggering a write", () => {
  openMarket();
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  const channel = screen.getByRole("checkbox", {name:"Fixture channel"}) as HTMLInputElement;
  expect(channel.checked).toBe(true);
  h.noop.mockClear();
  fireEvent.click(screen.getByRole("button", {name:"تغيير القنوات"}));
  expect(document.activeElement).toBe(channel);
  expect(channel.checked).toBe(true);
  expect(screen.getByRole("region", {name:"تفاصيل المعاينة"})).toBeTruthy();
  expect(h.noop).not.toHaveBeenCalled();
  fireEvent.click(channel);
  expect(screen.queryByRole("region", {name:"تفاصيل المعاينة"})).toBeNull();
  expect((screen.getByRole("button", {name:"تأكيد وإنشاء"}) as HTMLButtonElement).disabled).toBe(true);
  expect(h.noop).not.toHaveBeenCalled();
});

it("focuses the publication heading when no eligible channel is available", () => {
  h.channels = [];
  openMarket();
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  h.noop.mockClear();
  fireEvent.click(screen.getByRole("button", {name:"تغيير القنوات"}));
  expect(document.activeElement).toBe(screen.getByRole("heading", {name:"اختر القنوات"}));
  expect((screen.getByRole("button", {name:"تأكيد وإنشاء"}) as HTMLButtonElement).disabled).toBe(true);
  expect(h.noop).not.toHaveBeenCalled();
});

it("fails closed at real expiry when refresh did not deliver a new timestamp", () => {
  openMarket();
  expect(screen.getByText("104")).toBeTruthy();
  const confirm=screen.getByRole("button", {name:"تأكيد وإنشاء"}) as HTMLButtonElement;
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  expect(confirm.disabled).toBe(false);
  h.noop.mockClear();
  act(() => vi.advanceTimersByTime(10_001));
  expect(screen.getByText(/لا تتوفر لقطة منصة مؤرّخة/)).toBeTruthy();
  expect((screen.getByRole("button", {name:"معاينة آمنة"}) as HTMLButtonElement).disabled).toBe(true);
  expect((screen.getByRole("button", {name:"تأكيد وإنشاء"}) as HTMLButtonElement).disabled).toBe(true);
  expect(h.noop).not.toHaveBeenCalled();
});

it("does not poll hidden MARKET tabs and requests one fresh sample immediately on return", () => {
  let visibility: DocumentVisibilityState="visible";
  vi.spyOn(document,"visibilityState","get").mockImplementation(() => visibility);
  const view=openMarket();
  expect(h.options.refetchIntervalInBackground).toBe(false);
  visibility="hidden"; document.dispatchEvent(new Event("visibilitychange"));
  expect(h.refresh).not.toHaveBeenCalled();
  act(() => vi.advanceTimersByTime(12_000));
  expect(screen.getByText(/لا تتوفر لقطة منصة مؤرّخة/)).toBeTruthy();
  visibility="visible"; document.dispatchEvent(new Event("visibilitychange"));
  expect(h.refresh).toHaveBeenCalledTimes(1);
  expect(h.refresh).toHaveBeenCalledWith({cancelRefetch:false});
  quote(Date.now(),Date.now(),10_000);
  view.rerender(<AnalystWorkspace/>);
  expect(screen.getByText("104")).toBeTruthy();
});


it.each(["Spot", "Futures"])("%s confirms a signed entry one cent above the older displayed quote", market => {
  quote(start,start,10_000,market);
  h.preview={entry:"104.01", market_entry_band:{min:"103.90599",max:"104.11401"}};
  openMarket(market);
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  const confirm=screen.getByRole("button", {name:"تأكيد وإنشاء"}) as HTMLButtonElement;
  expect(confirm.disabled).toBe(false);
  expect(screen.queryByText(/انتهت صلاحية المعاينة الموقعة/)).toBeNull();
  expect(screen.getByText("-0.01")).toBeTruthy();
  h.noop.mockClear();
  fireEvent.click(confirm);
  expect(h.noop).toHaveBeenCalledOnce();
  expect(h.noop.mock.calls[0][0]).toMatchObject({reviewedMarketEntry:"104.01",marketSlippagePct:"0.10",previewToken:"fixture-preview"});
});

it.each(["Spot", "Futures"].flatMap(market => ["expired", "outside", "stop", "target", "share", "channel"].map(reason => [market, reason])))
  ("%s blocks confirmation for %s", (market, reason) => {
    quote(start,start,10_000,market);
    h.preview={...({expired:{market_review_expires_at:new Date(start-1).toISOString()},outside:{entry:"104.11",market_entry_band:{min:"104.00589",max:"104.21411"}},
      stop:{stop_loss:"91"}, target:{targets:[{price:"111",close_percent:100}]}, share:{targets:[{price:"110",close_percent:99}]},
      channel:{publication:{eligible_channel_count:1,channels:[{id:99,title:"Incorrect channel"}]}}} as const)[reason as "expired"]};
    openMarket(market);
    fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
    const confirm = screen.getByRole("button", {name:"تأكيد وإنشاء"}) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    if (reason === "outside") {
      expect(screen.getByText("السعر الحالي خارج الانزلاق المسموح. اطلب معاينة جديدة؛ لم تُنشأ توصية.")).toBeTruthy();
      expect(screen.getByText("104.11")).toBeTruthy();
      h.noop.mockClear();
      fireEvent.click(confirm);
      expect(h.noop).not.toHaveBeenCalled();
    }
  });


it("clears a definitively refused signed confirmation but retains its recovery reference", () => {
  const ref = `preview-v1-${"a".repeat(64)}`;
  h.preview = {attempt_ref:ref};
  h.recovery = {state:"NOT_RECORDED"};
  h.confirmError = { message:"Fixed transport copy", data:{code:"BAD_REQUEST", analystConfirmReason:"MARKET_REVIEW_CHANGED"} };
  openMarket();
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  h.noop.mockClear();
  fireEvent.click(screen.getByRole("button", {name:"تأكيد وإنشاء"}));
  expect(h.noop).toHaveBeenCalledOnce();
  expect(screen.getByText(/أعد المعاينة وراجع الأهداف/)).toBeTruthy();
  expect((screen.getByRole("button", {name:"تأكيد وإنشاء"}) as HTMLButtonElement).disabled).toBe(true);
  expect(screen.queryByRole("button", {name:"أعد المحاولة بنفس التأكيد"})).toBeNull();
  expect(window.sessionStorage.getItem("cg-create-outcome:fixture-analyst")).toBe(ref);
});

it("retries an unchanged unresolved attempt, but recovers it by reference after a form edit", () => {
  const ref = `preview-v1-${"b".repeat(64)}`;
  h.preview = {attempt_ref:ref};
  h.confirmError = {message:"MARKET_REVIEW_CHANGED", data:{code:"INTERNAL_SERVER_ERROR"}};
  openMarket();
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  h.noop.mockClear();
  fireEvent.click(screen.getByRole("button", {name:"تأكيد وإنشاء"}));
  const sent = h.noop.mock.calls[0][0];
  expect(screen.getByText(/لم يصل رد مؤكد/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", {name:"أعد المحاولة بنفس التأكيد"}));
  expect(h.noop).toHaveBeenCalledTimes(2);
  expect(h.noop.mock.calls[1][0]).toEqual(sent);
  fireEvent.change(screen.getByRole("textbox", {name:"وقف الخسارة"}), {target:{value:"89"}});
  expect(screen.queryByRole("button", {name:"أعد المحاولة بنفس التأكيد"})).toBeNull();
  expect(screen.getByText(/جارٍ التحقق من نتيجة محاولة التأكيد السابقة/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", {name:"تأكيد وإنشاء"}));
  expect(h.noop).toHaveBeenCalledTimes(2);
  expect(window.sessionStorage.getItem("cg-create-outcome:fixture-analyst")).toBe(ref);
});

it("never replaces a manually entered asset when a market's suggestions arrive or refresh", () => {
  h.preview = {order_type:"LIMIT", asset:"ADAUSDT", entry:"100", preview_expires_at:new Date(start + 60_000).toISOString()};
  const view = render(<AnalystWorkspace/>);
  fireEvent.click(screen.getByRole("radio", {name:"LIMIT"}));
  const asset = screen.getByPlaceholderText("مثال BTCUSDT") as HTMLInputElement;
  fireEvent.change(asset, {target:{value:"ADAUSDT"}});
  fireEvent.blur(asset);
  fireEvent.change(screen.getByRole("textbox", {name:"سعر الدخول"}), {target:{value:"100"}});
  fireEvent.change(screen.getByRole("textbox", {name:"وقف الخسارة"}), {target:{value:"90"}});
  fireEvent.change(screen.getByPlaceholderText("هدف 1"), {target:{value:"110"}});
  h.assets = [{symbol:"BTCUSDT"},{symbol:"ETHUSDT"}];
  view.rerender(<AnalystWorkspace/>);
  expect(asset.value).toBe("ADAUSDT");
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  expect(h.noop).toHaveBeenCalledOnce();
  expect(h.noop).toHaveBeenCalledWith(expect.objectContaining({asset:"ADAUSDT",orderType:"LIMIT",entry:100,stopLoss:90,targetsRaw:"110@100"}));
  h.assets = [{symbol:"SOLUSDT"}];
  view.rerender(<AnalystWorkspace/>);
  expect(asset.value).toBe("ADAUSDT");
  expect(screen.getByRole("region", {name:"تفاصيل المعاينة"})).toBeTruthy();
  fireEvent.change(asset, {target:{value:"SOLUSDT"}});
  expect(screen.queryByRole("region", {name:"تفاصيل المعاينة"})).toBeNull();
  expect(h.noop).toHaveBeenCalledOnce();
});

it("shows the authoritative LIMIT expiry and expected pending start without implying a saved row", () => {
  const expiry = new Date(start + 600_000).toISOString();
  h.preview = { order_type: "LIMIT", entry: "100", initial_lifecycle_status: "PENDING", preview_expires_at: expiry };
  render(<AnalystWorkspace/>);
  fireEvent.click(screen.getByRole("radio", {name:"LIMIT"}));
  fireEvent.change(screen.getByRole("textbox", {name:"سعر الدخول"}), {target:{value:"100"}});
  fireEvent.change(screen.getByRole("textbox", {name:"وقف الخسارة"}), {target:{value:"90"}});
  fireEvent.change(screen.getByPlaceholderText("هدف 1"), {target:{value:"110"}});
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  expect(screen.getByText("المعاينة لا تحفظ توصية")).toBeTruthy();
  expect(screen.getByText(/حالة البدء المتوقعة بعد التأكيد: معلّقة/)).toBeTruthy();
  expect(screen.getByText(expiry).getAttribute("datetime")).toBe(expiry);
  const review = screen.getByRole("region", {name:"تفاصيل المعاينة"});
  expect(within(review).getByText("نوع الدخول").nextElementSibling?.textContent).toBe("LIMIT");
  expect(within(review).getByText("سعر الدخول")).toBeTruthy();
  expect(review.textContent).toContain("LIMIT");
  expect(screen.getByRole("button", {name:"تأكيد وإنشاء"}).hasAttribute("disabled")).toBe(false);
  act(() => vi.advanceTimersByTime(600_001));
  expect(screen.getByRole("button", {name:"تأكيد وإنشاء"}).hasAttribute("disabled")).toBe(true);
  expect(screen.getByText(/انتهت صلاحية المعاينة الموقعة/)).toBeTruthy();
});

it.each([
  ["وقف الخسارة", "90", "89"], ["target", "110", "111"], ["share", "100", "99"],
  ["الانزلاق المسموح (%)", "0.10", "0.15"], ["ملاحظة اختيارية", "", "ملاحظة جديدة"],
  ["leverage", "", "2"],
])("invalidates the signed review after editing and reverting %s", (name, original, changed) => {
  openMarket();
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  const field = name === "target" ? screen.getByPlaceholderText("هدف 1") :
    name === "share" ? screen.getByPlaceholderText("نسبة %") :
    name === "leverage" ? screen.getByLabelText("Leverage · Futures فقط") : screen.getByLabelText(name);
  h.noop.mockClear();
  fireEvent.change(field, {target:{value:changed}});
  expect(screen.queryByRole("region", {name:"تفاصيل المعاينة"})).toBeNull();
  const confirm = screen.getByRole("button", {name:"تأكيد وإنشاء"}) as HTMLButtonElement;
  fireEvent.click(confirm);
  fireEvent.change(field, {target:{value:original}});
  expect(confirm.disabled).toBe(true);
  fireEvent.click(confirm);
  expect(h.noop).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  expect(confirm.disabled).toBe(false);
});

it("discards a preview response overtaken by edits, even if the values are restored before it returns", () => {
  h.deferPreview = true;
  openMarket();
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  const stop = screen.getByRole("textbox", {name:"وقف الخسارة"});
  fireEvent.change(stop, {target:{value:"89"}});
  fireEvent.change(stop, {target:{value:"90"}});
  h.noop.mockClear();
  act(() => h.resolvePreview?.());
  expect(screen.queryByRole("region", {name:"تفاصيل المعاينة"})).toBeNull();
  expect(screen.getByText(/أُلغيت المعاينة بعد تغيير المدخلات/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", {name:"تأكيد وإنشاء"}));
  expect(h.noop).not.toHaveBeenCalled();
});

it.each(["asset", "market", "side", "order", "channel"])("invalidates MARKET review when %s changes", field => {
  h.channels = [{id:101,title:"Fixture channel"}];
  openMarket();
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  h.noop.mockClear();
  if (field === "asset") fireEvent.change(screen.getByPlaceholderText("مثال BTCUSDT"), {target:{value:"ETHUSDT"}});
  if (field === "market") fireEvent.change(screen.getByRole("combobox", {name:"تبديل السوق"}), {target:{value:"Spot"}});
  if (field === "side") fireEvent.click(screen.getByRole("radio", {name:"SHORT"}));
  if (field === "order") fireEvent.click(screen.getByRole("radio", {name:"LIMIT"}));
  if (field === "channel") fireEvent.click(screen.getByRole("checkbox", {name:"Fixture channel"}));
  expect(screen.queryByRole("region", {name:"تفاصيل المعاينة"})).toBeNull();
  fireEvent.click(screen.getByRole("button", {name:"تأكيد وإنشاء"}));
  expect(h.noop).not.toHaveBeenCalled();
});

it("requires a new LIMIT preview after a manual entry edit is reverted", () => {
  h.preview = {order_type:"LIMIT",entry:"100",preview_expires_at:new Date(start + 600_000).toISOString()};
  render(<AnalystWorkspace/>);
  fireEvent.click(screen.getByRole("radio", {name:"LIMIT"}));
  const entry = screen.getByRole("textbox", {name:"سعر الدخول"});
  fireEvent.change(entry, {target:{value:"100"}});
  fireEvent.change(screen.getByRole("textbox", {name:"وقف الخسارة"}), {target:{value:"90"}});
  fireEvent.change(screen.getByPlaceholderText("هدف 1"), {target:{value:"110"}});
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  h.noop.mockClear();
  fireEvent.change(entry, {target:{value:"101"}});
  fireEvent.change(entry, {target:{value:"100"}});
  expect(screen.queryByRole("region", {name:"تفاصيل المعاينة"})).toBeNull();
  fireEvent.click(screen.getByRole("button", {name:"تأكيد وإنشاء"}));
  expect(h.noop).not.toHaveBeenCalled();
});

it("keeps a matching STOP MARKET review confirmable until its signed expiry", () => {
  h.preview = {order_type:"STOP_MARKET",entry:"100",initial_lifecycle_status:"PENDING",preview_expires_at:new Date(start + 2_000).toISOString()};
  const { container } = render(<AnalystWorkspace/>);
  fireEvent.click(screen.getByRole("radio", {name:"STOP_MARKET"}));
  fireEvent.change(screen.getByRole("textbox", {name:"سعر التفعيل"}), {target:{value:"100"}});
  fireEvent.change(screen.getByRole("textbox", {name:"وقف الخسارة"}), {target:{value:"90"}});
  fireEvent.change(screen.getByPlaceholderText("هدف 1"), {target:{value:"110"}});
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  const confirm = screen.getByRole("button", {name:"تأكيد وإنشاء"}) as HTMLButtonElement;
  expect(confirm.disabled).toBe(false);
  const review = screen.getByRole("region", {name:"تفاصيل المعاينة"});
  expect(within(review).getByText("LONG").tagName).toBe("DD");
  expect(within(review).getByText("نوع الدخول").nextElementSibling?.textContent).toBe("STOP_MARKET");
  expect(h.noop.mock.lastCall?.[0]).toMatchObject({ market: "Futures", side: "LONG", orderType: "STOP_MARKET" });
  expect(within(review).getByText("سعر التفعيل")).toBeTruthy();
  expect(review.textContent).toContain("STOP_MARKET");
  expect(within(review).getByText(/سعر التفعيل شرط لبدء أمر الوقف، وليس سعر التنفيذ الفعلي/)).toBeTruthy();
  expect(container.textContent).not.toMatch(/PENDING/);
  expect(screen.getByRole("complementary", {name:"ملخص الإنشاء"}).textContent).toContain("BTCUSDT · Futures · LONG · STOP_MARKET");
  h.noop.mockClear();
  act(() => vi.advanceTimersByTime(2_000));
  expect(confirm.disabled).toBe(true);
  expect(screen.getByText(/انتهت صلاحية المعاينة الموقعة/)).toBeTruthy();
  fireEvent.click(confirm);
  expect(h.noop).not.toHaveBeenCalled();
});


it.each([false,true])("does not present delivery as current during a paused Outbox read (retained status: %s)", (retained) => {
  const ref = "REC-OUTBOX-PAUSED";
  window.sessionStorage.setItem("cg-create-outcome:fixture-analyst", `preview-v1-${"d".repeat(64)}`);
  h.recovery = {state:"SAVED", confirmation:{ok:true,entity_type:"RECOMMENDATION",public_ref:ref,
    publication:{state:"QUEUED",queued_delivery_count:1},replayed:false}};
  h.pub = retained ? {schema_version:"fixture",public_ref:ref,publication:{state:"DELIVERED",delivery_count:1,
    delivered_count:1,retrying_count:0,failed_count:0,channels:[{channel_id:101,channel_title:"Retained delivery channel",state:"DELIVERED",attempts:1,
      next_attempt_at:null,sent_at:"2026-12-17T11:00:00Z",failure_code:null}]}} : undefined;
  h.pubRead = {fetchStatus:"paused"};
  const view = render(<AnalystWorkspace/>);
  const receipt = within(screen.getByText(`تم التأكيد: ${ref}`).closest("section")!);
  expect(receipt.getByText(/طلب نشرها في 1 قناة/)).toBeTruthy();
  expect(receipt.queryByText("متابعة التسليم لكل قناة")).toBeNull();
  expect(receipt.queryByText("Retained delivery channel")).toBeNull();
  expect(receipt.getByRole("status").textContent).toContain("قراءة حالة التسليم متوقفة مؤقتاً");
  expect(receipt.queryByRole("button",{name:"تحديث الحالة"})).toBeNull();
  h.pubRead = {fetchStatus:"fetching",isFetching:true};view.rerender(<AnalystWorkspace/>);
  expect(receipt.getByRole("status").textContent).toContain("جارٍ جلب حالة التسليم");
  expect(receipt.queryByText("Retained delivery channel")).toBeNull();
  h.pubRead = {fetchStatus:"idle",isError:true};view.rerender(<AnalystWorkspace/>);
  fireEvent.click(receipt.getByRole("button",{name:"تحديث الحالة"}));
  expect(h.pubRefetch).toHaveBeenCalledWith({cancelRefetch:false});
  h.pubRead = {fetchStatus:"idle"};h.pub = {schema_version:"fixture",public_ref:ref,publication:{state:"DELIVERED",delivery_count:1,
    delivered_count:1,retrying_count:0,failed_count:0,channels:[{channel_id:101,channel_title:"Fresh delivery channel",state:"DELIVERED",attempts:1,
      next_attempt_at:null,sent_at:"2026-12-17T11:01:00Z",failure_code:null}]}};
  view.rerender(<AnalystWorkspace/>);
  expect(receipt.getByText("Fresh delivery channel")).toBeTruthy();
  expect(h.pubInput).toEqual({publicRef:ref});
  expect(h.noop).not.toHaveBeenCalled();
});

it("keeps polling the saved recommendation while any channel remains in progress despite aggregate FAILED", () => {
  const ref = "REC-PUBLICATION-EXACT";
  window.sessionStorage.setItem("cg-create-outcome:fixture-analyst", `preview-v1-${"c".repeat(64)}`);
  h.recovery = {state:"SAVED", confirmation:{ok:true, entity_type:"RECOMMENDATION", public_ref:ref,
    publication:{state:"QUEUED", queued_delivery_count:2}, replayed:false}};
  const row = {channel_id:101, channel_title:"Failed fixture channel", attempts:1, next_attempt_at:null,
    sent_at:null, failure_code:null, state:"FAILED" as const};
  const retrying = {...row, channel_id:102, channel_title:"Pending fixture channel", state:"RETRYING" as const};
  h.pub = {schema_version:"fixture", public_ref:ref, publication:{state:"FAILED", delivery_count:2,
    delivered_count:0, retrying_count:1, failed_count:1, channels:[row,retrying]}};
  const view = render(<AnalystWorkspace/>);
  expect(h.pubInput).toEqual({publicRef:ref});
  for (const state of ["QUEUED", "PUBLISHING", "RETRYING"] as const) {
    const publication = {...h.pub.publication, channels:[row,{...retrying,state}]};
    expect(h.pubPolicy?.({state:{data:{...h.pub,publication}}})).toBe(5000);
  }
  expect(screen.getByText("Pending fixture channel")).toBeTruthy();
  const terminal = {...h.pub.publication, delivered_count:1, retrying_count:0, channels:[row,{...retrying,state:"DELIVERED" as const}]};
  expect(h.pubPolicy?.({state:{data:{...h.pub,publication:terminal}}})).toBe(false);
  expect(h.pubPolicy?.({state:{data:{...h.pub,public_ref:"REC-OTHER"}}})).toBe(false);
  h.pub = {...h.pub,public_ref:"REC-OTHER"};
  view.rerender(<AnalystWorkspace/>);
  expect(screen.queryByText("Pending fixture channel")).toBeNull();
  expect(screen.getByText(/تعذر تحديث حالة التسليم/)).toBeTruthy();
  expect(h.noop).not.toHaveBeenCalled();
});


it("distinguishes an unavailable channel list from an empty one and preserves the draft selection on retry", () => {
  const view = render(<AnalystWorkspace />);
  const area = within(document.getElementById("cg-publication-channels")!);
  expect((area.getByRole("checkbox", {name:"Fixture channel"}) as HTMLInputElement).checked).toBe(true);
  h.channelRead.isError = true;
  view.rerender(<AnalystWorkspace />);
  expect(area.getByRole("alert").textContent).toContain("اختيارات المسودة لم تتغير");
  expect(area.queryByRole("checkbox")).toBeNull();
  expect(area.getByRole("button", {name:"تحديد الكل"}).matches(":disabled")).toBe(true);
  fireEvent.click(area.getByRole("button", {name:"إعادة القراءة"}));
  expect(h.channelRefetch.mock.calls).toEqual([[{cancelRefetch:false}]]);
  h.channelRead.isFetching = true;
  view.rerender(<AnalystWorkspace />);
  expect(area.getByRole("status").textContent).toContain("جارٍ تحميل قنوات النشر");
  expect(area.queryByRole("button", {name:"إعادة القراءة"})).toBeNull();
  h.channelRead = {isError:false,isLoading:false,isFetching:false};
  view.rerender(<AnalystWorkspace />);
  expect((area.getByRole("checkbox", {name:"Fixture channel"}) as HTMLInputElement).checked).toBe(true);
  h.channels = [];
  view.rerender(<AnalystWorkspace />);
  expect(area.getByText("لا توجد قنوات نشر متاحة لهذا الحساب.")).toBeTruthy();
  expect(area.queryByRole("alert")).toBeNull();
  expect(h.noop).not.toHaveBeenCalled();
});

it("blocks a stale selected channel after a successful refresh and only removes it on explicit request", () => {
  h.channels = [{id:101,title:"Fixture channel"},{id:102,title:"Still available"}];
  const view = openMarket();
  fireEvent.click(screen.getByRole("checkbox", {name:"Still available"}));
  const review = screen.getByRole("button", {name:"معاينة آمنة"});
  fireEvent.click(review);
  expect(h.noop.mock.lastCall?.[0]).toMatchObject({channelIds:[101,102]});
  expect(screen.getByRole("button", {name:"تأكيد وإنشاء"}).matches(":disabled")).toBe(false);
  h.noop.mockClear();

  h.channels = [{id:102,title:"Still available"}];
  view.rerender(<AnalystWorkspace/>);
  const confirm = screen.getByRole("button", {name:"تأكيد وإنشاء"});
  expect(confirm.matches(":disabled")).toBe(true);
  expect(review.matches(":disabled")).toBe(true);
  fireEvent.click(confirm);
  fireEvent.click(review);
  expect(h.noop).not.toHaveBeenCalled();
  const publish = within(document.getElementById("cg-publication-channels")!);
  expect(publish.getByText(/بعض القنوات المختارة لم تعد متاحة/)).toBeTruthy();
  expect((publish.getByRole("checkbox", {name:"Still available"}) as HTMLInputElement).checked).toBe(true);

  fireEvent.click(publish.getByRole("button", {name:"استبعاد القنوات غير المتاحة"}));
  expect(publish.queryByText(/بعض القنوات المختارة لم تعد متاحة/)).toBeNull();
  expect(screen.queryByRole("heading", {name:"مراجعة التوصية قبل النشر"})).toBeNull();
  expect(confirm.matches(":disabled")).toBe(true);
  expect(h.noop).not.toHaveBeenCalled();
  fireEvent.click(review);
  expect(h.noop.mock.lastCall?.[0]).toMatchObject({channelIds:[102]});
  expect(h.noop).toHaveBeenCalledTimes(1);
  expect(confirm.matches(":disabled")).toBe(false);
});


it.each(["UNSUPPORTED_VENUE_SYMBOL", "VENUE_SYMBOL_CATALOG_UNAVAILABLE"])("keeps LIMIT confirmation off on a Core catalog refusal %s, not quote absence alone", reason => {
  h.quote = undefined;
  h.previewError = {message: "Private upstream reason", data:{analystPreviewReason:reason}};
  const view = render(<AnalystWorkspace/>);
  fireEvent.click(screen.getByRole("radio", {name:"LIMIT"}));
  fireEvent.change(screen.getByRole("textbox", {name:"سعر الدخول"}), {target:{value:"100"}});
  fireEvent.change(screen.getByRole("textbox", {name:"وقف الخسارة"}), {target:{value:"90"}});
  fireEvent.change(screen.getByPlaceholderText("هدف 1"), {target:{value:"110"}});
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  expect(screen.getByText(/التأكيد معطّل/)).toBeTruthy();
  expect(screen.queryByText("Private upstream reason")).toBeNull();
  expect(screen.getByRole("button", {name:"تأكيد وإنشاء"}).matches(":disabled")).toBe(true);
  expect(h.noop).toHaveBeenCalledTimes(1);
  h.previewError = undefined;
  h.preview = {order_type:"LIMIT", entry:"100", initial_lifecycle_status:"PENDING", preview_expires_at:new Date(start+60_000).toISOString()};
  view.rerender(<AnalystWorkspace/>);
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  expect(screen.getByRole("button", {name:"تأكيد وإنشاء"}).matches(":disabled")).toBe(false);
  expect(h.noop).toHaveBeenCalledTimes(2); // both preview requests, never a confirm
});


it("shows the whole signed review, in Arabic, without guessing risk or targets", () => {
  const notes = "السطر الأول من الملاحظات\nالسطر الثاني؛ يجب عرضه كاملاً. ".repeat(16);
  h.preview = { order_type:"LIMIT", entry:"100", preview_expires_at:new Date(start + 60_000).toISOString(),
    targets:[{price:"110.00",close_percent:35.5},{price:"126.75",close_percent:64.5}], notes,
    publication:{eligible_channel_count:1,channels:[{id:101,title:"قناة العقد الموقّع"}]} };
  render(<AnalystWorkspace/>);
  fireEvent.click(screen.getByRole("radio", {name:"LIMIT"}));
  fireEvent.change(screen.getByRole("textbox", {name:"سعر الدخول"}), {target:{value:"100"}});
  fireEvent.change(screen.getByRole("textbox", {name:"وقف الخسارة"}), {target:{value:"90"}});
  fireEvent.change(screen.getByPlaceholderText("هدف 1"), {target:{value:"110"}});
  fireEvent.click(screen.getByRole("button", {name:"إضافة هدف"}));
  fireEvent.change(screen.getByPlaceholderText("هدف 2"), {target:{value:"126.75"}});
  fireEvent.change(screen.getAllByPlaceholderText("نسبة %")[0], {target:{value:"35.5"}});
  fireEvent.change(screen.getAllByPlaceholderText("نسبة %")[1], {target:{value:"64.5"}});
  fireEvent.change(screen.getByLabelText("ملاحظة اختيارية"), {target:{value:notes}});
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  const review = within(screen.getByRole("region", {name:"تفاصيل المعاينة"}));
  const targets = review.getByRole("list", {name:"الأهداف بترتيب المعاينة"});
  expect(within(targets).getAllByRole("listitem").map(item => item.textContent)).toEqual([
    "هدف 1السعر: 110.00الحصة: 35.5%", "هدف 2السعر: 126.75الحصة: 64.5%",
  ]);
  expect(review.getByRole("heading", {name:"الملاحظات"}).nextElementSibling?.textContent).toBe(notes);
  expect(review.getByText("قناة العقد الموقّع")).toBeTruthy();
  expect(review.getByRole("heading", {name:"المخاطرة والعائد"}).nextElementSibling?.textContent).toContain("النسبة: غير متاح في المعاينة");
  expect(review.queryByText(/نطاق القبول/)).toBeNull();
  expect(review.getByRole("button", {name:"تأكيد وإنشاء"}).hasAttribute("disabled")).toBe(false);
  expect(h.noop).toHaveBeenCalledTimes(1);
  fireEvent.click(review.getByRole("button", {name:"تعديل الشروط"}));
  expect(document.activeElement).toBe(screen.getByRole("heading", {name:"الأصل وMarket"}));
  expect(h.noop).toHaveBeenCalledTimes(1);
});

it("shows only the MARKET ratio returned by Core, with its basis and band", () => {
  h.preview = {worst_case_reward_risk_ratio:"1.73"};
  openMarket();
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  const review = within(screen.getByRole("region", {name:"تفاصيل المعاينة"}));
  expect(review.getByText("1.73")).toBeTruthy();
  expect(review.getByText(/عند أسوأ دخول مقبول/)).toBeTruthy();
  expect(review.getByText("103.896")).toBeTruthy();
  expect(review.getByText("104.104")).toBeTruthy();
  expect(review.getByText(/لا قيم منفصلة للمخاطرة والعائد/)).toBeTruthy();
});

it.each([
  ["الحصة", {targets:[{price:"110"}]}, /الهدف 1 أو حصته/],
  ["القناة", {publication:{eligible_channel_count:1}}, /القنوات المختارة/],
  ["الملاحظات", {notes:undefined}, /الملاحظات/],
  ["وقت لقطة السوق", {market_review_observed_at:undefined}, /وقت لقطة السوق/],
] as const)("shows an explicit warning before confirm when the response omits %s", (_field, override, name) => {
  h.preview = override;
  openMarket();
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  const review = within(screen.getByRole("region", {name:"تفاصيل المعاينة"}));
  const warning = review.getByRole("status");
  const confirm = review.getByRole("button", {name:"تأكيد وإنشاء"}) as HTMLButtonElement;
  expect(warning.textContent).toMatch(name);
  expect(warning.compareDocumentPosition(confirm) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(confirm.disabled).toBe(true);
  fireEvent.click(confirm);
  expect(h.noop).toHaveBeenCalledTimes(1);
});

it("refuses publication with no channel, even after getting a signed preview", () => {
  h.channels = [];
  openMarket();
  expect(screen.getByText(/رفض النشر: اختر قناة واحدة/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  const review = within(screen.getByRole("region", {name:"تفاصيل المعاينة"}));
  expect(review.getByRole("status").textContent).toMatch(/رفض النشر: لم يتم اختيار أي قنوات/);
  const confirm = review.getByRole("button", {name:"تأكيد وإنشاء"}) as HTMLButtonElement;
  expect(confirm.disabled).toBe(true);
  fireEvent.click(confirm);
  expect(h.noop).toHaveBeenCalledTimes(1);
});

it("calculator is a side link, not a section inside pure creation", () => {
  openMarket();
  const link = screen.getByRole("link", { name: "حاسبة المخاطر" });
  expect(link.getAttribute("href")).toBe("/risk-studio");
  expect(screen.queryByText("حاسبة حجم الصفقة بالمخاطرة")).toBeNull();
  expect(h.noop).not.toHaveBeenCalled();
});

it("copies draft exit terms only on request, rejects invalid terms in Arabic, and never requests Core", () => {
  openMarket();
  const summary = screen.getByText("سيناريوهات الخروج قبل النشر");
  fireEvent.click(summary);
  const panel = within(summary.closest("details")!);
  const copy = panel.getByRole("button", {name:"انسخ أسعار وحصص المسودة للعرض"});
  expect(panel.queryByRole("rowheader", {name:"الهدف 1"})).toBeNull();
  const target = screen.getByPlaceholderText<HTMLInputElement>("هدف 1");
  fireEvent.change(target, {target:{value:"100"}});
  fireEvent.click(copy);
  expect(panel.getByRole("alert").textContent).toMatch(/رفض النسخ: هدف 1/);
  fireEvent.change(target, {target:{value:"110"}});
  fireEvent.click(copy);
  const row = panel.getByRole("rowheader", {name:"الهدف 1"}).closest("tr")!;
  expect(within(row).getByText("110")).toBeTruthy();
  expect(within(row).getByText("100%")).toBeTruthy();
  expect(within(row).getAllByText("غير متاح")).toHaveLength(2);
  expect(target.value).toBe("110");
  fireEvent.change(target, {target:{value:"115"}});
  expect(panel.queryByText("110")).toBeNull();
  expect(h.noop).not.toHaveBeenCalled();
});

it("presents unmodified exit metrics from the signed MARKET chart only while current", () => {
  h.preview = {worst_case_reward_risk_ratio:"1.73", chart:{levels:[
    {kind:"entry",number:null,price:"104",share_pct:null,distance_pct:"0",reward_risk:null},
    {kind:"stop",number:null,price:"90",share_pct:null,distance_pct:"-13.461538",reward_risk:null},
    {kind:"target",number:1,price:"110",share_pct:"100",distance_pct:"5.769231",reward_risk:"0.4286"},
  ],events:[]}};
  openMarket();
  const summary = within(screen.getByRole("region", {name:"ملخص مباشر"}));
  expect(summary.queryByText("غير متاح")).toBeNull(); // no permanent unavailable slots (E-4)
  fireEvent.click(screen.getByRole("button", {name:"معاينة آمنة"}));
  expect(summary.queryByText("غير متاح")).toBeNull();
  expect(summary.getByText("1.73R")).toBeTruthy();
  expect(summary.getByText("-13.461538%")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", {name:"عرض سيناريوهات الخروج"}));
  const panel = within(screen.getByText("سيناريوهات الخروج قبل النشر").closest("details")!);
  expect(panel.getByText("0.4286R")).toBeTruthy();
  expect(panel.getByText("5.769231%")).toBeTruthy();
  const stop = panel.getByRole("rowheader", {name:"الوقف"}).closest("tr")!;
  expect(within(stop).getByText("-13.461538%")).toBeTruthy();
  expect(within(stop).getAllByText("غير متاح")).toHaveLength(2);
  expect(screen.getByRole<HTMLButtonElement>("button",{name:"تأكيد وإنشاء"}).disabled).toBe(false);
  expect(h.noop).toHaveBeenCalledTimes(1);
  act(() => { vi.advanceTimersByTime(10_000); });
  expect(panel.queryByText("0.4286R")).toBeNull();
  expect(summary.queryByText("غير متاح")).toBeNull(); // no permanent unavailable slots (E-4)
  expect(panel.getByRole("status").textContent).toMatch(/غير متاح/);
  expect(h.noop).toHaveBeenCalledTimes(1);
});

it("places one numbered row per target, focuses newly added price, and edits price, percent and R in the same row", () => {
  render(<AnalystWorkspace/>);
  fireEvent.click(screen.getByRole("radio", {name:"LIMIT"}));
  fireEvent.change(screen.getByRole("textbox", {name:"سعر الدخول"}), {target:{value:"100"}});
  const stop = screen.getByRole<HTMLInputElement>("textbox", {name:"وقف الخسارة"});
  fireEvent.change(screen.getByRole("textbox", {name:"نسبة الوقف (%)"}), {target:{value:"10"}});
  expect(stop.value).toBe("90");
  const table = within(screen.getByRole("region", {name:"Targets وتوزيع الخروج"})).getByRole("table");
  const row = within(table).getAllByRole("row")[1];
  const input = within(row).getByRole<HTMLInputElement>("textbox", {name:"سعر الهدف 1"});
  fireEvent.change(within(row).getByRole("textbox", {name:"مضاعف المخاطرة للهدف 1"}), {target:{value:"2"}});
  expect(input.value).toBe("120");
  fireEvent.click(screen.getByRole("button", {name:"إضافة هدف"}));
  const next = screen.getByRole<HTMLInputElement>("textbox", {name:"سعر الهدف 2"});
  expect(document.activeElement).toBe(next);
  expect(within(table).getAllByRole("rowheader").map(th=>th.textContent)).toEqual(["1","2"]);
  fireEvent.change(screen.getByRole("textbox", {name:"نسبة الهدف 2"}), {target:{value:"15"}});
  fireEvent.click(screen.getByRole("radio", {name:"SHORT"}));
  expect(stop.value).toBe("110");
  expect(input.value).toBe("120");
  expect(next.value).toBe("85");
  expect(within(row).queryByRole("button", {name:/تطبيق/})).toBeNull();
});

it("leaves an explicit stop and target price unchanged, and preserves a valid relative MARKET price through venue refresh", () => {
  const view = openMarket();
  const stop = screen.getByRole<HTMLInputElement>("textbox", {name:"وقف الخسارة"});
  const target = screen.getByRole<HTMLInputElement>("textbox", {name:"سعر الهدف 1"});
  fireEvent.change(screen.getByRole("textbox", {name:"نسبة الهدف 1"}), {target:{value:"10"}});
  expect(target.value).toBe("114.4");
  h.quote = {...h.quote,price:105,price_exact:"105"};
  view.rerender(<AnalystWorkspace/>);
  expect(target.value).toBe("114.4");
  fireEvent.change(target, {target:{value:"115"}});
  fireEvent.click(screen.getByRole("radio", {name:"SHORT"}));
  expect(target.value).toBe("115");
  expect(stop.value).toBe("90");
});

function openZone(side: "LONG" | "SHORT") {
  render(<AnalystWorkspace/>);
  fireEvent.click(screen.getByRole("radio", {name:"LIMIT"}));
  if (side === "SHORT") fireEvent.click(screen.getByRole("radio", {name:"SHORT"}));
  fireEvent.click(screen.getByRole("radio", {name:"منطقة دخول"}));
  fireEvent.change(screen.getByPlaceholderText("مثال 77K أو ٧٧٠٠٠"), {target:{value: side === "LONG" ? "48500" : "48000"}});
  fireEvent.change(screen.getByRole("textbox", {name:"الحد الثاني لمنطقة الدخول"}), {target:{value: side === "LONG" ? "48000" : "48500"}});
  fireEvent.change(screen.getByPlaceholderText("هدف 1"), {target:{value: side === "LONG" ? "49500" : "47000"}});
}

it("zone LONG stop percent is computed from the far (lower) edge and preview works", () => {
  openZone("LONG");
  fireEvent.change(screen.getByRole("textbox", {name:"نسبة الوقف (%)"}), {target:{value:"1"}});
  expect(screen.getByRole<HTMLInputElement>("textbox", {name:"وقف الخسارة"}).value).toBe("47520");
  expect(screen.getByRole<HTMLButtonElement>("button", {name:"معاينة آمنة"}).disabled).toBe(false);
});

it("zone SHORT stop percent is computed from the far (upper) edge and preview works", () => {
  openZone("SHORT");
  fireEvent.change(screen.getByRole("textbox", {name:"نسبة الوقف (%)"}), {target:{value:"1"}});
  expect(screen.getByRole<HTMLInputElement>("textbox", {name:"وقف الخسارة"}).value).toBe("48985");
  expect(screen.getByRole<HTMLButtonElement>("button", {name:"معاينة آمنة"}).disabled).toBe(false);
});

it("zone preview works with the reported valid typed stop 47000", () => {
  openZone("LONG");
  fireEvent.change(screen.getByRole("textbox", {name:"وقف الخسارة"}), {target:{value:"47000"}});
  expect(screen.getByRole<HTMLButtonElement>("button", {name:"معاينة آمنة"}).disabled).toBe(false);
});

it("a typed stop inside the zone is refused with a named reason, never a silent disabled preview", () => {
  openZone("LONG");
  fireEvent.change(screen.getByRole("textbox", {name:"وقف الخسارة"}), {target:{value:"48200"}});
  expect(screen.getByRole<HTMLButtonElement>("button", {name:"معاينة آمنة"}).disabled).toBe(true);
  expect(document.body.textContent).toContain("داخل منطقة الدخول");
});

it("zone preview works when the target is entered by percent", () => {
  openZone("LONG");
  fireEvent.change(screen.getByRole("textbox", {name:"وقف الخسارة"}), {target:{value:"47000"}});
  fireEvent.change(screen.getByPlaceholderText("هدف 1"), {target:{value:""}});
  fireEvent.change(screen.getByRole("textbox", {name:"نسبة الهدف 1"}), {target:{value:"2"}});
  expect(screen.getByRole<HTMLButtonElement>("button", {name:"معاينة آمنة"}).disabled).toBe(false);
});

it("editing the far zone edge rebases the stop percent price", () => {
  openZone("LONG");
  fireEvent.change(screen.getByRole("textbox", {name:"نسبة الوقف (%)"}), {target:{value:"1"}});
  expect(screen.getByRole<HTMLInputElement>("textbox", {name:"وقف الخسارة"}).value).toBe("47520");
  fireEvent.change(screen.getByRole("textbox", {name:"الحد الثاني لمنطقة الدخول"}), {target:{value:"47000"}});
  expect(screen.getByRole<HTMLInputElement>("textbox", {name:"وقف الخسارة"}).value).toBe("46530");
});

it("leaving LIMIT zone for MARKET or STOP_MARKET drops the far-edge stop label", () => {
  openZone("LONG");
  // LIMIT + zone: the far-edge basis label is truthful and stays.
  expect(screen.getByText("المسافة من الحافة البعيدة %")).toBeTruthy();
  // MARKET computes the stop percent from the live price, never the zone.
  fireEvent.click(screen.getByRole("radio", {name:"MARKET"}));
  expect(screen.queryByText("المسافة من الحافة البعيدة %")).toBeNull();
  expect(screen.getByText("المسافة من الدخول %")).toBeTruthy();
  expect(document.body.textContent).not.toContain("الحافة البعيدة");
  // STOP_MARKET computes it from the trigger price, never the zone.
  fireEvent.click(screen.getByRole("radio", {name:"STOP_MARKET"}));
  expect(screen.queryByText("المسافة من الحافة البعيدة %")).toBeNull();
  expect(screen.getByText("المسافة من الدخول %")).toBeTruthy();
  expect(document.body.textContent).not.toContain("الحافة البعيدة");
  // Returning to LIMIT restores the retained zone and its truthful label.
  fireEvent.click(screen.getByRole("radio", {name:"LIMIT"}));
  expect(screen.getByText("المسافة من الحافة البعيدة %")).toBeTruthy();
});
