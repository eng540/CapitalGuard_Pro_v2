import React from "react";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Route, Router, Switch } from "wouter";
import { memoryLocation } from "wouter/memory-location";

let analystsState: Record<string, unknown>;
let comparisonState: Record<string, unknown>;
let dossierState: Record<string, unknown>;
let proofState: Record<string, unknown>;
let actorId: number | null;
const compare = vi.fn((_input, _opts) => comparisonState);
const proof = vi.fn((_input, _opts) => proofState);
vi.mock("@/_core/hooks/useAuth", () => ({ useAuth: () => ({user: actorId == null ? null : {id: actorId, role:"trader"}, loading:false, error:null}) }));
vi.mock("@/components/DashboardLayout", () => ({ default: ({ children }: { children: React.ReactNode }) => <main>{children}</main> }));
vi.mock("@/components/finance-ui", () => ({ SectionTitle: ({ title }: { title: string }) => <h2>{title}</h2> }));
vi.mock("@/lib/trpc", () => ({ trpc: { capitalguard: {
  discoverAnalysts: { useQuery: () => analystsState }, compareAnalysts: { useQuery: (input: unknown, opts: unknown) => compare(input, opts) },
  analystDossier: { useQuery: () => dossierState }, analystProof: { useQuery: (input: unknown, opts: unknown) => proof(input, opts) },
} } }));
import Analysts from "./Analysts";
import AnalystDossier, { AnalystProof } from "./AnalystDossier";

const scope = { market: "Futures", days: 30, created_from_utc: "2026-11-17T00:00:00Z", created_through_utc: "2026-12-17T00:00:00Z", audience: "AUTHORIZED_PUBLISHED", method: "summary_c_v1", outside_scope: ["NATIVE_PAPER"] };
const info = { code: "AN-1", name: "الأول", bio: null };
const compareOne = { analyst: info, scope, received: 7, denominator: 4, wins: 3, losses: 1, breakeven: 0, win_rate_pct: 73.17, basis_mix: {}, denominator_exclusions: { active: 3 } };
const row = { ref: "REC-PROOF", proof_link: true, asset: "BTCUSDT", side: "LONG", state: "ACTIVE", created_at: scope.created_from_utc, remaining_pct: "35", result_pct: null, unavailable_reason: "ACTIVE" };

function proofPage(params = "?market=Futures") {
  const memory = memoryLocation({ path: `/analysts/AN-1/proof/REC-PROOF${params}` });
  return <Router hook={memory.hook} searchHook={memory.searchHook}><Route path="/analysts/:code/proof/:ref"><AnalystProof/></Route></Router>;
}

describe("authorized analyst Core views", () => {
  afterEach(cleanup);
  beforeEach(() => {
    compare.mockClear(); proof.mockClear(); actorId = 71;
    analystsState = { data: { items: [] } };
    comparisonState = {};
    dossierState = {};
    proofState = {};
  });
  it("renders explicit empty and read errors without substitute figures", () => {
    const view = render(<Analysts />);
    expect(screen.getByText("لا ملفات محللين متاحة لهذا الحساب.")).toBeTruthy();
    analystsState = { isError: true };
    view.rerender(<Analysts />);
    expect(screen.getByRole("alert").textContent).toMatch(/تعذرت قراءة/);
  });
  it("sends one comparison scope and displays Core figures and exclusions without recomputing a ratio", () => {
    const two = { code: "AN-2", name: "الثاني", bio: null };
    analystsState = { data: { items: [info, two] } };
    comparisonState = { isSuccess:true, isFetchedAfterMount:true, fetchStatus:"idle", data: { authorization:{accountId:71,codes:["AN-1","AN-2"],market:"Futures",days:30}, reports: [compareOne, { ...compareOne, analyst: two, denominator: 0, win_rate_pct: null }] } };
    const view = render(<Analysts />);
    fireEvent.click(screen.getAllByText("أضف للمقارنة")[0]);
    fireEvent.click(screen.getAllByText("أضف للمقارنة")[0]);
    expect(compare).toHaveBeenLastCalledWith({codes:["AN-1","AN-2"], market:"Futures", days:30, accountId:71}, expect.objectContaining({enabled:true}));
    expect(screen.getByText("73.17%")).toBeTruthy(); // display verbatim, not 3 / 4 = 75%
    expect(screen.getByText("التوصيات المتاحة: 7 · حُسبت النتائج من 4 توصية مغلقة قابلة للقياس")).toBeTruthy();
    expect(screen.getAllByText(/لم تدخل في حساب النتيجة: نشطة: 3/)).toHaveLength(2);
    expect(screen.getByText(/نسبة الفوز غير متاحة/)).toBeTruthy();
    expect(screen.queryByText("0%")).toBeNull();
    const blocks = screen.getAllByRole("group", {name: "نسبة الفوز وحجم العينة"});
    expect(blocks[0].textContent).toMatch(/رابحة 3 من 4 توصيات مغلقة/);
    expect(within(blocks[0]).getByRole("meter").getAttribute("value")).toBe("73.17");
    expect(within(blocks[1]).queryByRole("meter")).toBeNull();
    expect(screen.queryByText("summary_c_v1")).toBeNull();
    comparisonState = { ...comparisonState, data: {
      authorization:{accountId:71,codes:["AN-1","AN-2"],market:"Futures",days:30},
      reports: [{ ...compareOne, win_rate_pct: 0, wins: 0, losses: 4 }, { ...compareOne, analyst: two, win_rate_pct: null, denominator: 0 }],
    }};
    view.rerender(<Analysts />);
    expect(screen.getByText("0%")).toBeTruthy();
    expect(screen.getByRole("meter").getAttribute("value")).toBe("0");
    comparisonState = { ...comparisonState, isFetching: true, fetchStatus: "fetching" };
    view.rerender(<Analysts />);
    expect(screen.queryByRole("meter")).toBeNull();
  });
  it("keeps the selected comparison and retries it without showing mismatched figures", () => {
    const two = {code:"AN-2", name:"الثاني", bio:null};
    const second = {...compareOne, analyst:two, win_rate_pct:29};
    const authorization = {accountId:71,codes:["AN-1","AN-2"],market:"Futures",days:30};
    const refetch = vi.fn();
    const staleResponse = (reports: unknown) => ({isSuccess:true, isFetchedAfterMount:true, fetchStatus:"idle", data:{authorization,reports}, refetch});
    analystsState = {data:{items:[info,two]}};
    comparisonState = staleResponse([{...compareOne, analyst:{code:"AN-OTHER",name:"ألّا يظهر"}}, second]);
    const view = render(<Analysts />);
    fireEvent.click(screen.getAllByText("أضف للمقارنة")[0]);
    fireEvent.click(screen.getAllByText("أضف للمقارنة")[0]);
    for (const badReports of [
      [{...compareOne, analyst:{code:"AN-OTHER",name:"ألّا يظهر"}}, second],
      [compareOne],
      [compareOne,compareOne],
      [compareOne,second].map(report => ({...report,scope:{...scope,created_from_utc:""}})),
      [compareOne,{...second, scope:{...scope, market:"Spot"}}],
      [compareOne,{...second, scope:{...scope, days:90}}],
      [compareOne,{...second, scope:{...scope, method:"different"}}],
      [compareOne,{...second, scope:{...scope, audience:"OWN_AUTHORIZED"}}],
      [compareOne,{...second, scope:{...scope, created_through_utc:"2026-12-16T00:00:00Z"}}],
    ]) {
      comparisonState = staleResponse(badReports);
      view.rerender(<Analysts />);
      expect(screen.queryByText("ألّا يظهر")).toBeNull();
      expect(screen.queryByRole("meter")).toBeNull();
      expect(screen.getByRole("alert").textContent).toBe("تعذر عرض المقارنة.");
    }
    fireEvent.click(screen.getByRole("button", {name:"إعادة القراءة"}));
    expect(refetch.mock.calls).toEqual([[{cancelRefetch:false}]]);
    expect(compare).toHaveBeenLastCalledWith({codes:["AN-1","AN-2"],market:"Futures",days:30,accountId:71}, expect.objectContaining({enabled:true}));
    comparisonState = {...comparisonState, isFetching:true, fetchStatus:"fetching"};
    view.rerender(<Analysts />);
    expect(screen.queryByRole("button", {name:"إعادة القراءة"})).toBeNull();
    expect(screen.queryByRole("meter")).toBeNull();
    comparisonState = staleResponse([compareOne,second]);
    view.rerender(<Analysts />);
    expect(screen.getAllByRole("meter")).toHaveLength(2);
    expect(screen.getByText("73.17%")).toBeTruthy();
  });

  it.each([
    ["2026-12-10T00:00:00Z", "2026-12-17T00:00:00Z"],
    ["2026-12-17T00:00:00Z", "2026-11-17T00:00:00Z"],
    ["2026-02-30T00:00:00Z", "2026-04-01T00:00:00Z"],
  ])("withholds equal analyst ranges when the UTC evidence window is invalid (%s to %s)", (from, through) => {
    const two = {code:"AN-2",name:"الثاني",bio:null};
    const authorization = {accountId:71,codes:["AN-1","AN-2"],market:"Futures",days:30};
    const compareWindow = (created_from_utc: string, created_through_utc: string) => ({authorization, reports:
      [compareOne, {...compareOne,analyst:two}].map(report => ({...report,scope:{...scope,created_from_utc,created_through_utc}}))});
    const refetch = vi.fn();
    analystsState = {data:{items:[info,two]}};
    comparisonState = {isSuccess:true,isFetchedAfterMount:true,fetchStatus:"idle",refetch,data:compareWindow(from,through)};
    const view = render(<Analysts/>);
    for (const add of screen.getAllByRole("button",{name:"أضف للمقارنة"})) fireEvent.click(add);
    expect(screen.queryAllByRole("meter")).toHaveLength(0);
    expect(screen.getByRole("alert").textContent).toContain("الفترة المسجّلة لا تطابق فترة المقارنة");
    fireEvent.click(screen.getByRole("button",{name:"إعادة القراءة"}));
    expect(refetch).toHaveBeenCalledWith({cancelRefetch:false});
    comparisonState = {...comparisonState,data:compareWindow("2026-11-17T00:00:00.123456+00:00","2026-12-17T00:00:00.123456+00:00")};
    view.rerender(<Analysts/>);
    expect(screen.getAllByRole("meter")).toHaveLength(2);
  });

  it("links authorized recommendations to an authenticated proof, declaring remaining share and no partial R", () => {
    dossierState = { isSuccess:true, isFetchedAfterMount:true, fetchStatus:"idle", data: { authorization:{accountId:71,code:"AN-1",market:"Futures",days:30}, report: {...compareOne, recommendations:[row]} } };
    render(<Router hook={memoryLocation({ path: "/analysts/AN-1" }).hook}><Route path="/analysts/:code"><AnalystDossier/></Route></Router>);
    expect(screen.getByRole("link", {name:"فتح رابط الإثبات المقيد"}).getAttribute("href")).toBe("/analysts/AN-1/proof/REC-PROOF?market=Futures&days=30");
    expect(screen.getByText("35%")).toBeTruthy();
    expect(screen.getByText(/لا عائد سعري كلي مقاس/)).toBeTruthy();
  });
  it("does not show a previous proof while it is rechecked or after it becomes unavailable", () => {
    const report = {...compareOne, recommendations:[row]};
    const authorized = { report, authorization:{accountId:71, code:"AN-1", market:"Futures", ref:"REC-PROOF"} };
    proofState = { isSuccess:true, isFetchedAfterMount:true, fetchStatus:"idle", data: authorized };
    const view = render(proofPage());
    expect(proof).toHaveBeenCalledWith({code:"AN-1", market:"Futures", ref:"REC-PROOF", accountId:71}, expect.objectContaining({gcTime:0, refetchOnMount:"always"}));
    expect(screen.getByText("BTCUSDT")).toBeTruthy();
    proofState = { isSuccess:true, isFetchedAfterMount:true, fetchStatus:"fetching", data: authorized, isFetching: true };
    view.rerender(proofPage());
    expect(screen.queryByText("BTCUSDT")).toBeNull();
    proofState = { isSuccess:true, isFetchedAfterMount:true, fetchStatus:"idle", data: authorized, isError: true };
    view.rerender(proofPage());
    expect(screen.queryByText("BTCUSDT")).toBeNull();
    expect(screen.getByRole("alert").textContent).toMatch(/الإثبات غير متاح/);
  });
  it("hides a retained proof when the current request is disabled", () => {
    proofState = { isSuccess:true, isFetchedAfterMount:true, fetchStatus:"idle", data:{ report:{...compareOne, recommendations:[row]}, authorization:{accountId:71, code:"AN-1", market:"Futures", ref:"REC-PROOF"} } };
    render(proofPage(""));
    expect(proof).toHaveBeenLastCalledWith(expect.anything(), expect.objectContaining({enabled:false}));
    expect(screen.queryByText("BTCUSDT")).toBeNull();
  });

  it("hides retained results tied to another market, reference or signed account", () => {
    const report = {...compareOne, recommendations:[row]};
    const auth = {accountId:71, code:"AN-1", market:"Futures", ref:"REC-PROOF"};
    proofState = {isSuccess:true, isFetchedAfterMount:true, fetchStatus:"idle", data:{report, authorization:auth}};
    const view = render(proofPage("?market=Spot"));
    expect(screen.queryByText("BTCUSDT")).toBeNull();
    proofState = {isSuccess:true, isFetchedAfterMount:true, fetchStatus:"idle", data:{report, authorization:{...auth, ref:"REC-OTHER"}}};
    view.rerender(proofPage());
    expect(screen.queryByText("BTCUSDT")).toBeNull();
    proofState = {isSuccess:true, isFetchedAfterMount:true, fetchStatus:"idle", data:{report, authorization:auth}};
    actorId = 72;
    view.rerender(proofPage());
    expect(screen.queryByText("BTCUSDT")).toBeNull();
  });

  it("returns from proof to the exact known scope and only renders a newly authorized dossier", () => {
    window.history.replaceState(null, "", "/analysts/AN-1?market=Spot&days=90#analyst-recommendations");
    const dossier = { isSuccess: true, isFetchedAfterMount: true, fetchStatus: "idle", data: {
      authorization: {accountId:71, code:"AN-1", market:"Spot", days:90}, report: {...compareOne, scope:{...scope, market:"Spot", days:90}, recommendations:[row]},
    } };
    dossierState = dossier;
    proofState = {isError:true, isFetching:false};
    const app = <Router><Switch>
      <Route path="/analysts/:code/proof/:ref"><AnalystProof/></Route>
      <Route path="/analysts/:code"><AnalystDossier/></Route>
    </Switch></Router>;
    const view = render(app);
    fireEvent.click(screen.getByRole("link", { name: "فتح رابط الإثبات المقيد" }));
    expect(screen.getByRole("heading", { name: "إثبات توصية مقيد" })).toBeTruthy();
    const back = screen.getByRole("link", { name: "العودة إلى ملف المحلل" });
    expect(back.getAttribute("href")).toBe("/analysts/AN-1?market=Spot&days=90#analyst-recommendations");
    dossierState = { ...dossier, isFetchedAfterMount: false, isFetching: true, fetchStatus: "fetching" };
    fireEvent.click(back);
    expect((screen.getByLabelText("السوق") as HTMLSelectElement).value).toBe("Spot");
    expect((screen.getByLabelText("الفترة") as HTMLSelectElement).value).toBe("90");
    expect(screen.queryByText("BTCUSDT")).toBeNull();
    dossierState = dossier;
    view.unmount();
    render(app);
    expect(screen.getByText("BTCUSDT")).toBeTruthy();
  });

});
