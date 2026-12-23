import React from "react";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

let snapshot: Record<string, unknown>;
let planner: Record<string, unknown>;
const mutate = vi.fn();
vi.mock("@/components/DashboardLayout", () => ({ default: ({children}: {children: React.ReactNode}) => <main>{children}</main> }));
vi.mock("@/lib/trpc", () => ({ trpc: { capitalguard: {
  core: { traderSnapshot: { useQuery: () => snapshot } },
  riskPlan: { useMutation: () => ({ mutate, variables:mutate.mock.lastCall?.[0], ...planner }) },
} } }));
import RiskStudio from "./RiskStudio";
const valid = {valid:true, riskAmount:100, quantity:0.2, notional:14000, marginRequired:14000};
const position = {id:1, asset:"BTCUSDT", entry:70000, open_size_percent:25, side:"LONG", market:"Spot", status:"ACTIVE", live_price:null, pnl_live_pct:0};
const portfolio = (positions: object[]) => ({ok:true, portfolio:{positions}});
const positionsRegion = () => within(screen.getByRole("region", {name:/مراكزك المفتوحة/}));
const planRegion = () => within(screen.getByRole("region", {name:/خطة حجم المركز/}));

const fillExample = () => {
  fireEvent.change(screen.getByLabelText("رأس المال"), {target:{value:"10000"}});
  fireEvent.change(screen.getByLabelText(/نسبة المخاطرة/), {target:{value:"1"}});
  fireEvent.change(screen.getByLabelText("Entry"), {target:{value:"70000"}});
  fireEvent.change(screen.getByLabelText("Stop Loss"), {target:{value:"69500"}});
  fireEvent.change(screen.getByLabelText("Leverage"), {target:{value:"1"}});
};
describe("Risk Studio display semantics", () => {
  afterEach(() => { cleanup(); vi.useRealTimers(); });
  beforeEach(() => { mutate.mockClear(); planner = {}; snapshot = {data:portfolio([])}; });

  it("does not show cash totals or cached positions during loading, failure or a confirmed empty read", () => {
    snapshot = {isLoading:true};
    const view = render(<RiskStudio/>);
    expect(positionsRegion().getByRole("status").textContent).toMatch(/جارٍ تحميل مراكزك/);
    expect(positionsRegion().queryByText(/USDT/)).toBeNull();
    snapshot = {isError:true,data:portfolio([position])}; view.rerender(<RiskStudio/>);
    expect(positionsRegion().getByRole("alert").textContent).toMatch(/تعذر تحميل مراكزك/);
    expect(positionsRegion().queryByText(/BTCUSDT|USDT/)).toBeNull();
    snapshot = {data:portfolio([])}; view.rerender(<RiskStudio/>);
    expect(positionsRegion().getByRole("status").textContent).toMatch(/لا مراكز مفتوحة/);
    expect(positionsRegion().queryByText(/USDT/)).toBeNull();
  });

  it.each([false,true])("withholds unconfirmed position state without disturbing the manual plan (retained rows: %s)", (hadRows) => {
    const prior = portfolio(hadRows ? [position] : []);
    snapshot = {fetchStatus:"idle",data:prior};
    const view = render(<RiskStudio/>);
    fireEvent.click(screen.getByRole("button",{name:"احسب الخطة"}));
    planner = {data:valid};view.rerender(<RiskStudio/>);
    expect(planRegion().getByText("100 USDT")).toBeTruthy();
    snapshot = {fetchStatus:"paused",data:prior};view.rerender(<RiskStudio/>);
    expect(positionsRegion().queryByText("BTCUSDT")).toBeNull();
    expect(positionsRegion().queryByText(/لا مراكز مفتوحة/)).toBeNull();
    expect(positionsRegion().getByRole("status").textContent).toContain("قراءة المراكز متوقفة مؤقتاً");
    expect(planRegion().getByText("100 USDT")).toBeTruthy();
    snapshot = {fetchStatus:"fetching",isFetching:true,data:prior};view.rerender(<RiskStudio/>);
    expect(positionsRegion().getByRole("status").textContent).toContain("جارٍ تحميل مراكزك");
    expect(positionsRegion().queryByText("BTCUSDT")).toBeNull();
    snapshot = {fetchStatus:"idle",data:portfolio([{...position,id:2,asset:"ETHUSDT",open_size_percent:50}])};view.rerender(<RiskStudio/>);
    expect(positionsRegion().getByText("ETHUSDT")).toBeTruthy();
    expect(positionsRegion().getByText("50%")).toBeTruthy();
    expect(planRegion().getByText("100 USDT")).toBeTruthy();
    expect(mutate).toHaveBeenCalledTimes(1);
  });

  it("uses only the returned per-position remainder and never treats an unstamped price as live", () => {
    snapshot = {data:portfolio([position,
      {...position,id:2,asset:"ETHUSDT",open_size_percent:undefined,live_price:2000},
      {...position,id:3,asset:"SOLUSDT",open_size_percent:0,live_price:0},
    ])};
    render(<RiskStudio/>);
    const [btc, eth, sol] = positionsRegion().getAllByRole("article").map(card => within(card));
    expect(btc.getByText("25%")).toBeTruthy();
    expect(btc.getAllByText("غير متاح")).toHaveLength(2);
    expect(btc.queryByText("0.00%")).toBeNull();
    expect(eth.getAllByText("غير متاح")).toHaveLength(2);
    expect(eth.getByText("غير متاح (حداثة السعر غير مؤكدة)")).toBeTruthy();
    expect(eth.queryByText("0.00%")).toBeNull();
    expect(eth.queryByText("100%")).toBeNull();
    expect(sol.getByText("0%")).toBeTruthy();
    expect(sol.getAllByText("غير متاح")).toHaveLength(2);
    expect(positionsRegion().queryByText(/17,500|70,000| USDT|إجمالي/)).toBeNull();
  });

  it("localizes display labels without sending localized values to the calculator or exposing unknown codes", () => {
    snapshot = {data:portfolio([
      {...position,protection:{mode:"TRAILING",active:true}},
      {...position,id:2,asset:"ETHUSDT",market:"Futures",side:"SHORT",protection:{mode:"BREAK_EVEN",active:true}},
      {...position,id:3,asset:"SOLUSDT",market:"UNKNOWN_MARKET",side:"UNKNOWN_SIDE",protection:{mode:"UNKNOWN_MODE",active:true}},
    ])};
    render(<RiskStudio/>);
    const cards = positionsRegion();
    expect(screen.getByText("تخطيط المخاطر")).toBeTruthy();
    expect(screen.getByText("حساب افتراضي")).toBeTruthy();
    expect(screen.getByRole("combobox", {name:"الاتجاه"}).textContent).toBe("LONG");
    expect(screen.getByLabelText("نسبة المخاطرة (%) عند عدم تحديد مبلغ")).toBeTruthy();
    expect(cards.getByText("LONG · Spot")).toBeTruthy();
    expect(cards.getByText("SHORT · Futures")).toBeTruthy();
    expect(cards.getByText("وقف متحرك")).toBeTruthy();
    expect(cards.getByText("حماية بالتعادل")).toBeTruthy();
    expect(cards.getByText("مفعّلة، النوع غير متاح")).toBeTruthy();
    expect(cards.queryByText(/UNKNOWN_|TRAILING|BREAK_EVEN/)).toBeNull();
    expect(cards.getByText(/لا نعرض التعرّض النقدي لأن القراءة لا تتضمن كمية المركز/)).toBeTruthy();
    expect(cards.getByText(/دون وقت رصده/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", {name:"احسب الخطة"}));
    expect(mutate.mock.calls[0][0].side).toBe("long");
  });

  it("marks an aged snapshot explicitly without using its price for an automatic calculation", () => {
    vi.useFakeTimers();
    const now = new Date("2026-12-18T08:00:00Z");
    vi.setSystemTime(now);
    snapshot = {data:{...portfolio([{...position, live_price: 70123, pnl_live_pct: 1.78}]), as_of: now.toISOString()}};
    const view = render(<RiskStudio/>);
    expect(positionsRegion().getByText("غير متاح (حداثة السعر غير مؤكدة)")).toBeTruthy();
    expect(positionsRegion().queryByText(/70123|1.78%/)).toBeNull();
    act(() => vi.advanceTimersByTime(15_000));
    expect(positionsRegion().getByText("غير متاح (لقطة المراكز قديمة)")).toBeTruthy();
    expect(positionsRegion().queryByText(/70123|1.78%/)).toBeNull();
    expect(mutate).not.toHaveBeenCalled();
    snapshot = {data:{...portfolio([{...position, live_price: 70999, pnl_live_pct: 2.41}]), as_of: new Date().toISOString()}};
    view.rerender(<RiskStudio/>);
    expect(positionsRegion().getByText("غير متاح (حداثة السعر غير مؤكدة)")).toBeTruthy();
    expect(positionsRegion().queryByText(/70999|2.41%/)).toBeNull();
    fillExample();
    fireEvent.click(screen.getByRole("button", {name:"احسب الخطة"}));
    expect(mutate).toHaveBeenCalledOnce();
    expect(mutate).toHaveBeenCalledWith({capital:10000,riskPercent:1,riskAmount:undefined,entry:70000,stop:69500,side:"long",leverage:1});
  });

  it("shows a valid result only and keeps the same explicit calculate action for recovery", () => {
    const view = render(<RiskStudio/>);
    fillExample();
    fireEvent.click(screen.getByRole("button", {name:"احسب الخطة"}));
    expect(mutate).toHaveBeenCalledOnce();
    expect(mutate).toHaveBeenCalledWith({capital:10000,riskPercent:1,riskAmount:undefined,entry:70000,stop:69500,side:"long",leverage:1});
    planner = {data:valid}; view.rerender(<RiskStudio/>);
    expect(planRegion().getByText("100 USDT")).toBeTruthy();
    planner = {isPending:true,data:valid}; view.rerender(<RiskStudio/>);
    expect(planRegion().getByRole("status").textContent).toMatch(/جارٍ حساب/);
    expect(planRegion().queryByText(/USDT/)).toBeNull();
    planner = {isError:true,data:valid}; view.rerender(<RiskStudio/>);
    expect(planRegion().getByRole("alert").textContent).toMatch(/تعذر حساب خطة حجم المركز/);
    expect(planRegion().queryByText(/USDT/)).toBeNull();
    planner = {data:{valid:false, riskAmount:0, quantity:0, notional:0}}; view.rerender(<RiskStudio/>);
    expect(planRegion().getByRole("alert").textContent).toMatch(/اتجاه وقف الخسارة/);
    expect(planRegion().queryByText(/USDT/)).toBeNull();
    planner = {data:{...valid,notional:Infinity}}; view.rerender(<RiskStudio/>);
    expect(planRegion().getByRole("alert").textContent).toMatch(/تعذر حساب/);
    expect(planRegion().queryByText(/USDT/)).toBeNull();
  });

  it("hides a valid old calculation immediately after editing its inputs", () => {
    const view = render(<RiskStudio />);
    fillExample();
    fireEvent.click(screen.getByRole("button", {name:"احسب الخطة"}));
    planner = {data:valid}; view.rerender(<RiskStudio />);
    expect(planRegion().getByText("100 USDT")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Stop Loss"), {target:{value:"69000"}});
    expect(planRegion().queryByText("100 USDT")).toBeNull();
    expect(planRegion().getByRole("status").textContent).toMatch(/تغيّرت المدخلات/);
    expect(mutate).toHaveBeenCalledTimes(1);
  });

  it("withholds a late result and shows the next explicitly calculated matching inputs", () => {
    const view = render(<RiskStudio />);
    const calculate = () => screen.getByRole("button", {name:"احسب الخطة"});
    fireEvent.click(calculate());
    planner = {isPending:true}; view.rerender(<RiskStudio />);
    fireEvent.change(screen.getByLabelText("رأس المال"), {target:{value:"20000"}});
    planner = {data:valid}; view.rerender(<RiskStudio />);
    expect(planRegion().queryByText("100 USDT")).toBeNull();
    expect(planRegion().getByRole("status").textContent).toMatch(/تغيّرت المدخلات/);
    expect(mutate).toHaveBeenCalledTimes(1);
    fireEvent.click(calculate());
    planner = {data:{...valid,riskAmount:200,quantity:0.4}}; view.rerender(<RiskStudio />);
    expect(mutate.mock.lastCall?.[0]).toMatchObject({capital:20000});
    expect(planRegion().getByText("200 USDT")).toBeTruthy();
    expect(planRegion().queryByText("100 USDT")).toBeNull();
  });

});
