import React from "react";
import {act,cleanup,fireEvent,render,screen,waitFor,within} from "@testing-library/react";
import {onlineManager,QueryClient,QueryClientProvider,useQuery} from "@tanstack/react-query";
import {afterEach,expect,it,vi} from "vitest";
import type {CoreSignalDiscoveryItem} from "../../../server/core-adapter";
import type {ProofSelection} from "./AnalystDossier";

const {browse,prove,session} = vi.hoisted(()=>({browse:vi.fn(),prove:vi.fn(),session:{id:71,openId:"telegram:10071",role:"trader"}}));
type Read = {asset?:string;windowDays:number;minPnlPct?:number;approvedScopeOnly:true};
type Access = ProofSelection & {accountId:number};
vi.mock("@/_core/hooks/useAuth",()=>({useAuth:()=>({user:{...session},loading:false,error:null})}));
vi.mock("@/components/DashboardLayout",()=>({default:({children}:{children:React.ReactNode})=><div>{children}</div>}));
vi.mock("@/lib/trpc",()=>({trpc:{capitalguard:{
  signalDiscovery:{useQuery:(input:Read,options:object)=>useQuery({queryKey:["discover",input],queryFn:()=>browse(input),...options})},
  analystProof:{useQuery:(input:Access,options:object)=>useQuery({queryKey:["proof",input],queryFn:()=>prove(input),...options})},
}}}));
import SignalDiscovery from "./SignalDiscovery";

const at="2026-12-18T09:00:00Z";
const a:CoreSignalDiscoveryItem={public_ref:"REC-FIRST",analyst_code:"AN-FIRST",analyst_name:"الأول",asset:"BTCUSDT",side:"LONG",
  status:"CLOSED",proof_market:"Spot",pnl_pct:17,created_at:at,closed_at:at};
const b:CoreSignalDiscoveryItem={...a,public_ref:"REC-SECOND",analyst_code:"AN-SECOND",analyst_name:"الثاني",proof_market:"Futures",pnl_pct:26};
const c:CoreSignalDiscoveryItem={...a,public_ref:"REC-THIRD",analyst_code:"AN-THIRD",analyst_name:"الثالث",pnl_pct:0};
const rows=[a,b,c];
function results(input:Read,items=rows) {
  return {as_of:at,window_days:input.windowDays,coverage:{scope:"APPROVED_PUBLISHED_ONLY",examined_count:3,limit:200},items};
}
function proof(input:Access) {
  const item=rows.find(item=>item.public_ref===input.ref)!;
  return {authorization:input,report:{analyst:{code:input.code,name:item.analyst_name,bio:null},scope:{market:input.market,audience:"AUTHORIZED_PUBLISHED",outside_scope:[]},
    received:1,denominator:1,wins:1,losses:0,breakeven:0,basis_mix:{},denominator_exclusions:{},win_rate_pct:100,
    recommendations:[{ref:input.ref,proof_link:true,asset:"BTCUSDT",side:"LONG",state:"CLOSED",created_at:at,closed_at:at,result_pct:String(item.pnl_pct),basis:"WEIGHTED_EXITS",remaining_pct:null,unavailable_reason:null}]}};
}
function setup(initial=(input:Read)=>results(input)) {
  const client = new QueryClient({defaultOptions:{queries:{retry:false}}});
  browse.mockImplementation(async (input:Read)=>initial(input));
  prove.mockImplementation(async (input:Access)=>proof(input));
  const app = ()=><QueryClientProvider client={client}><SignalDiscovery/></QueryClientProvider>;
  return {app,view:render(app()),client};
}
const pick = async (name:string)=>fireEvent.click(await screen.findByRole("button",{name:`اختر ${name} للمراجعة`}));
const review = () => fireEvent.click(screen.getByRole("button",{name:"راجع الإشارتين"}));
const panel = () => within(screen.getByRole("region",{name:"قائمة مراجعة الإشارات"}));
const proofRegion = () => within(screen.getByRole("region",{name:"إثبات الإشارة المختارة"}));
const pickBoth = async()=>{await pick("REC-SECOND");await pick("REC-FIRST");review();};
const inspect = async (ref:string)=>fireEvent.click(await panel().findByRole("button",{name:`افتح إثبات الإشارة ${ref}`}));
const scoped = (ref:string) => ({ref,code:ref==="REC-FIRST"?"AN-FIRST":"AN-SECOND",market:ref==="REC-FIRST"?"Spot":"Futures",accountId:71});
afterEach(()=>{cleanup();session.id=71;session.openId="telegram:10071";session.role="trader";vi.resetAllMocks();onlineManager.setOnline(true);});

it("keeps the ordered selection, opens exact current proof, and resumes focus under precisely the same applied filters",async()=>{
  setup(); await screen.findByRole("button",{name:"اختر REC-FIRST للمراجعة"});
  fireEvent.change(screen.getByLabelText("الأصل"),{target:{value:"BTCUSDT"}});
  fireEvent.change(screen.getByLabelText("الفترة بالأيام"),{target:{value:"7"}});
  fireEvent.change(screen.getByLabelText("الحد الأدنى للعائد السعري (%)"),{target:{value:"0"}});
  fireEvent.click(screen.getByRole("button",{name:"تطبيق"}));
  const filters={asset:"BTCUSDT",windowDays:7,minPnlPct:0,approvedScopeOnly:true};
  await waitFor(()=>expect(browse).toHaveBeenLastCalledWith(filters));
  await pickBoth();
  await waitFor(()=>expect(panel().getAllByRole("button",{name:/افتح إثبات الإشارة/})).toHaveLength(2));
  expect(panel().getAllByRole("button",{name:/افتح إثبات الإشارة/}).map(element=>element.textContent)).toEqual(["افتح إثبات الإشارة REC-SECOND","افتح إثبات الإشارة REC-FIRST"]);
  expect(prove.mock.calls.map(([input])=>input)).toEqual([scoped("REC-SECOND"),scoped("REC-FIRST")]);
  await inspect("REC-FIRST");
  expect(await proofRegion().findByText("17%")).toBeTruthy();
  expect(prove).toHaveBeenLastCalledWith(scoped("REC-FIRST"));
  fireEvent.click(proofRegion().getByRole("button",{name:"العودة إلى قائمة المراجعة"}));
  const restoredProof = await panel().findByRole("button",{name:"افتح إثبات الإشارة REC-FIRST"});
  expect(document.activeElement).toBe(restoredProof);
  expect(browse).toHaveBeenLastCalledWith(filters);
  expect(prove.mock.calls.slice(-2).map(([input])=>input)).toEqual([scoped("REC-SECOND"),scoped("REC-FIRST")]);
  fireEvent.click(panel().getByRole("button",{name:"العودة إلى نتائج الاكتشاف"}));
  await waitFor(()=>expect(document.activeElement).toBe(screen.getByText("REC-FIRST").closest("article")));
  expect((screen.getByLabelText("الأصل") as HTMLInputElement).value).toBe("BTCUSDT");
  expect((screen.getByLabelText("الفترة بالأيام") as HTMLInputElement).value).toBe("7");
  expect((screen.getByLabelText("الحد الأدنى للعائد السعري (%)") as HTMLInputElement).value).toBe("0");
  expect(browse).toHaveBeenLastCalledWith(filters);
});

it.each(["lost membership","not in reread"])("leaves no row, reference, or result after %s on return",async cause=>{
  setup(); await pickBoth(); await inspect("REC-FIRST"); await proofRegion().findByText("17%");
  const before = prove.mock.calls.filter(([input])=>input.ref==="REC-FIRST").length;
  if(cause==="lost membership")prove.mockImplementation(async (input:Access)=>{
    if(input.ref==="REC-FIRST")throw Object.assign(new Error("RAW-PRIVATE-REASON"),{data:{code:"NOT_FOUND"}});
    return proof(input);
  });
  else browse.mockImplementation(async (input:Read)=>results(input,[b,c]));
  fireEvent.click(proofRegion().getByRole("button",{name:"العودة إلى قائمة المراجعة"}));
  expect(await panel().findByText(/أُزيل من القائمة/)).toBeTruthy();
  expect(await panel().findByRole("button",{name:"افتح إثبات الإشارة REC-SECOND"})).toBeTruthy();
  expect(screen.queryByText(/REC-FIRST|17.00%|RAW-PRIVATE-REASON/)).toBeNull();
  expect(prove.mock.calls.filter(([input])=>input.ref==="REC-FIRST")).toHaveLength(before+(cause==="lost membership"?1:0));
  fireEvent.click(panel().getByRole("button",{name:"العودة إلى نتائج الاكتشاف"}));
  expect(await screen.findByText("REC-SECOND")).toBeTruthy();
  expect(screen.queryByText(/REC-FIRST|17.00%/)).toBeNull();
});

it("hides a visible row when connection drops and closes the review on actor change",async()=>{
  const {view,app}=setup();await pickBoth();await inspect("REC-SECOND");
  expect(await proofRegion().findByText("26%")).toBeTruthy();
  act(()=>onlineManager.setOnline(false));
  expect(screen.queryByText("26%")).toBeNull();expect(screen.queryByText(/REC-SECOND/)).toBeNull();
  let settle:(()=>void)|undefined;
  prove.mockImplementation((input:Access)=>new Promise(resolve=>{settle=()=>resolve(proof(input));}));
  act(()=>onlineManager.setOnline(true));
  expect(screen.queryByText("26%")).toBeNull();
  await waitFor(()=>expect(settle).toBeDefined());
  session.id=72;session.openId="telegram:10072";
  view.rerender(app());
  act(()=>settle?.());
  expect(screen.queryByText("26%")).toBeNull();
  expect(screen.queryByRole("region",{name:"قائمة مراجعة الإشارات"})).toBeNull();
  expect(prove.mock.calls.every(([input])=>input.accountId===71)).toBe(true);
});

it("does not queue a signal with ambiguous coordinates nor replace the first two selection slots",async()=>{
  // The canonical projection can contain at most the confirmed examined count.
  setup(input=>({...results(input,[a,b,{...b},c]),coverage:{scope:"APPROVED_PUBLISHED_ONLY",examined_count:4,limit:200}}));
  await pick("REC-FIRST");
  expect(screen.queryByRole("button",{name:"اختر REC-SECOND للمراجعة"})).toBeNull();
  await pick("REC-THIRD");
  expect(screen.getByText(/2 من إشارتين/)).toBeTruthy();
  expect(prove).not.toHaveBeenCalled();
});
