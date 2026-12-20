import React from "react";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import SignalDiscovery from "./SignalDiscovery";

let state: Record<string, unknown>;
let currentRole = "trader";
vi.mock("@/_core/hooks/useAuth", () => ({useAuth: () => ({user: {id: 71, role: currentRole}, loading: false, error: null})}));
const refetch = vi.fn();
const useQuery = vi.fn((_input: unknown) => ({...state,refetch}));
vi.mock("@/components/DashboardLayout", () => ({ default: ({children}: {children: React.ReactNode}) => <main>{children}</main> }));
vi.mock("@/lib/trpc", () => ({trpc:{capitalguard:{signalDiscovery:{useQuery:(input:unknown) => useQuery(input)}}}}));
const available = {as_of:"2026-12-18T09:00:00Z",window_days:30,coverage:{scope:"APPROVED_PUBLISHED_ONLY",examined_count:3,limit:200},items:[]};
const row = {public_ref:"REC-ONLY",analyst_code:"AN-ONE",analyst_name:null,asset:"BTCUSDT",side:"LONG",status:"CLOSED",pnl_pct:null,created_at:null,closed_at:null};

beforeEach(() => {vi.stubGlobal("React", React); state = {}; currentRole = "trader"; refetch.mockReset(); useQuery.mockClear();});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("withholds cached and unscoped rows, distinguishes missing authorization from zero matches, and retries only the read", () => {
  state = {isError:true,data:{...available,items:[row]}};
  const view=render(<SignalDiscovery/>);
  expect(screen.getByRole("alert").textContent).toContain("تعذر تحميل الإشارات");
  expect(screen.queryByText("REC-ONLY")).toBeNull();
  fireEvent.click(screen.getByRole("button", {name:"إعادة القراءة"}));
  expect(refetch.mock.calls).toEqual([[{cancelRefetch:false}]]);
  state={data:{...available,coverage:{scope:"UNAVAILABLE",examined_count:null,limit:200}}};
  view.rerender(<SignalDiscovery/>);
  expect(screen.getByRole("alert").textContent).toContain("نطاق الاكتشاف غير متاح");
  expect(screen.queryByText(/لا توجد إشارات مطابقة/)).toBeNull();
  state={data:{...available,coverage:undefined,items:[row]}};
  view.rerender(<SignalDiscovery/>);
  expect(screen.queryByText("REC-ONLY")).toBeNull();
  state={data:available}; view.rerender(<SignalDiscovery/>);
  expect(screen.getByRole("status").textContent).toContain("لا توجد إشارات مطابقة");
  expect(screen.getByText(/المطابقة: 0 من 3/)).toBeTruthy();
});

it("names the denominator of the bounded read and never labels a missing closed outcome as open", ()=>{
  state={data:{...available,items:[row,{...row,public_ref:"REC-ZERO",pnl_pct:0}]}};
  render(<SignalDiscovery/>);
  expect(screen.getByText(/المطابقة: 2 من 3/)).toBeTruthy();
  expect(screen.getByText(/ليس كل السوق/)).toBeTruthy();
  expect(screen.getByText("غير متاحة")).toBeTruthy();
  expect(screen.getByText("0.00%")).toBeTruthy();
  expect(screen.queryByText("مفتوحة")).toBeNull();
});


it("labels the actual sample scope while filters are edited and only applies them on submit", () => {
  state={data:{...available,items:[row]}};
  const view=render(<SignalDiscovery/>);
  const scope=() => within(screen.getByRole("group",{name:"فلاتر هذه القراءة"}));
  const allowedReads=() => useQuery.mock.calls.map(([input]) => input);
  expect(scope().getByText("جميع الأصول ضمن النطاق المأذون")).toBeTruthy();
  expect(scope().getByText("30")).toBeTruthy();
  expect(scope().getByText("دون حد أدنى")).toBeTruthy();
  fireEvent.change(screen.getByLabelText("الأصل"),{target:{value:" ethusdt "}});
  fireEvent.change(screen.getByLabelText("الفترة بالأيام"),{target:{value:"7"}});
  fireEvent.change(screen.getByLabelText("الحد الأدنى للعائد السعري (%)"),{target:{value:"0"}});
  expect(screen.getByText(/لم تُطبَّق تعديلات الفلاتر/)).toBeTruthy();
  expect(scope().getByText("30")).toBeTruthy();
  expect(screen.getByText("REC-ONLY")).toBeTruthy();
  expect(allowedReads().every(input=>JSON.stringify(input)===JSON.stringify({windowDays:30,approvedScopeOnly:true}))).toBe(true);
  expect(refetch).not.toHaveBeenCalled();

  state={isLoading:true};
  fireEvent.click(screen.getByRole("button",{name:"تطبيق"}));
  expect(allowedReads().at(-1)).toEqual({asset:"ETHUSDT",windowDays:7,minPnlPct:0,approvedScopeOnly:true});
  expect(screen.queryByRole("group",{name:"فلاتر هذه القراءة"})).toBeNull();
  expect(screen.queryByText("REC-ONLY")).toBeNull();
  state={data:{...available,window_days:7}};view.rerender(<SignalDiscovery/>);
  expect(scope().getByText("ETHUSDT")).toBeTruthy();
  expect(scope().getByText("7")).toBeTruthy();
  expect(scope().getByText("0%")).toBeTruthy();
  expect(screen.getByText(/المطابقة: 0 من 3/)).toBeTruthy();
  expect(screen.queryByText(/لم تُطبَّق تعديلات الفلاتر/)).toBeNull();
  state={...state,isError:true};view.rerender(<SignalDiscovery/>);
  expect(screen.queryByRole("group",{name:"فلاتر هذه القراءة"})).toBeNull();
  expect(screen.getByRole("alert").textContent).toContain("تعذر تحميل الإشارات");
});


it("links only a scoped published row with its explicit market to the existing restricted proof", () => {
  const coverage = {...available.coverage, examined_count:5};
  state={isFetchedAfterMount:true,isSuccess:true,isPending:false,fetchStatus:"idle",data:{...available,coverage,items:[
    {...row, proof_market:"Spot"},
    {...row, public_ref:"REC-FUT", proof_market:"Futures"},
    {...row, public_ref:"REC-ABSENT", proof_market:null},
    {...row, public_ref:"REC-COMB", proof_market:"COIN-M"},
    {...row, public_ref:"REC-BAD", analyst_code:"//elsewhere", proof_market:"Spot"},
  ]}};
  const view=render(<SignalDiscovery/>);
  const links=screen.getAllByRole("link", {name:"فتح الإثبات"});
  expect(links.map(link=>link.getAttribute("href"))).toEqual([
    "/analysts/AN-ONE/proof/REC-ONLY?market=Spot", "/analysts/AN-ONE/proof/REC-FUT?market=Futures",
  ]);
  expect(screen.getByText(/المطابقة: 5 من 5/)).toBeTruthy();
  currentRole="user"; view.rerender(<SignalDiscovery/>);
  expect(screen.queryByRole("link", {name:"فتح الإثبات"})).toBeNull();
  currentRole="trader"; state={...state,fetchStatus:"fetching",isFetchedAfterMount:false}; view.rerender(<SignalDiscovery/>);
  expect(screen.queryByRole("link", {name:"فتح الإثبات"})).toBeNull();
});
