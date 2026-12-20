import React from "react";
import {act,cleanup,fireEvent,render,screen,waitFor,within} from "@testing-library/react";
import {onlineManager,QueryClient,QueryClientProvider,useQuery} from "@tanstack/react-query";
import {afterEach,expect,it,vi} from "vitest";
import type {PublicChannelAudit} from "../../../server/channel-audit";
const {readAudit,readHistory,start} = vi.hoisted(()=>({readAudit:vi.fn(),readHistory:vi.fn(),start:vi.fn()}));
type StatusInput = {scopeKey:string;auditId?:number;compareSaved?:true;comparisonEvidence?:true};
vi.mock("@/lib/trpc",()=>({trpc:{capitalguard:{channelAudit:{
  start:{useMutation:()=>({mutateAsync:start,isPending:false})},
  publicStatus:{useQuery:(input:StatusInput,options:object)=>useQuery({queryKey:["status",input],queryFn:()=>readAudit(input),...options})},
  publicHistory:{useQuery:(input:object,options:object)=>useQuery({queryKey:["history",input],queryFn:()=>readHistory(input),...options})},
  forwardList:{useQuery:()=>({data:{forwards:[]}})},forwardStatus:{useQuery:()=>({})},
}}}}));
import {ChannelAuditEntry} from "./ChannelAuditEntry";
const account="telegram:10071";
const origin="2026-11-20T10:00:00Z", end="2026-12-10T10:00:00Z", read="2026-12-11T10:00:00Z";
function receipt(id:number, patch:Partial<PublicChannelAudit>={}) : PublicChannelAudit {
  const observed = id === 92 ? 45 : 65, denominator = observed-5, calculated = denominator-4;
  return {id,link:`https://t.me/audit_${id}`,kind:"PUBLIC_CHANNEL_PREVIEW",phase:"FINISHED",pages:1,max_pages:10,max_posts:200,read_budget_seconds:45,
    observed,observed_at:read,scope_start:origin,scope_end:end,limit_reached:false,scope_complete:true,window_hours:24,min_sample:30,min_coverage_percent:80,
    price_sources:[],report:{observed,denominator,coverage_denominator:denominator,excluded:5,non_auditable:4,fully_replayed:calculated,pending:0,
      coverage:{numerator:calculated,denominator},exclusion_reasons:{DUPLICATE_TEXT:5},non_auditable_reasons:{EDIT_MARKER_VISIBLE:4},
      sample_outcomes:{CLOSED_STOP:calculated}}, ...patch};
}
function row(id:number) {
  const audit=receipt(id);
  return {id,link:audit.link,phase:audit.phase,observed_at:read,coverage_denominator:audit.report.denominator,coverage:audit.report.coverage};
}
function fixture() {
  const client=new QueryClient({defaultOptions:{queries:{retry:false}}});
  const props={availability:"available" as const,sourceUri:"",onUseAsSource:vi.fn(),onReadDelivery:vi.fn()};
  const app=(key=account)=><QueryClientProvider client={client}><ChannelAuditEntry {...props} scopeKey={key}/></QueryClientProvider>;
  readHistory.mockImplementation(async ({scopeKey,beforeId}:{scopeKey:string;beforeId?:number})=>({limit:20,
    audits:scopeKey!==account?[]:beforeId===90?[row(89),row(88)]:[row(92),row(90)],next_before_id:beforeId===undefined?90:null}));
  readAudit.mockImplementation(async (input:StatusInput) => ({audit:input.auditId ? receipt(input.auditId) : null,
    authorization:{scopeKey:input.scopeKey,auditId:input.auditId}}));
  const view=render(app());
  return {client,view,app};
}
const open = () => fireEvent.click(screen.getByRole("button",{name:"سجل تدقيقاتي المحفوظة"}));
const select = async (id:number) => fireEvent.click(await screen.findByRole("button",{name:`اختر الإيصال ${id} للمقارنة`}));
const older = async () => fireEvent.click(await screen.findByRole("button",{name:"عرض التدقيقات الأقدم"}));
const compare = () => fireEvent.click(screen.getByRole("button",{name:"راجع الإيصالين"}));
const panel = () => within(screen.getByRole("region",{name:"مراجعة تدقيقين محفوظين"}));
const selectBoth = async () => {open();await select(92);await older();await select(89);compare();};
const pickRead = (id:number) => ({scopeKey:account,auditId:id,compareSaved:true});
afterEach(()=>{cleanup();vi.resetAllMocks();onlineManager.setOnline(true);window.history.replaceState(null,"","/historical");});

it("selects across pages, reads exact scopes in order, opens current evidence and restores the same pair and page",async()=>{
  fixture(); await selectBoth();
  await panel().findByText(/تطابق الإطار المسجّل/);
  expect(panel().getAllByRole("article").map(node=>node.getAttribute("aria-label"))).toEqual(["الإيصال الأول","الإيصال الثاني"]);
  expect(within(panel().getByRole("article",{name:"الإيصال الأول"})).getByText("36 من 40")).toBeTruthy();
  expect(within(panel().getByRole("article",{name:"الإيصال الثاني"})).getByText("56 من 60")).toBeTruthy();
  const exact=()=>readAudit.mock.calls.map(([input])=>input).filter(input=>input.compareSaved);
  expect(exact()).toEqual([pickRead(92),pickRead(89)]);
  fireEvent.click(panel().getByRole("link",{name:"فتح دليل الإيصال 89"}));
  expect(await screen.findByRole("heading",{name:"نتيجة العينة"})).toBeTruthy();
  expect(readAudit).toHaveBeenLastCalledWith({scopeKey:account,auditId:89,comparisonEvidence:true});
  fireEvent.click(screen.getByRole("link",{name:"العودة إلى نفس المقارنة"}));
  expect(await panel().findByText(/تطابق الإطار المسجّل/)).toBeTruthy();
  expect(exact()).toEqual([pickRead(92),pickRead(89),pickRead(92),pickRead(89)]);
  expect(location.search).toBe("");
  fireEvent.click(panel().getByRole("button",{name:"العودة إلى صفحة السجل"}));
  expect(await screen.findByRole("button",{name:"أزل الإيصال 89 من المقارنة"})).toBeTruthy();
  expect(readHistory).toHaveBeenLastCalledWith({scopeKey:account,beforeId:90});
  expect((await screen.findByRole("button",{name:"اختر الإيصال 88 للمقارنة"}) as HTMLButtonElement).disabled).toBe(true);
  expect(document.activeElement).toBe(screen.getByRole("button",{name:"راجع الإيصالين"}));
  expect(start).not.toHaveBeenCalled();
});

it.each(["incomplete","different","missing","bounded","unknown-budget","different-budget"])("declares a %s frame and never displays a performance comparison",async(kind)=>{
  fixture();
  readAudit.mockImplementation(async (input:StatusInput)=>{
    const selected=input.auditId;
    let audit = selected ? receipt(selected) : null;
    if (selected===89 && audit) audit = kind==="incomplete" ? {...audit,scope_complete:false,report:{...audit.report,sample_outcomes:null}}
      : kind==="different" ? {...audit,window_hours:48} : kind==="bounded" ? {...audit,limit_reached:true}
      : kind==="unknown-budget" ? {...audit,read_budget_seconds:null}
      : kind==="different-budget" ? {...audit,read_budget_seconds:12} : {...audit,scope_end:null};
    return {audit,authorization:{scopeKey:input.scopeKey,auditId:selected}};
  });
  await selectBoth();
  expect(await panel().findByText(kind === "different" || kind === "different-budget" ? /تختلف حدود العينتين/
    : kind === "unknown-budget" ? /حدود عينة أحد الإيصالين غير معروفة/ : /لا قراءة أداء مشتركة/)).toBeTruthy();
  expect(panel().queryByText(/تطابق الإطار المسجّل/)).toBeNull();
  expect(panel().getByText("56 من 60")).toBeTruthy();
  expect(panel().queryByText(/أُغلقت عند الوقف|ترتيب القنوات حسب/)).toBeNull();
  expect(start).not.toHaveBeenCalled();
});

it.each(["NOT_FOUND","FORBIDDEN","MISMATCH"])("withholds both receipts upon %s rather than rendering the successful half",async(reason)=>{
  fixture();
  readAudit.mockImplementation(async(input:StatusInput)=>{
    if (input.auditId===89 && reason!=="MISMATCH") throw Object.assign(new Error("PRIVATE-DETAIL-SHOULD-NOT-SHOW"),{data:{code:reason}});
    return {audit:input.auditId ? receipt(input.auditId===89 ? 8877 : input.auditId) : null,authorization:{scopeKey:input.scopeKey,auditId:input.auditId}};
  });
  await selectBoth();
  expect((await panel().findByRole("alert")).textContent).toMatch(/لم تُعرض أيّ من القراءتين/);
  expect(panel().queryByText(/audit_92|audit_89|audit_8877|36 من 40|PRIVATE-DETAIL/)).toBeNull();
  expect(panel().queryByRole("link")).toBeNull();
  expect(start).not.toHaveBeenCalled();
});

it("removes authorized results offline, requires a new read after reconnect, then drops the pair on account change",async()=>{
  const {view,app}=fixture(); await selectBoth();
  expect(await panel().findByText("https://t.me/audit_89")).toBeTruthy();
  act(()=>onlineManager.setOnline(false));
  expect(screen.queryByText(/audit_89|audit_92/)).toBeNull();
  expect(screen.getByRole("alert").textContent).toMatch(/لا اتصال/);
  let first:(()=>void)|undefined, second:(()=>void)|undefined;
  readAudit.mockImplementation((input:StatusInput)=>new Promise(resolve=>{
    const done=()=>resolve({audit:receipt(input.auditId!),authorization:{scopeKey:input.scopeKey,auditId:input.auditId}});
    if (input.auditId===92) first=done; else second=done;
  }));
  act(()=>onlineManager.setOnline(true));
  expect(screen.queryByText(/audit_89|audit_92/)).toBeNull();
  await waitFor(()=>expect([typeof first,typeof second]).toEqual(["function","function"]));
  act(()=>first?.());
  expect(screen.queryByText(/audit_89|audit_92/)).toBeNull();
  act(()=>second?.());
  expect(await panel().findByText("https://t.me/audit_89")).toBeTruthy();
  readAudit.mockResolvedValue({audit:null});
  view.rerender(app("telegram:10072"));
  expect(screen.getByRole("alert").textContent).toMatch(/تبدّل الحساب/);
  expect(screen.queryByText(/audit_89|audit_92/)).toBeNull();
  expect(screen.queryByRole("region",{name:"مراجعة تدقيقين محفوظين"})).toBeNull();
});


it("does not fall back to an unbound receipt if the evidence read is refused, and returns to a freshly verified pair",async()=>{
  fixture();
  readAudit.mockImplementation(async(input:StatusInput)=>{
    if (input.comparisonEvidence) throw Object.assign(new Error("PRIVATE-DO-NOT-RENDER"),{data:{code:"FORBIDDEN"}});
    return {audit:input.auditId?receipt(input.auditId):null,authorization:{scopeKey:input.scopeKey,auditId:input.auditId}};
  });
  await selectBoth();
  const openEvidence=await panel().findByRole("link",{name:"فتح دليل الإيصال 89"});
  fireEvent.click(openEvidence);
  expect(await screen.findByText(/تعذرت قراءة نتيجة التدقيق المحددة/)).toBeTruthy();
  expect(screen.queryByText(/audit_89|PRIVATE-DO-NOT-RENDER/)).toBeNull();
  expect(readAudit.mock.calls.filter(([input])=>input.auditId===89).map(([input])=>input)).toEqual([
    pickRead(89),{scopeKey:account,auditId:89,comparisonEvidence:true},
  ]);
  fireEvent.click(screen.getByRole("link",{name:"العودة إلى نفس المقارنة"}));
  expect(await panel().findByText(/تطابق الإطار المسجّل/)).toBeTruthy();
  expect(readAudit.mock.calls.filter(([input])=>input.compareSaved)).toHaveLength(4);
  expect(start).not.toHaveBeenCalled();
});
