import React from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({
  quote: undefined as undefined | Record<string, unknown>, updated: 0, options: {} as Record<string, any>,
  refresh: vi.fn(), noop: vi.fn(),
}));
vi.mock("@/components/DashboardLayout", () => ({default: ({children}: {children: React.ReactNode}) => <div>{children}</div>}));
vi.mock("@/lib/trpc", () => ({trpc: {
  auth: {me: {useQuery: () => ({data: {openId:"fixture-analyst"}})}},
  capitalguard: {
    core: {price: {useQuery: (_input: unknown, options: Record<string, any>) => {
      h.options = options;
      return {data:h.quote, dataUpdatedAt:h.updated, refetch:h.refresh, isLoading:false};
    }}},
    analyst: {
      dashboard:{useQuery: () => ({})}, assets:{useQuery: () => ({})}, publicationChannels:{useQuery: () => ({})},
      recommendationAttempt:{useQuery: () => ({})}, recommendationPublication:{useQuery: () => ({})},
      previewRecommendation:{useMutation: ({onSuccess}: {onSuccess:(result:unknown,input:unknown)=>void}) => ({mutate:(input:unknown) => {
        h.noop(input);
        onSuccess({preview_token:"fixture-preview",asset:"BTCUSDT",market:"Futures",side:"LONG",order_type:"MARKET",
          entry:"104",stop_loss:"90",targets:[{price:"110",close_percent:100}],publication:{eligible_channel_count:0}},input);
      }})},
      confirmRecommendation:{useMutation: () => ({mutate:h.noop})},
    },
  },
}}));
import AnalystWorkspace from "./AnalystWorkspace";

const start = Date.parse("2026-12-17T11:00:00Z");
function quote(stamp: number, fetched: number, remaining: number) {
  h.quote = {symbol:"BTCUSDT",market:"Futures",source:"venue_only",status:"available",clock_basis:"venue",
    price:104,price_exact:"104",observed_at:new Date(stamp).toISOString(),remaining_ms:remaining};
  h.updated=fetched;
}
function openMarket() {
  const view = render(<AnalystWorkspace/>);
  fireEvent.click(screen.getByRole("button", {name:/^Market يحتاج/}));
  fireEvent.change(screen.getByRole("textbox", {name:"وقف الخسارة"}), {target:{value:"90"}});
  fireEvent.change(screen.getByPlaceholderText("هدف 1"), {target:{value:"110"}});
  return view;
}
function delay() {
  const policy=h.options.refetchInterval;
  return typeof policy === "function" ? policy({state:{data:h.quote,dataUpdatedAt:h.updated}}) : policy;
}
beforeEach(() => {vi.stubGlobal("React", React); vi.useFakeTimers(); vi.setSystemTime(start); quote(start,start,10_000);});
afterEach(() => {cleanup(); vi.unstubAllGlobals(); vi.useRealTimers(); vi.restoreAllMocks(); h.refresh.mockClear(); h.noop.mockClear();});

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
