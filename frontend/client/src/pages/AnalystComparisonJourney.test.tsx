import React from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { onlineManager, QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { Router } from "wouter";
import { memoryLocation } from "wouter/memory-location";
import type { ComparisonExplanation } from "../../../server/core-adapter";

type Input = { accountId: number; market: string; days: number; codes: string[]; explanation?: ComparisonExplanation };
const { fetchComparison, session } = vi.hoisted(() => ({fetchComparison: vi.fn(), session:{id:71}}));
const people = ["AN-1", "AN-2", "AN-3"].map((code, i) => ({code,name:`محلل ${i+1}`}));
const frame = "a".repeat(64), initialRevision = "b".repeat(64), changedRevision = "d".repeat(64);
const through = "2026-12-20T10:00:00.123456+00:00";
const originalPath = "/analysts?market=Spot&days=7";
vi.mock("@/_core/hooks/useAuth", () => ({useAuth: () => ({user:{id:session.id,role:"analyst"},loading:false,error:null})}));
vi.mock("@/components/DashboardLayout", () => ({default:({children}:{children:React.ReactNode}) => <div>{children}</div>}));
vi.mock("@/lib/trpc", () => ({trpc:{capitalguard:{
  discoverAnalysts:{useQuery:() => ({data:{items:people}})},
  compareAnalysts:{useQuery:(input:Input, options:{enabled:boolean}) => useQuery({queryKey:["comparison",input],queryFn:() => fetchComparison(input),...options})},
}}}));
import Analysts from "./Analysts";

function response(input: Input, revised = false) {
  const reports = input.codes.map(code => ({analyst:people.find(person => person.code === code),
    scope:{market:"Spot",days:7,audience:"AUTHORIZED_PUBLISHED",method:"summary_c_v1",outside_scope:[],
      created_from_utc:"2026-12-13T10:00:00.123456+00:00",created_through_utc:through},
    received:revised ? 4 : 2, denominator:code === "AN-3" ? 0 : revised ? 4 : 2, wins:1, losses:1, breakeven:0,
    win_rate_pct:code === "AN-3" ? null : revised ? 25 : 50, basis_mix:{}, denominator_exclusions:{}, evidence_available:code !== "AN-3"}));
  return {authorization:input,comparison_frame:frame,comparison_revision:revised ? changedRevision : initialRevision,reports,
    ...(input.explanation && {comparison_evidence:{code:input.explanation.code,row:{ref:"REC-EXACT-FIXTURE",asset:"BTCUSDT",side:"LONG",state:"CLOSED",
      created_at:"2026-12-16T10:00:00Z",closed_at:through,remaining_pct:null,result_pct:"4.25",basis:"WEIGHTED_EXITS"}}})};
}
function environment() {
  const client = new QueryClient({defaultOptions:{queries:{retry:false}}});
  const route = memoryLocation({path:originalPath,record:true});
  const app = () => <QueryClientProvider client={client}><Router hook={route.hook} searchHook={route.searchHook}><Analysts/></Router></QueryClientProvider>;
  return {app,route,view:render(app())};
}
const clickAdd = (nth: number) => fireEvent.click(screen.getAllByRole("article")[nth].querySelector("button")!);
const inspectFirst = async () => {
  const buttons = await screen.findAllByRole("button",{name:"تفسير المقارنة بدليل"});
  fireEvent.click(buttons[0]);
};
afterEach(() => {cleanup();onlineManager.setOnline(true);fetchComparison.mockReset();session.id = 71;});

it.each([[2,false],[3,false],[2,true]] as const)("shows evidence and resumes the same selection of %s (window rolls: %s)", async (number, rollover) => {
  const {route} = environment();
  let returnRead = false;
  let settle!: (value:unknown)=>void;
  fetchComparison.mockImplementation((input:Input) => !input.explanation && returnRead
    ? new Promise(resolve => {settle = resolve;}) : Promise.resolve(response(input)));
  clickAdd(1); clickAdd(0);
  if (number === 3) clickAdd(2);
  const codes = ["AN-2","AN-1", ...(number === 3 ? ["AN-3"] : [])];
  const selected = {accountId:71,market:"Spot",days:7,codes};
  expect((await screen.findAllByRole("meter")).map(node => node.getAttribute("value"))).toEqual(["50","50"]);
  expect(screen.queryAllByText(/لا يوجد دليل مقاس/)).toHaveLength(number - 2);
  await inspectFirst();
  expect(await screen.findByText("REC-EXACT-FIXTURE")).toBeTruthy();
  expect(screen.getByText("4.25%")).toBeTruthy();
  expect(screen.queryByRole("meter")).toBeNull();
  expect(fetchComparison).toHaveBeenLastCalledWith({...selected,explanation:{code:"AN-2",through,token:frame}});
  returnRead = true;
  fireEvent.click(screen.getByRole("button",{name:"العودة إلى المقارنة"}));
  expect(screen.queryByText("REC-EXACT-FIXTURE")).toBeNull();
  expect(screen.queryByRole("meter")).toBeNull();
  await waitFor(() => expect(fetchComparison).toHaveBeenLastCalledWith(selected));
  const returned = response(selected, number === 3);
  if (rollover) {
    returned.comparison_frame = "c".repeat(64);
    for (const report of returned.reports) {
      report.scope.created_from_utc = "2026-12-13T10:01:00.123456+00:00";
      report.scope.created_through_utc = "2026-12-20T10:01:00.123456+00:00";
    }
  }
  act(() => settle(returned));
  expect(await screen.findByText(number === 3 ? /تغيّرت مجموعة المقارنة/ : rollover ? /تحدّثت نافذة القراءة/ : /إطار المقارنة ونتائجه لم يتغيرا/)).toBeTruthy();
  expect(screen.getAllByRole("meter").map(node => node.getAttribute("value"))).toEqual(number === 3 ? ["25","25"] : ["50","50"]);
  expect((screen.getByLabelText("السوق") as HTMLSelectElement).value).toBe("Spot");
  expect((screen.getByLabelText("الفترة") as HTMLSelectElement).value).toBe("7");
  expect(route.history).toEqual([originalPath]);
});

it.each(["CONFLICT", "NOT_FOUND"])("does not show an old frame during reconnect, after %s, or on account change", async code => {
  const {app,view} = environment();
  let repeat = false;
  let refuse!: (cause:unknown)=>void;
  fetchComparison.mockImplementation((input:Input) => input.explanation && repeat
    ? new Promise((_resolve, reject) => {refuse = reject;}) : Promise.resolve(response(input)));
  clickAdd(1); clickAdd(0); await inspectFirst();
  expect(await screen.findByText("REC-EXACT-FIXTURE")).toBeTruthy();
  repeat = true;
  act(() => onlineManager.setOnline(false));
  expect(screen.queryByText("REC-EXACT-FIXTURE")).toBeNull();
  expect(screen.getByRole("alert").textContent).toMatch(/دون اتصال/);
  act(() => onlineManager.setOnline(true));
  expect(screen.queryByText("REC-EXACT-FIXTURE")).toBeNull();
  await waitFor(() => expect(refuse).toBeDefined());
  expect(screen.queryByText("REC-EXACT-FIXTURE")).toBeNull();
  act(() => refuse(Object.assign(new Error("REC-PRIVATE-UPSTREAM"),{data:{code}})));
  await waitFor(() => expect(screen.getByRole("alert").textContent).toMatch(code === "CONFLICT" ? /لم نعرض دليلاً/ : /لا يمكنك فتح هذا الإثبات/));
  expect(screen.queryByText(/REC-EXACT|REC-PRIVATE/)).toBeNull();
  const previousReads = fetchComparison.mock.calls.length;
  session.id = 72;
  view.rerender(app());
  expect(screen.queryByText(/REC-EXACT|REC-PRIVATE/)).toBeNull();
  expect(screen.queryByRole("button",{name:"العودة إلى المقارنة"})).toBeNull();
  expect(screen.getByRole("alert").textContent).toMatch(/تبدّل الحساب/);
  expect(screen.getByText("اختر محللين للبدء.")).toBeTruthy();
  expect(fetchComparison).toHaveBeenCalledTimes(previousReads);
});


it("clears a visible row immediately when the signed actor changes and stays closed until a new selection", async () => {
  const {app,view} = environment();
  fetchComparison.mockImplementation((input:Input) => Promise.resolve(response(input)));
  clickAdd(1); clickAdd(0); await inspectFirst();
  expect(await screen.findByText("REC-EXACT-FIXTURE")).toBeTruthy();
  const requests = fetchComparison.mock.calls.length;
  session.id = 72;
  view.rerender(app());
  expect(screen.queryByText("REC-EXACT-FIXTURE")).toBeNull();
  expect(screen.queryByRole("meter")).toBeNull();
  expect(screen.getByRole("alert").textContent).toBe("تبدّل الحساب. لم نعرض الدليل أو إطار المقارنة السابق.");
  expect(fetchComparison).toHaveBeenCalledTimes(requests);
  clickAdd(2); clickAdd(1);
  const buttons = await screen.findAllByRole("button",{name:"تفسير المقارنة بدليل"});
  expect(buttons).toHaveLength(1);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(fetchComparison).toHaveBeenLastCalledWith({accountId:72,market:"Spot",days:7,codes:["AN-3","AN-2"]});
});
