import React from "react";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RecommendationChart } from "./RecommendationChart";
import { exampleChartPlan, exampleMarket, unavailableMarket } from "./__fixtures__/recommendation-chart";

const trpcMock = vi.hoisted(() => ({ useQuery: vi.fn(), refetch: vi.fn() }));
vi.mock("@/lib/trpc", () => ({trpc: {capitalguard: {recommendationChartMarket: {useQuery: trpcMock.useQuery}}}}));
vi.mock("./RecommendationCandles", () => ({default: ({freshQuotePrice}: {freshQuotePrice: string | null}) =>
  <div data-testid="plot">{freshQuotePrice ?? "no-current-price-line"}</div>}));

const snapshot = (data = exampleMarket) => ({ data, dataUpdatedAt: Date.now(), isError: false, refetch: trpcMock.refetch });
const element = <RecommendationChart asset="BTCUSDT" market="Futures" plan={exampleChartPlan}/>;

describe("Core recommendation chart", () => {
  beforeEach(() => { vi.useFakeTimers(); vi.setSystemTime(new Date(exampleMarket.as_of)); trpcMock.useQuery.mockReset(); });
  afterEach(() => { cleanup(); vi.useRealTimers(); });

  it("renders Core numbers and declared source/time, then expires the price without a new request", async () => {
    trpcMock.useQuery.mockReturnValue(snapshot());
    render(element);
    expect(screen.getByText("Example venue candles")).toBeTruthy();
    expect(screen.getByText("Example venue trade feed")).toBeTruthy();
    expect(screen.getByText(/سعر السوق الحالي/).textContent).toContain("109.8");
    expect(screen.getByText("Example venue trade feed").parentElement?.querySelector("time")?.dateTime).toBe("2026-12-18T12:10:04Z");
    const target = screen.getByText("الهدف 1").closest("li")!;
    for (const value of ["110", "60%", "10%", "2×"]) expect(within(target).getByText(value)).toBeTruthy();
    expect(screen.getByText("تفعيل الصفقة")).toBeTruthy();
    expect(screen.queryByText(/تحقق الهدف/)).toBeNull();
    await act(async () => { vi.advanceTimersByTime(9_020); });
    expect(screen.getByText(/آخر سعر مُلاحظ؛ غير حديث/).textContent).toContain("109.8");
    expect(trpcMock.refetch).not.toHaveBeenCalled();
  });

  it("draws the recorded levels with no time axis and never invents a quote when Core has no market data", async () => {
    trpcMock.useQuery.mockReturnValue(snapshot(unavailableMarket));
    render(element);
    expect(screen.getByText(/لا تتوفر شموع من Core/)).toBeTruthy();
    expect(screen.getByText(/سعر السوق الحالي غير متاح/)).toBeTruthy();
    expect(screen.getByText("60%")).toBeTruthy();
    expect(screen.getByText("تفعيل الصفقة")).toBeTruthy();
    await act(async () => {});
    expect(screen.getByTestId("plot").textContent).toBe("no-current-price-line");
    fireEvent.click(screen.getByRole("button", {name: "تحديث بيانات الرسم"}));
    expect(trpcMock.refetch).toHaveBeenCalledWith({cancelRefetch: false});
  });

  it("shows a recorded trade state and separates a missing return from a recorded remaining share", () => {
    trpcMock.useQuery.mockReturnValue(snapshot(unavailableMarket));
    render(<RecommendationChart asset="BTCUSDT" market="Futures" plan={exampleChartPlan} allowMarket={false}
      trade={{stateLabel: "صفقة مغلقة", remainingLabel: "0%", protectionLabel: "غير متاحة",
        timeline: [], source: {label:"سجل مباشر", ref:""}}} />);
    expect(screen.getByText("صفقة مغلقة")).toBeTruthy();
    expect(screen.getByText("الحجم المتبقي").nextSibling?.textContent).toBe("0%");
    expect(screen.getByRole("region", {name: "أساس النتيجة"}).textContent).toContain("العائد الجزئي أو الكلي");
    expect(screen.queryByRole("region", {name: "الأحداث المسجلة في الرسم"})).toBeNull();
    expect(trpcMock.useQuery.mock.calls[0][1].enabled).toBe(false);
  });

  it("puts the recorded total, a clearly scoped partial, and a proved target share beside the unmodified chart", () => {
    trpcMock.useQuery.mockReturnValue(snapshot(unavailableMarket));
    const recorded = {closed:{value:"0.0000",basis:"WEIGHTED_EXITS",coverage:"WEIGHTED_COMPLETE" as const,reason:null},
      partial_exit:{share_pct:"22",value:"15",time:"2026-12-18T12:00:00Z"},
      target_exits:[{target_number:1,share_pct:"42",time:"2026-12-18T12:00:00Z"}]};
    render(<RecommendationChart asset="BTCUSDT" market="Futures" plan={exampleChartPlan} allowMarket={false}
      trade={{stateLabel: "صفقة مغلقة", remainingLabel: "0%", protectionLabel: "غير متاحة", timeline: [],
        source: {label:"سجل مباشر", ref:""}, recordedResult:recorded}} />);
    const panel=within(screen.getByRole("region",{name:"أساس النتيجة"}));
    expect(panel.getByText("0.0000%")).toBeTruthy();
    expect(panel.getByText(/خروجات موزونة/)).toBeTruthy();
    expect(panel.getByText("22%")).toBeTruthy();
    expect(panel.getByText("15%")).toBeTruthy();
    expect(panel.getByText(/ليس عائدًا جزئيًا متراكمًا/)).toBeTruthy();
    expect(panel.getByText("42%")).toBeTruthy();
    expect(panel.queryByText("60%")).toBeNull();
  });

  it.each([["LAST_EXIT_ONLY", "LEGACY_LAST_EXIT"], ["EXITS_INCOMPLETE", "EXITS_INCOMPLETE"], ["UNCONFIRMED", "FUTURE_BASIS"]] as const)(
    "does not upgrade %s to whole-trade return or fabricate a target share", (coverage,basis) => {
      trpcMock.useQuery.mockReturnValue(snapshot(unavailableMarket));
      render(<RecommendationChart asset="BTCUSDT" market="Futures" plan={exampleChartPlan} allowMarket={false}
        trade={{stateLabel:"صفقة مغلقة",remainingLabel:"0%",protectionLabel:"غير متاحة",timeline:[],source:{label:"مباشر",ref:""},
          recordedResult:{closed:{value:"2.5",coverage,basis,reason:null}, partial_exit:null,target_exits:[]}}} />);
      const panel=within(screen.getByRole("region",{name:"أساس النتيجة"}));
      expect(panel.getByText("2.5%")).toBeTruthy();
      expect(panel.getByText(/العائد الكلي غير مثبت/)).toBeTruthy();
      expect(panel.getByText(/الحصص المنجزة غير متاحة/)).toBeTruthy();
      expect(panel.queryByText(basis)).toBeNull();
    });

  it("does not show a plot when no levels or market prices were recorded", () => {
    trpcMock.useQuery.mockReturnValue(snapshot(unavailableMarket));
    render(<RecommendationChart asset="BTCUSDT" market="Futures" plan={{levels: [], events: []}}/>);
    expect(screen.getByText(/لا تتوفر شموع أو مستويات سعر قابلة للرسم/)).toBeTruthy();
    expect(screen.queryByTestId("plot")).toBeNull();
  });

  it("refuses an asset/venue mismatch and marks any retained quote non-current on a network failure", () => {
    const state = snapshot();
    trpcMock.useQuery.mockReturnValue({...state, isError: true, data: {...state.data, asset: "ETHUSDT"}});
    const {rerender} = render(element);
    expect(screen.queryByText("109.8")).toBeNull();
    trpcMock.useQuery.mockReturnValue({...state, isError: true});
    rerender(<RecommendationChart asset="BTCUSDT" market="Futures" plan={exampleChartPlan}/>);
    expect(screen.getByText(/تعذّر تحديث بيانات السوق/)).toBeTruthy();
    expect(screen.getByText(/آخر سعر مُلاحظ؛ غير حديث/)).toBeTruthy();
  });
});
