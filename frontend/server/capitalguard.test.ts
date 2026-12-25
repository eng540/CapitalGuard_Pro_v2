import { afterEach, describe, expect, it, vi } from "vitest";
import type {TrpcContext} from "./_core/context";
import { calculateRiskPlan, capitalguardRouter } from "./capitalguard";

describe("calculateRiskPlan", () => {
  it("calculates a bounded long position from capital and stop distance", () => {
    const result = calculateRiskPlan({ capital: 10_000, riskPercent: 1, entry: 70_000, stop: 69_500, side: "long" });
    expect(result).toMatchObject({ valid: true, reason: "RISK_PLAN_READY", riskAmount: 100, quantity: 0.2, notional: 14000, leverage: 1, marginRequired: 14000 });
  });

  it("uses an explicit risk amount when supplied", () => {
    const result = calculateRiskPlan({ capital: 10_000, riskPercent: 1, riskAmount: 50, entry: 70_000, stop: 69_500, side: "long" });
    expect(result.riskAmount).toBe(50);
    expect(result.quantity).toBe(0.1);
  });

  it("rejects a stop that invalidates short-side risk direction", () => {
    const result = calculateRiskPlan({ capital: 10_000, riskPercent: 1, entry: 70_000, stop: 69_500, side: "short" });
    expect(result.valid).toBe(false);
    expect(result.reason).toBe("STOP_DIRECTION_INVALID");
  });
});


describe("personal alert RPC", () => {
  afterEach(() => { vi.unstubAllEnvs(); vi.unstubAllGlobals(); });
  const fixture = { ok:true, schema_version:"personal-alerts.2", as_of:"2026-12-19T05:00:00+00:00",
    timezone:"Asia/Aden", timezone_label_ar:"كل الأوقات في تنبيهاتي بتوقيت عدن",
    coverage:{scope:"ACCOUNT_PRIVATE_NOTICES",limit:100,order:"CREATED_DESC_STABLE",read_receipt_available:true},
    items:[{alert_id:9,recommendation_ref:"REC-LAB-A",detail_ref:"USR-LAB/T-1",record_layer:"trader",asset:"ETHUSDT",side:"SHORT",
      kind:"target",alert_type:"تحقّق هدف",title:"✅ TP1 تحقّق الهدف",detail:null,share:"25%",remaining:"75%",
      result_pct:"+1.25%",delivery_state:"SENT",delivery_state_label:"وصل إلى تيليجرام",failed:false,
      failure_step_ar:null,created_at:"2026-12-19T01:00:00+00:00",sent_at:null,read_at:null, telegram_channel_id:71}]};

  function caller(openId: string | null) {
    const setHeader = vi.fn();
    const context = {req:{headers:{"x-capitalguard-alert-actor":"99"}}, res:{setHeader}, user:openId ? {role:"trader",openId} : null} as unknown as TrpcContext;
    return {myAlerts: capitalguardRouter.createCaller(context).myAlerts, setHeader};
  }

  function core(response: unknown, status = 200) {
    vi.stubEnv("CAPITALGUARD_CORE_BASE_URL","https://core.example");
    vi.stubEnv("CAPITALGUARD_CORE_API_KEY","fixture-service-key");
    const fetch = vi.fn(async (_url: string, _init?: RequestInit) => Response.json(response,{status}));
    vi.stubGlobal("fetch",fetch);
    return fetch;
  }

  it("takes actor from the signed session only, preserves the contract and strips internal fields", async () => {
    const fetch = core(fixture);
    const a = caller("telegram:71");
    const b = caller("telegram:72");
    const result = await a.myAlerts();
    await b.myAlerts();
    expect(a.setHeader).toHaveBeenCalledWith("Cache-Control","private, no-store");
    expect(result).toMatchObject({state:"ready",read:{items:[{detail_ref:"USR-LAB/T-1",read_at:null,delivery_state:"SENT"}]}});
    expect(JSON.stringify(result)).not.toContain("telegram_channel_id");
    expect(fetch.mock.calls.map(([url,init])=>[url,new Headers(init?.headers).get("X-CapitalGuard-Alert-Actor"),init?.body])).toEqual([
      ["https://core.example/api/webapp/read-models/trader/71/alerts","71",undefined],
      ["https://core.example/api/webapp/read-models/trader/72/alerts","72",undefined],
    ]);
    await expect(a.myAlerts({ actorTelegramId:72 } as never)).rejects.toMatchObject({code:"BAD_REQUEST"});
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("refuses absent or malformed bound identity in Arabic and never reaches Core", async () => {
    const fetch = core(fixture);
    await expect(caller(null).myAlerts()).rejects.toMatchObject({code:"UNAUTHORIZED",message:expect.stringContaining("التحقق")});
    await expect(caller("oauth:71").myAlerts()).rejects.toMatchObject({code:"FORBIDDEN",message:expect.stringContaining("التحقق")});
    expect(fetch).not.toHaveBeenCalled();
  });

  it("distinguishes unavailable transport, gate pause, identity refusal and bad payload", async () => {
    const {myAlerts} = caller("telegram:71");
    core({detail:"Not found"},404);
    await expect(myAlerts()).resolves.toEqual({state:"unavailable"});
    core({detail:{code:"WEB_PERSONAL_READS_PAUSED",message:"قراءة بيانات الحساب الخاصة مقيدة حالياً بقرار المالك: صيانة"}},503);
    await expect(myAlerts()).resolves.toEqual({state:"unavailable",reason:"قراءة بيانات الحساب الخاصة مقيدة حالياً بقرار المالك: صيانة"});
    core({detail:{code:"ALERT_ACTOR_REQUIRED"}},403);
    await expect(myAlerts()).rejects.toMatchObject({code:"FORBIDDEN",message:expect.stringContaining("التحقق")});
    core({detail:"Timeout"},503);
    await expect(myAlerts()).rejects.toMatchObject({code:"INTERNAL_SERVER_ERROR",message:expect.stringContaining("تحميل")});
    core({...fixture,items:[{...fixture.items[0],failed:true}]});
    await expect(myAlerts()).rejects.toMatchObject({code:"INTERNAL_SERVER_ERROR"});
  });
});


describe("closed-results archive RPC", () => {
  afterEach(() => { vi.unstubAllEnvs();vi.unstubAllGlobals(); });
  const read={ok:true,schema_version:"closed-results-archive.1",as_of:"2026-12-19T05:01:00Z",coverage:{order:"CLOSED_DESC_UNTIMED_LAST",limit_per_scope:40},reports:[{scope:"PERSONAL_CLOSED_TRADES",unit:"PRICE_RETURN_PCT",closed_count:0,denominator:0,has_more:false,basis_mix:{},items:[]}]};
  function caller(openId: string | null) {
    const setHeader=vi.fn();
    const c={req:{headers:{"x-capitalguard-archive-actor":"99"}},res:{setHeader},user:openId ? {role:"trader",openId,id:112}:null} as unknown as TrpcContext;
    const caller = capitalguardRouter.createCaller(c);
    return {closedResultsArchive:caller.closedResultsArchive, closedResultEvidence:caller.closedResultEvidence,setHeader};
  }
  function core(body: unknown,status=200) {
    vi.stubEnv("CAPITALGUARD_CORE_BASE_URL","https://core.example");vi.stubEnv("CAPITALGUARD_CORE_API_KEY","fixture-key");
    const fetch=vi.fn(async(_url:string,_init?:RequestInit)=>Response.json(body,{status}));vi.stubGlobal("fetch",fetch);return fetch;
  }
  it("binds only the signed actor, refuses forged input, and has no cache", async()=>{
    const fetch=core(read);
    const client=caller("telegram:71");
    expect(await client.closedResultsArchive()).toEqual({state:"ready",read});
    expect(client.setHeader).toHaveBeenCalledWith("Cache-Control","private, no-store");
    const [url,req]=fetch.mock.calls[0];
    expect(url).toBe("https://core.example/api/webapp/read-models/trader/71/closed-results");
    expect(new Headers(req?.headers).get("x-capitalguard-archive-actor")).toBe("71");
    await expect(client.closedResultsArchive({actorTelegramId:99} as never)).rejects.toMatchObject({code:"BAD_REQUEST"});
    await expect(caller(null).closedResultsArchive()).rejects.toMatchObject({code:"UNAUTHORIZED"});
    await expect(caller("oauth:71").closedResultsArchive()).rejects.toMatchObject({code:"FORBIDDEN",message:expect.stringContaining("التحقق")});
    expect(fetch).toHaveBeenCalledTimes(1);
  });
  it("revalidates account-bound archive reads and forwards only an exact scoped evidence reference",async()=>{
    const client=caller("telegram:71");
    const fetch=core(read);
    await expect(client.closedResultsArchive({accountId:999})).rejects.toMatchObject({code:"FORBIDDEN"});
    expect(fetch).not.toHaveBeenCalled();
    await expect(client.closedResultsArchive({accountId:112})).resolves.toEqual({state:"ready",read,accountId:112});
    const data={ok:true,schema_version:"closed-result-evidence.1",as_of:read.as_of,scope:"PERSONAL_CLOSED_TRADES",
      row:{public_ref:"TRD-A/B",detail_ref:"TRD-A/B",asset:"OWNED-ONLY",market:"Spot",closed_at:read.as_of,value:"0.00",basis:"WEIGHTED_EXITS",coverage:"WEIGHTED_COMPLETE",reason:null},events:[],has_more_events:false};
    const evidenceFetch=core(data);
    const inputs={scope:"PERSONAL_CLOSED_TRADES",ref:"TRD-A/B",accountId:112} as const;
    await expect(client.closedResultEvidence({...inputs,accountId:113})).rejects.toMatchObject({code:"FORBIDDEN"});
    expect(evidenceFetch).not.toHaveBeenCalled();
    await expect(client.closedResultEvidence(inputs)).resolves.toEqual({read:data,authorization:inputs});
    const [url,req]=evidenceFetch.mock.calls[0];
    expect(url).toBe("https://core.example/api/webapp/read-models/trader/71/closed-results?scope=PERSONAL_CLOSED_TRADES&ref=TRD-A%2FB");
    expect(new Headers(req?.headers).get("x-capitalguard-archive-actor")).toBe("71");
    expect(req?.cache).toBe("no-store");
    core({...data,scope:"OWN_ANALYST_CLOSED_RECOMMENDATIONS"});
    await expect(client.closedResultEvidence(inputs)).rejects.toMatchObject({code:"SERVICE_UNAVAILABLE"});
    for (const status of [403,404]) {
      core({detail:"RAW-PRIVATE-REF"},status);
      await expect(client.closedResultEvidence(inputs)).rejects.toMatchObject({code:"NOT_FOUND",message:"لا يوجد دليل متاح لهذا السجل من هذا الحساب."});
    }
  });
  it("does not treat a gate, invalid scope or unmatched identity as an empty result",async()=>{
    const loader=caller("telegram:71").closedResultsArchive;
    core({detail:{code:"WEB_PERSONAL_READS_PAUSED",message:"قراءة بيانات الحساب الخاصة مقيدة حالياً بقرار المالك: صيانة"}},503);
    await expect(loader()).resolves.toEqual({state:"unavailable",reason:"قراءة بيانات الحساب الخاصة مقيدة حالياً بقرار المالك: صيانة"});
    core({detail:{code:"CLOSED_RESULTS_ACTOR_REQUIRED"}},403);
    await expect(loader()).rejects.toMatchObject({code:"FORBIDDEN",message:expect.stringContaining("التحقق")});
    core({...read,reports:[{...read.reports[0],unit:"CAPITAL_RETURN"}]});
    await expect(loader()).rejects.toMatchObject({code:"INTERNAL_SERVER_ERROR"});
  });
});
