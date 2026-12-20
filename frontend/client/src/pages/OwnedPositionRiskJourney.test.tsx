import React from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { trpc } from "@/lib/trpc";
import { webRpcLinks } from "@/lib/web-rpc-links";
import { calculateRiskPlan } from "../../../server/capitalguard";
import type { RiskPlanInput } from "@/components/RiskPlan";
import Workspace from "./Workspace";
import superjson from "superjson";

const { session } = vi.hoisted(() => ({session:{id:71,openId:"telegram:10071"}}));
vi.mock("@/_core/hooks/useAuth", () => ({useAuth:() => ({user:{...session,role:"trader"},loading:false,error:null})}));
vi.mock("@/components/DashboardLayout", () => ({default:({children}:{children:React.ReactNode}) => <div>{children}</div>}));
vi.mock("@/components/CoreConnectionStatus", () => ({default:() => null}));
vi.mock("@/components/LiveSignalStatus", () => ({default:() => null}));

const row = {id:42,asset:"PRIVATE-PAIR",side:"LONG",market:"Spot",entry:88,stop_loss:76,source_type:"TRADER_LOG",status:"ACTIVE",
  live_price:987654,pnl_live_pct:123456,open_size_percent:27,targets:[]};
const portfolio = (position:object, asOf:unknown=new Date().toISOString()) => ({ok:true,as_of:asOf,
  user:{telegram_id:10071},authorization:{accountId:71},portfolio:{open_position_count:1,positions:[position]},funnel:{}});
const json = (value:unknown) => ({result:{data:{json:value}}});

function install(position:{side:"LONG"|"SHORT"} = {side:"LONG"}) {
  const source = {...row,...position};
  let load = async ():Promise<unknown> => portfolio(source);
  let calculate = async (input:RiskPlanInput):Promise<unknown> => calculateRiskPlan(input);
  const reads:number[] = [], inputs:RiskPlanInput[] = [], effects:string[] = [];
  vi.stubGlobal("fetch",vi.fn(async(input:string|URL|Request,init?:RequestInit) => {
    const url = new URL(String(input),"http://local.test");
    const args = JSON.parse(String(init?.body ?? url.searchParams.get("input") ?? "{}"));
    const calls = url.pathname.split("/").at(-1)!.split(",");
    const bodies = await Promise.all(calls.map(async (path,i) => {
      const envelope = url.searchParams.has("batch") ? args[i] : args;
      const arg = envelope ? superjson.deserialize<unknown>(envelope) : undefined;
      switch(path) {
        case "capitalguard.core.traderSnapshot": reads.push((arg as {accountId:number}).accountId);return json(await load());
        case "capitalguard.riskPlan": inputs.push(arg as RiskPlanInput);return json(await calculate(arg as RiskPlanInput));
        case "capitalguard.recommendations": return json({items:[]});
        case "capitalguard.myAlerts": return json({state:"unavailable"});
        default: effects.push(path);return json({});
      }
    }));
    return Response.json(url.searchParams.has("batch") ? bodies : bodies[0]);
  }));
  const query = new QueryClient({defaultOptions:{queries:{retry:false}}});
  const rpc = trpc.createClient({links:webRpcLinks()});
  const app = () => <trpc.Provider client={rpc} queryClient={query}><QueryClientProvider client={query}><Workspace/></QueryClientProvider></trpc.Provider>;
  const view = render(app());
  return {source,reads,inputs,effects,query,view,app,setLoad:(next:typeof load)=>{load=next;},setCalculation:(next:typeof calculate)=>{calculate=next;}};
}

const open = async () => fireEvent.click(await screen.findByRole("button",{name:/افتراضا مخاطر PRIVATE-PAIR/}));
const field = (name:string,value:string) => fireEvent.change(screen.getByLabelText(name),{target:{value}});
const firstName="الافتراض الأول", secondName="الافتراض الثاني";
const firstField=`الوقف اليدوي، ${firstName}`,secondField=`الوقف اليدوي، ${secondName}`;
const scope = (name:string) => within(screen.getByRole("region",{name}));
const exactValue = (target:string) => (_:string, node:Element|null) => node?.tagName === "BDI" && node.textContent === target;
const run = (name:string) => fireEvent.click(screen.getByRole("button",{name:`احسب ${name}`}));
const draft = (a:string,b:string) => {
  field("رأس المال الافتراضي","1000"); field("نسبة المخاطرة الافتراضية (%)","2");
  field("سعر الدخول الافتراضي","100"); field("الرافعة الافتراضية","2");
  field(firstField,a); field(secondField,b);
};

afterEach(() => {cleanup();onlineManager.setOnline(true);session.id=71;session.openId="telegram:10071";vi.unstubAllGlobals();});

it.each([["LONG","90","95","long"],["SHORT","110","105","short"]] as const)("runs two %s assumptions through the existing calculator and returns to the same position", async (side,a,b,expectedSide) => {
  const fixture = install({side}); await open();
  expect(scope("حقول المركز المسجّلة").getByText(/دخول مسجّل/).textContent).toContain("88");
  expect(scope("حقول المركز المسجّلة").getByText(/لقطة المركز من Core/)).toBeTruthy();
  expect((screen.getByLabelText("سعر الدخول الافتراضي") as HTMLInputElement).value).toBe("");
  expect((screen.getByLabelText("رأس المال الافتراضي") as HTMLInputElement).value).toBe("");
  expect(screen.queryByText(/987654|123456/)).toBeNull();
  draft(a,b);run(firstName);run(secondName);
  const wanted = [a,b].map(stop => ({capital:1000,riskPercent:2,entry:100,stop:Number(stop),side:expectedSide,leverage:2}));
  await waitFor(() => expect(fixture.inputs).toEqual(wanted));
  for (const [index,name] of [[0,firstName],[1,secondName]] as const) {
    const expected=calculateRiskPlan(wanted[index]);
    expect(await scope(name).findByText(exactValue(`${expected.notional} USDT`))).toBeTruthy();
    expect(scope(name).getByText(exactValue(`${expected.marginRequired} USDT`))).toBeTruthy();
    expect(scope(name).getByText(String(expected.quantity))).toBeTruthy();
  }
  expect(scope("الفرق بين الافتراضين").getByText("+2")).toBeTruthy();
  field(firstField,a==="90" ? "80" : "120");
  expect(scope(firstName).queryByText(exactValue("200 USDT"))).toBeNull();
  expect(scope(secondName).getByText(exactValue("400 USDT"))).toBeTruthy();
  expect(scope("الفرق بين الافتراضين").getByText(/احسب الافتراضين/)).toBeTruthy();
  field(firstField,a);
  expect(scope(firstName).queryByText(exactValue("200 USDT"))).toBeNull();
  fireEvent.click(screen.getByRole("button",{name:"العودة إلى مراكزي"}));
  const samePosition = await screen.findByRole("button",{name:/افتراضا مخاطر PRIVATE-PAIR/});
  expect(document.activeElement).toBe(samePosition);
  expect(screen.queryByRole("region",{name:"الفرق بين الافتراضين"})).toBeNull();
  expect(fixture.effects).toEqual([]);
  expect(fixture.reads).toEqual([71]);
  expect(fixture.inputs).toEqual(wanted);
});

it("withholds a late result after a shared input edit and rejects a stop on the wrong side", async () => {
  const f=install(); await open(); draft("90","105");
  let reply!:(value:unknown)=>void;
  f.setCalculation(input=>input.stop===90 ? new Promise(resolve=>{reply=resolve;}) : Promise.resolve(calculateRiskPlan(input)));
  run(firstName); await waitFor(()=>expect(reply).toBeDefined());
  field("رأس المال الافتراضي","1200");
  act(()=>reply(calculateRiskPlan(f.inputs[0])));
  expect(await scope(firstName).findByText(/تغيّرت المدخلات/)).toBeTruthy();
  expect(scope(firstName).queryByText(exactValue("200 USDT"))).toBeNull();
  run(secondName);
  expect((await scope(secondName).findByRole("alert")).textContent).toMatch(/اتجاه وقف الخسارة/);
  expect(scope("الفرق بين الافتراضين").queryByText(/USDT/)).toBeNull();
});

it.each(["old","missing","partial","changed","other"] as const)("does not expose the selected position or any result after a %s reread", async kind => {
  const f=install(); await open(); draft("90","95");run(firstName);
  expect(await scope(firstName).findByText(exactValue("200 USDT"))).toBeTruthy();
  const old = new Date(Date.now()-20_000).toISOString();
  f.setLoad(async()=>kind==="old" ? portfolio(f.source,old) : kind==="missing" ? portfolio(f.source,null)
    : kind==="partial" ? {...portfolio(f.source),portfolio:{open_position_count:2,positions:[f.source]}}
    : kind==="changed" ? portfolio({...f.source,stop_loss:null}) : {...portfolio(f.source), authorization:{accountId:72},user:{telegram_id:10072}});
  await f.query.invalidateQueries({queryKey:[["capitalguard","core","traderSnapshot"]]});
  await waitFor(()=>expect(screen.getByRole("alert").textContent).toMatch(/ناقصة أو قديمة|لا يتطابق المركز|لا تتوفر قراءة مركز مأذونة/));
  expect(screen.queryByText(/PRIVATE-PAIR|200 USDT|987654/)).toBeNull();
  expect(screen.queryByRole("region",{name:"حقول المركز المسجّلة"})).toBeNull();
  expect(f.inputs).toHaveLength(1);
});

it("does not restore a cached old position on reconnect, or after a different account with the same row ID", async () => {
  const f=install(); await open(); draft("90","95");run(firstName);
  expect(await scope(firstName).findByText(exactValue("200 USDT"))).toBeTruthy();
  act(()=>onlineManager.setOnline(false));
  expect(screen.queryByText(/PRIVATE-PAIR|200 USDT/)).toBeNull();
  let release!:(value:unknown)=>void;
  f.setLoad(()=>new Promise(resolve=>{release=resolve;}));
  act(()=>onlineManager.setOnline(true));
  expect(screen.queryByText(/PRIVATE-PAIR|200 USDT/)).toBeNull();
  await waitFor(()=>expect(release).toBeDefined());
  session.id=72;session.openId="telegram:10072";
  f.setLoad(async()=>portfolio(f.source)); // deliberately stale owner and same numeric ID returned for the next request
  f.view.rerender(f.app());
  await waitFor(()=>expect(f.reads).toContain(72));
  act(()=>release(portfolio(f.source)));
  expect(await screen.findByText("تعذر تحميل القراءة الحية")).toBeTruthy();
  expect(screen.queryByText(/PRIVATE-PAIR|200 USDT/)).toBeNull();
  expect(screen.queryByRole("button",{name:/افتراضا مخاطر/})).toBeNull();
});

it("does not offer assumptions for a watchlist item or an analyst signal rather than a personal position", async () => {
  const fixture = install();
  fixture.setLoad(async()=>({...portfolio(row),portfolio:{open_position_count:2,positions:[
    {...row,status:"WATCHLIST",asset:"WAITING-FIXTURE"},{...row,id:43,asset:"ADVICE-FIXTURE",source_type:"ANALYST_RECOMMENDATION"},
  ]}}));
  await screen.findByText(/افتراضا المخاطر غير متاحين/);
  expect(screen.queryByRole("button",{name:/افتراضا مخاطر/})).toBeNull();
  expect(fixture.inputs).toEqual([]);
});
