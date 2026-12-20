import React from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { onlineManager, QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { Route, Router, useSearch } from "wouter";
import { memoryLocation } from "wouter/memory-location";
import { analystClosedScope, personalClosedScope } from "@shared/closed-results";

const { identity, getArchive, getEvidence, traderRead } = vi.hoisted(() => ({
  identity: { id: 71, role:"analyst", verifying:false }, getArchive:vi.fn(), getEvidence:vi.fn(), traderRead:vi.fn(),
}));
vi.mock("@/components/DashboardLayout", () => ({default:({children}:{children:React.ReactNode}) => <>{children}</>}));
vi.mock("@/lib/trpc", () => ({trpc:{auth:{me:{useQuery:()=>({data:{id:identity.id,role:identity.role},isFetching:identity.verifying})}},capitalguard:{
  recommendations:{useQuery:traderRead},
  closedResultsArchive:{useQuery:(input:unknown,opts:object)=>useQuery({ queryKey:["archive",input], queryFn:()=>getArchive(input), ...opts })},
  closedResultEvidence:{useQuery:(input:unknown,opts:object)=>useQuery({ queryKey:["evidence",input], queryFn:()=>getEvidence(input), ...opts })},
}}}));
import Recommendations from "./Recommendations";
import ClosedResultsArchive from "@/components/ClosedResultsArchive";

const at = "2026-12-19T05:55:00Z";
const personal = {public_ref:"SAME/A",detail_ref:"SAME/A",asset:"PERSONAL-EXACT",market:"Spot",closed_at:at,value:"0.0000",basis:"WEIGHTED_EXITS",coverage:"WEIGHTED_COMPLETE",reason:null};
const owned = {...personal,detail_ref:null,asset:"ANALYST-EXACT",market:"Futures",value:"1.25",basis:"EXITS_INCOMPLETE",coverage:"EXITS_INCOMPLETE"};
const noRef = {...owned,asset:"NO-EVIDENCE-ROW",value:null,basis:null,coverage:"NO_RESULT",public_ref:null,closed_at:null,reason:"NO_RECORDED_RESULT"};
const registered = {state:"ready",accountId:71,read:{as_of:at,evidence_version:"closed-result-evidence.1",coverage:{limit_per_scope:40},reports:[
  {scope:personalClosedScope,closed_count:1,denominator:1,basis_mix:{WEIGHTED_EXITS:1},items:[personal]},
  {scope:analystClosedScope,closed_count:2,denominator:1,basis_mix:{EXITS_INCOMPLETE:1},items:[owned,noRef]},
]}};
function response(scope:string, accountId=71) {
  const row = scope === personalClosedScope ? personal : owned;
  return {read:{scope,row,as_of:at,events:[{event_type:scope === personalClosedScope ? "FINAL_CLOSE" : "PARTIAL",event_timestamp:at}],has_more_events:false},authorization:{accountId,scope,ref:"SAME/A"}};
}
function Archive() {
  useSearch();
  return <ClosedResultsArchive open onToggle={()=>{}} accountId={identity.verifying ? undefined : identity.id}/>;
}
function mount(path = "/portfolio#closed-results") {
  const client = new QueryClient({defaultOptions:{queries:{retry:false}}});
  const route = memoryLocation({path,record:true});
  function usePathWithoutFragment() { const [path, navigate] = route.hook(); return [path.split("#")[0], navigate] as ReturnType<typeof route.hook>; }
  function useSearchWithoutFragment() { return route.searchHook().split("#")[0]; }
  const scene = () => <QueryClientProvider client={client}><Router hook={usePathWithoutFragment} searchHook={useSearchWithoutFragment}>
    <Route path="/portfolio"><Archive/></Route>
    <Route path="/recommendations"><Recommendations/></Route>
  </Router></QueryClientProvider>;
  const view=render(scene());
  return {client,route,rerender:()=>view.rerender(scene())};
}

afterEach(() => {
  cleanup(); onlineManager.setOnline(true); identity.id=71; identity.role="analyst"; identity.verifying=false;
  getArchive.mockReset(); getEvidence.mockReset(); traderRead.mockReset();
});

it("opens only exact archive rows through the existing route and restores their scope and focus", async () => {
  getArchive.mockResolvedValue(registered);
  getEvidence.mockImplementation(({scope}:{scope:string})=>Promise.resolve(response(scope)));
  mount();
  const personalList=()=>within(screen.getByRole("region",{name:"صفقاتي الشخصية المغلقة"}));
  const analystList=()=>within(screen.getByRole("region",{name:"توصياتي المغلقة"}));
  await screen.findByText("PERSONAL-EXACT");
  const held=within(screen.getByText("NO-EVIDENCE-ROW").closest("li")!);
  expect(held.getByText("لا يوجد دليل متاح لفتح هذا الصف.")).toBeTruthy();
  expect(held.queryByRole("link")).toBeNull();
  expect(screen.getByRole("region",{name:"توصياتي المغلقة"}).textContent).toMatch(/المغلقة المعروضة: 2 · مقام القياس: 1/);
  fireEvent.click(personalList().getByRole("link",{name:"فتح التفاصيل القائمة"}));
  expect(await screen.findByText("دليل نتيجة الصفقة الشخصية")).toBeTruthy();
  expect(screen.getByText("0.0000%")).toBeTruthy();
  expect(screen.getByText("إغلاق نهائي مسجّل")).toBeTruthy();
  expect(screen.getAllByText("2026-12-19 05:55:00 UTC").length).toBeGreaterThanOrEqual(2);
  expect(screen.queryByText("ANALYST-EXACT")).toBeNull();
  expect(getEvidence).toHaveBeenLastCalledWith({accountId:71,scope:personalClosedScope,ref:"SAME/A"});
  fireEvent.click(screen.getByRole("link",{name:"العودة إلى نفس الصف في الأرشيف"}));
  await waitFor(()=>expect(document.activeElement).toBe(personalList().getByText("PERSONAL-EXACT").closest("li")));
  fireEvent.click(analystList().getByRole("link",{name:"فتح التفاصيل القائمة"}));
  expect(await screen.findByText("دليل نتيجة توصية المحلل")).toBeTruthy();
  expect(screen.getByText("1.25%")).toBeTruthy();
  expect(screen.getByText(/خروجات غير مكتملة؛ الكلي غير متاح/)).toBeTruthy();
  expect(screen.getByText("خروج جزئي مسجّل")).toBeTruthy();
  expect(screen.queryByText("PERSONAL-EXACT")).toBeNull();
  expect(getEvidence).toHaveBeenLastCalledWith({accountId:71,scope:analystClosedScope,ref:"SAME/A"});
  fireEvent.click(screen.getByRole("button",{name:"إغلاق التفاصيل"}));
  await waitFor(()=>expect(document.activeElement).toBe(analystList().getByText("ANALYST-EXACT").closest("li")));
  expect(traderRead).not.toHaveBeenCalled();
});

it("hides cached evidence in the offline, replaced-session and second-account reads", async () => {
  getArchive.mockResolvedValue(registered);
  getEvidence.mockImplementation(({accountId}:{accountId:number}) => accountId === 71 ? Promise.resolve(response(personalClosedScope))
    : Promise.reject(Object.assign(new Error("RAW-PRIVATE-REF"),{data:{code:"NOT_FOUND"}})));
  const detail = `/recommendations?ref=SAME%2FA&closedScope=${personalClosedScope}`;
  const {client,rerender} = mount(detail);
  expect(await screen.findByText("PERSONAL-EXACT")).toBeTruthy();
  act(()=>onlineManager.setOnline(false));
  expect(await screen.findByText(/القراءة غير متاحة دون اتصال/)).toBeTruthy();
  expect(screen.queryByText("PERSONAL-EXACT")).toBeNull();
  identity.verifying=true; rerender();
  act(()=>onlineManager.setOnline(true));
  expect(screen.queryByText("PERSONAL-EXACT")).toBeNull();
  identity.id=72; identity.verifying=false; identity.role="trader"; rerender();
  expect(await screen.findByText("لا يوجد دليل متاح لهذا السجل من هذا الحساب.")).toBeTruthy();
  expect(screen.queryByText(/PERSONAL-EXACT|RAW-PRIVATE-REF|SAME\/A/)).toBeNull();
  expect(screen.getByRole("link",{name:"العودة إلى أرشيف نتائجي"}).getAttribute("href")).toBe("/portfolio#closed-results");
  expect(getEvidence).toHaveBeenLastCalledWith({accountId:72,scope:personalClosedScope,ref:"SAME/A"});
  client.clear();
});

it("does not restore the old proof when the same account reconnects and Core has not authorized it again", async () => {
  let finish!: (value:ReturnType<typeof response>)=>void;
  getEvidence.mockResolvedValueOnce(response(personalClosedScope));
  getEvidence.mockImplementation(()=>new Promise(resolve=>{finish=resolve;}));
  const detail = `/recommendations?ref=SAME%2FA&closedScope=${personalClosedScope}`;
  mount(detail);
  expect(await screen.findByText("PERSONAL-EXACT")).toBeTruthy();
  act(()=>onlineManager.setOnline(false));
  expect(await screen.findByText(/القراءة غير متاحة دون اتصال/)).toBeTruthy();
  act(()=>onlineManager.setOnline(true));
  expect(screen.queryByText("PERSONAL-EXACT")).toBeNull();
  await waitFor(()=>expect(getEvidence).toHaveBeenCalledTimes(2));
  expect(screen.queryByText("PERSONAL-EXACT")).toBeNull();
  const renewed = response(personalClosedScope);
  act(()=>finish({...renewed,read:{...renewed.read,row:{...renewed.read.row,asset:"CURRENTLY-VERIFIED"}}}));
  expect(await screen.findByText("CURRENTLY-VERIFIED")).toBeTruthy();
  expect(screen.queryByText("PERSONAL-EXACT")).toBeNull();
});

it("refuses a duplicate scope in an archive URL without falling through to regular trade details", async () => {
  mount(`/recommendations?ref=SAME%2FA&closedScope=${personalClosedScope}&closedScope=${analystClosedScope}`);
  expect(await screen.findByText("لا يوجد دليل متاح لهذا السجل من هذا الحساب.")).toBeTruthy();
  expect(getEvidence).not.toHaveBeenCalled();
  expect(traderRead).not.toHaveBeenCalled();
});
