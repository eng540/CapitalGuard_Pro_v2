import React from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { onlineManager, QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { Route, Router } from "wouter";
import { memoryLocation } from "wouter/memory-location";

const { revalidate, readDossier, lifecycle } = vi.hoisted(() => ({
  revalidate: vi.fn(), readDossier: vi.fn(), lifecycle: { fetchStatus: "", isSuccess: false, isFetching: false },
}));
const proofKey = ["fixture-restricted-proof", 71, "AN-1", "Futures", "REC-EXACT"];
vi.mock("@/_core/hooks/useAuth", () => ({ useAuth: () => ({ user: { id: 71, role: "analyst" }, loading: false, error: null }) }));
vi.mock("@/components/DashboardLayout", () => ({ default: ({children}: {children: React.ReactNode}) => <main>{children}</main> }));
vi.mock("@/lib/trpc", () => ({ trpc: { capitalguard: { analystDossier: { useQuery: (input: { code: string; market: string; days: number; accountId: number }, options: {enabled:boolean}) =>
  useQuery({queryKey:["fixture-dossier", input], queryFn: () => readDossier(input), ...options})
}, analystProof: { useQuery: (_input: unknown, {enabled, ...opts}: {enabled:boolean}) => {
  const state = useQuery({ queryKey: proofKey, queryFn: () => revalidate(_input), enabled, ...opts });
  Object.assign(lifecycle, {fetchStatus:state.fetchStatus, isSuccess:state.isSuccess, isFetching:state.isFetching});
  return state;
} } } } }));
import AnalystDossier, { AnalystProof } from "./AnalystDossier";

function response(asset: string) {
  return { authorization: {accountId:71, code:"AN-1", market:"Futures", ref:"REC-EXACT"}, report: {
    analyst:{code:"AN-1",name:"تجريبي"}, scope:{market:"Futures",days:null,audience:"AUTHORIZED_PUBLISHED",method:"summary_c_v1",outside_scope:[]},
    received:1, denominator:0, win_rate_pct:null, basis_mix:{}, denominator_exclusions:{active:1},
    recommendations:[{ref:"REC-EXACT",asset,side:"LONG",state:"ACTIVE",created_at:"2026-12-17T05:00:00Z",remaining_pct:"40",result_pct:null,unavailable_reason:"ACTIVE"}],
  } };
}

afterEach(() => { cleanup(); onlineManager.setOnline(true); revalidate.mockReset(); readDossier.mockReset(); });

it("does not paint an authorized-but-stale proof while real TanStack authorization is offline/paused or pending", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry:false } } });
  client.setQueryData(proofKey, response("CACHED-ONLY"));
  let release!: (data: ReturnType<typeof response>) => void;
  revalidate.mockImplementation(() => new Promise(resolve => { release = resolve; }));
  onlineManager.setOnline(false);
  const route = memoryLocation({path:"/analysts/AN-1/proof/REC-EXACT?market=Futures"});
  render(<QueryClientProvider client={client}><Router hook={route.hook} searchHook={route.searchHook}>
    <Route path="/analysts/:code/proof/:ref"><AnalystProof/></Route>
  </Router></QueryClientProvider>);
  // This is a real QueryClient observer, not a mock fabricating isFetching/paused flags.
  await waitFor(() => expect(lifecycle).toMatchObject({fetchStatus:"paused",isSuccess:true,isFetching:false}));
  expect(revalidate).not.toHaveBeenCalled();
  expect(screen.queryByText("CACHED-ONLY")).toBeNull();
  act(() => onlineManager.setOnline(true));
  await waitFor(() => expect(lifecycle.fetchStatus).toBe("fetching"));
  expect(screen.queryByText("CACHED-ONLY")).toBeNull();
  act(() => release(response("FRESHLY-AUTHORIZED")));
  expect(await screen.findByText("FRESHLY-AUTHORIZED")).toBeTruthy();
  expect(screen.queryByText("CACHED-ONLY")).toBeNull();
});

it("removes an already visible proof on real paused revalidation and restores it only after renewed authorization", async () => {
  const client = new QueryClient({defaultOptions:{queries:{retry:false}}});
  let authorizeAgain!: (data: ReturnType<typeof response>) => void;
  revalidate.mockResolvedValueOnce(response("INITIALLY-AUTHORIZED"));
  revalidate.mockImplementation(() => new Promise(resolve => { authorizeAgain = resolve; }));
  onlineManager.setOnline(true);
  const route = memoryLocation({path:"/analysts/AN-1/proof/REC-EXACT?market=Futures"});
  render(<QueryClientProvider client={client}><Router hook={route.hook} searchHook={route.searchHook}>
    <Route path="/analysts/:code/proof/:ref"><AnalystProof/></Route>
  </Router></QueryClientProvider>);
  expect(await screen.findByText("INITIALLY-AUTHORIZED")).toBeTruthy();
  act(() => {
    onlineManager.setOnline(false);
    void client.invalidateQueries({queryKey:proofKey});
  });
  await waitFor(() => expect(lifecycle).toMatchObject({fetchStatus:"paused",isSuccess:true,isFetching:false}));
  expect(screen.queryByText("INITIALLY-AUTHORIZED")).toBeNull();
  expect(revalidate).toHaveBeenCalledTimes(1);
  act(() => onlineManager.setOnline(true));
  await waitFor(() => expect(lifecycle.fetchStatus).toBe("fetching"));
  expect(screen.queryByText("INITIALLY-AUTHORIZED")).toBeNull();
  expect(screen.queryByText("REAUTHORIZED")).toBeNull();
  act(() => authorizeAgain(response("REAUTHORIZED")));
  expect(await screen.findByText("REAUTHORIZED")).toBeTruthy();
  expect(screen.queryByText("INITIALLY-AUTHORIZED")).toBeNull();
});


it("retries the same proof request and withholds a mismatched report until fresh matching data arrives", async () => {
  const client = new QueryClient({defaultOptions:{queries:{retry:false}}});
  const input = {code:"AN-1", market:"Futures", ref:"REC-EXACT", accountId:71};
  const wrongAnalyst = response("WRONG-ANALYST-ASSET");
  wrongAnalyst.report.analyst.code = "AN-OTHER";
  const wrongMarket = response("WRONG-MARKET-ASSET");
  wrongMarket.report.scope.market = "Spot";
  const wrongAudience = response("WRONG-AUDIENCE-ASSET");
  wrongAudience.report.scope.audience = "OWN_AUTHORIZED";
  const mismatches = [wrongAnalyst, wrongMarket, wrongAudience];
  revalidate.mockRejectedValueOnce(new Error("fixture read failure"));
  for (const mismatch of mismatches) revalidate.mockResolvedValueOnce(mismatch);
  revalidate.mockResolvedValueOnce(response("MATCHING-FRESH-ASSET"));
  const route = memoryLocation({path:"/analysts/AN-1/proof/REC-EXACT?market=Futures&days=90", record:true});
  render(<QueryClientProvider client={client}><Router hook={route.hook} searchHook={route.searchHook}>
    <Route path="/analysts/:code/proof/:ref"><AnalystProof/></Route>
  </Router></QueryClientProvider>);
  await waitFor(() => expect(revalidate.mock.calls).toEqual([[input]]));
  for (let index = 0; index <= mismatches.length; index++) {
    const retry = await screen.findByRole("button", {name:"إعادة القراءة"});
    for (const {report} of mismatches) expect(screen.queryByText(report.recommendations[0].asset)).toBeNull();
    fireEvent.click(retry);
    await waitFor(() => expect(revalidate).toHaveBeenCalledTimes(index + 2));
  }
  expect(await screen.findByText("MATCHING-FRESH-ASSET")).toBeTruthy();
  expect(revalidate.mock.calls).toEqual(Array.from({length: mismatches.length + 2}, () => [input]));
  expect(route.history).toEqual(["/analysts/AN-1/proof/REC-EXACT?market=Futures&days=90"]);
  expect(screen.queryByRole("button", {name:"إعادة القراءة"})).toBeNull();
});

it("does not run or offer a retry when the link does not specify a supported market", () => {
  const client = new QueryClient();
  const route = memoryLocation({path:"/analysts/AN-1/proof/REC-EXACT"});
  render(<QueryClientProvider client={client}><Router hook={route.hook} searchHook={route.searchHook}>
    <Route path="/analysts/:code/proof/:ref"><AnalystProof/></Route>
  </Router></QueryClientProvider>);
  expect(screen.getByRole("alert").textContent).toMatch(/الإثبات غير متاح/);
  expect(screen.queryByRole("button", {name:"إعادة القراءة"})).toBeNull();
  expect(revalidate).not.toHaveBeenCalled();
});


it("keeps the selected dossier scope on retry and withholds any mismatched report", async () => {
  const client = new QueryClient({defaultOptions:{queries:{retry:false}}});
  const input = {code:"AN-1", market:"Futures", days:90, accountId:71};
  const fresh = response("DOSSIER-IN-SCOPE").report;
  const matching = {...fresh, scope:{...fresh.scope, days:90}};
  const different = [
    {...matching, analyst:{...matching.analyst, code:"AN-OTHER"}},
    {...matching, scope:{...matching.scope, market:"Spot"}},
    {...matching, scope:{...matching.scope, days:30}},
  ];
  for (const report of different) readDossier.mockResolvedValueOnce({authorization:input, report});
  readDossier.mockResolvedValueOnce({authorization:input, report:matching});
  const route = memoryLocation({path:"/analysts/AN-1?market=Futures&days=90", record:true});
  render(<QueryClientProvider client={client}><Router hook={route.hook} searchHook={route.searchHook}>
    <Route path="/analysts/:code"><AnalystDossier/></Route>
  </Router></QueryClientProvider>);
  for (let i = 0; i < different.length; i++) {
    const retry = await screen.findByRole("button", {name:"إعادة القراءة"});
    expect(screen.queryByText("DOSSIER-IN-SCOPE")).toBeNull();
    fireEvent.click(retry);
    await waitFor(() => expect(readDossier).toHaveBeenCalledTimes(i + 2));
  }
  expect(await screen.findByText("DOSSIER-IN-SCOPE")).toBeTruthy();
  expect(readDossier.mock.calls).toEqual([[input],[input],[input],[input]]);
  expect(route.history).toEqual(["/analysts/AN-1?market=Futures&days=90"]);
});


it.each([
  {where:"proof", fields:{state:"ACTIVE",created_at:null,remaining_pct:null,result_pct:null}, visible:["وقت الإنشاء: غير متاح","الحصة المتبقية من الحجم الأصلي: غير متاحة"], hidden:["0%"]},
  {where:"dossier", fields:{state:"ACTIVE",created_at:"2026-02-30T05:00:00Z",remaining_pct:"101",result_pct:"25"}, visible:["وقت الإنشاء: غير متاح","الحصة المتبقية من الحجم الأصلي: غير متاحة","لا عائد سعري كلي مقاس: النتيجة غير متاحة."], hidden:["101%","25%","2026-02-30T05:00:00Z"]},
  {where:"proof", fields:{state:"ACTIVE",created_at:"2026-12-17T05:00:00Z",remaining_pct:"0.00",result_pct:null}, visible:["وقت الإنشاء: 2026-12-17T05:00:00Z","الحصة المتبقية من الحجم الأصلي: 0.00%"], hidden:[]},
  {where:"proof", fields:{state:"CLOSED",created_at:"2026-12-17T05:00:00Z",remaining_pct:null,result_pct:"garbage"}, visible:["لا عائد سعري كلي مقاس: النتيجة غير متاحة."], hidden:["garbage%","الحصة المتبقية من الحجم الأصلي"]},
  {where:"dossier", fields:{state:"CLOSED",created_at:"2026-12-17T05:00:00.123456+00:00",remaining_pct:null,result_pct:"-1.200",basis:"WEIGHTED_EXITS"}, visible:["-1.200%","خروجات موزونة","وقت الإنشاء: 2026-12-17T05:00:00.123456+00:00"], hidden:[]},
  {where:"proof", fields:{state:"CLOSED",created_at:"2026-12-17T05:00:00Z",remaining_pct:null,result_pct:"0.00",basis:"WEIGHTED_EXITS"}, visible:["عائد سعري لتوصية مغلقة مقاسة واحدة: 0.00%","خروجات موزونة"], hidden:["لا عائد سعري كلي مقاس"]},
])("keeps the row evidence honest in the authorized $where view ($fields.state/$fields.result_pct)", async ({where, fields, visible, hidden}) => {
  const client = new QueryClient({defaultOptions:{queries:{retry:false}}});
  const fixture = response("EVIDENCE-FIXTURE-ASSET");
  const row = {...fixture.report.recommendations[0], ...fields};
  const dossier = where === "dossier";
  const report = {...fixture.report, scope:{...fixture.report.scope,days:dossier ? 90 : null}, recommendations:[row]};
  const route = memoryLocation({path:dossier ? "/analysts/AN-1?market=Futures&days=90" : "/analysts/AN-1/proof/REC-EXACT?market=Futures"});
  if (dossier) readDossier.mockResolvedValue({authorization:{accountId:71,code:"AN-1",market:"Futures",days:90},report});
  else revalidate.mockResolvedValue({...fixture,report});
  render(<QueryClientProvider client={client}><Router hook={route.hook} searchHook={route.searchHook}>
    {dossier ? <Route path="/analysts/:code"><AnalystDossier/></Route>
      : <Route path="/analysts/:code/proof/:ref"><AnalystProof/></Route>}
  </Router></QueryClientProvider>);
  const content = (await screen.findByText("EVIDENCE-FIXTURE-ASSET")).parentElement?.parentElement?.textContent;
  for (const value of visible) expect(content).toContain(value);
  for (const value of hidden) expect(content).not.toContain(value);
  expect(dossier ? readDossier : revalidate).toHaveBeenCalledTimes(1);
  expect(dossier ? revalidate : readDossier).not.toHaveBeenCalled();
});


it("does not display cached proof data after the current account is denied", async () => {
  const client = new QueryClient({defaultOptions:{queries:{retry:false}}});
  client.setQueryData(proofKey, response("PRIVATE-CACHED-ASSET"));
  revalidate.mockRejectedValueOnce(Object.assign(new Error("PRIVATE-UPSTREAM-DETAIL"),{data:{code:"NOT_FOUND"}}));
  const route=memoryLocation({path:"/analysts/AN-1/proof/REC-EXACT?market=Futures"});
  render(<QueryClientProvider client={client}><Router hook={route.hook} searchHook={route.searchHook}>
    <Route path="/analysts/:code/proof/:ref"><AnalystProof/></Route>
  </Router></QueryClientProvider>);
  expect(await screen.findByText("لا يمكنك فتح هذا الإثبات من هذا الحساب. قد لا يكون متاحًا أو لا تملك صلاحية عرضه.")).toBeTruthy();
  expect(screen.queryByText(/PRIVATE-CACHED-ASSET|PRIVATE-UPSTREAM-DETAIL/)).toBeNull();
  expect(screen.queryByRole("button",{name:"إعادة القراءة"})).toBeNull();
});
