import React from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { trpc } from "@/lib/trpc";
import { webRpcLinks } from "@/lib/web-rpc-links";

// No @/lib/trpc mock here: the real tRPC client talks to a stubbed fetch, so an
// adapter-thrown HTTP failure travels the real query boundary into the component.
vi.mock("@/_core/hooks/useAuth", () => ({useAuth: () => ({user:{id:71,openId:"telegram:10171",role:"trader",canCreateRecommendation:false}})}));
vi.mock("@/components/DashboardLayout", () => ({ default: ({ children }: { children: React.ReactNode }) => <main>{children}</main> }));
vi.mock("@/components/CoreConnectionStatus", () => ({ default: () => null }));
vi.mock("@/components/LiveSignalStatus", () => ({ default: () => null }));
vi.mock("@/components/finance-ui", () => ({
  KpiCard: ({ label, value, change }: { label: string; value: string; change?: string }) => <div>{label}: {value} · {change}</div>,
  SectionTitle: ({ title }: { title: string }) => <h2>{title}</h2>,
  StatusPill: ({ value }: { value: string }) => <span>{value}</span>,
}));

import Workspace from "./Workspace";

const okSnap = {
  ok: true,
  user:{telegram_id:10171}, authorization:{accountId:71},
  as_of: "2026-08-22T12:00:00Z",
  portfolio: { open_position_count: 1, positions: [{ id: 42, asset: "BTCUSDT", side: "LONG", entry: 70000, stop_loss: 69000, live_price: 70500, pnl_live_pct: 0.71, status: "ACTIVE", source_type: "RECOMMENDATION", targets: [{ price: 71000, percent: 100, hit: false }] }] },
  performance: { result_contract: { contract_version:"A1",scope:"PERSONAL_CLOSED_ACTIVATED",unit:"PRICE_RETURN_PCT",value: "1.20", availability: "MEASURED", denominator: 4, not_capital_return: true, basis_mix: { WEIGHTED_EXITS: 3, LEGACY_LAST_EXIT: 1, EXITS_INCOMPLETE: 0 }, excluded: { NO_RESULT: 2 }, counts: { winning: 3, losing: 1, breakeven: 0 }, win_rate_pct: { value: "75.00", numerator: 3, denominator: 4 } } },
  funnel: { activated: 3 },
};
const okRecs = { items: [] };

function trpcEnvelope(url: string, resultFor: (path: string) => unknown) {
  const paths = new URL(url, "http://local.test").pathname.split("/").at(-1)!.split(",");
  return paths.map(path => resultFor(path));
}
const ok = (payload: unknown) => ({result:{data:{json:payload}}});
const failed = {error:{json:{message:"Private read refused",code:-32603,data:{code:"INTERNAL_SERVER_ERROR",httpStatus:500}}}};
const restrictionReason = "عرض بيانات الحساب الخاصة مقيد حالياً بقرار المالك: صيانة مجدولة";
const restricted = {error:{json:{message:restrictionReason,code:-32003,
  data:{code:"FORBIDDEN",httpStatus:403,ownerDecision:true}}}};
const policyFailureReason = "تعذرت قراءة قيد المالك المحفوظ الآن؛ لم يُفترض فتح أو تقييد. أعد المحاولة.";
const policyFailed = {error:{json:{message:policyFailureReason,code:-32003,
  data:{code:"SERVICE_UNAVAILABLE",httpStatus:503}}}};
const codedRestrictionReason = "عرض بيانات الحساب الخاصة مقيد حالياً بقرار المالك: صيانة بسبب API_LIMIT";
const codedRestricted = {error:{json:{message:codedRestrictionReason,code:-32003,
  data:{code:"FORBIDDEN",httpStatus:403,ownerDecision:true}}}};
const codedUnmarked = {error:{json:{message:codedRestrictionReason,code:-32003,
  data:{code:"FORBIDDEN",httpStatus:403}}}};

function renderWithRealClient(fetchImpl: (url: string) => Promise<Response>) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const client = trpc.createClient({ links: webRpcLinks("/api/trpc") });
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => fetchImpl(String(input))));
  render(
    <trpc.Provider client={client} queryClient={queryClient}>
      <QueryClientProvider client={queryClient}>
        <Workspace />
      </QueryClientProvider>
    </trpc.Provider>,
  );
  return queryClient;
}

describe("Workspace real query boundary (no hook stubs)", () => {
  beforeEach(() => vi.unstubAllGlobals());
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("a server 500 from the adapter surfaces as the failure card, never fabricated zeros", async () => {
    renderWithRealClient(async () => new Response("Internal Server Error", { status: 500 }));
    await waitFor(() => expect(screen.getByText("تعذر تحميل القراءة الحية")).toBeTruthy());
    expect(screen.getByText(/لم تُعرض أي بيانات بديلة/)).toBeTruthy();
    expect(screen.queryByText(/مراكز مفتوحة: 0/)).toBeNull();
  });

  it("a refused refetch withholds the earlier private data rather than rendering a cached snapshot", async () => {
    let fail = false;
    const queryClient = renderWithRealClient(async (url) => {
      return Response.json(trpcEnvelope(url, path => {
        if (path.endsWith("traderSnapshot")) return fail ? failed : ok(okSnap);
        if (path.endsWith("myAlerts")) return ok({state:"unavailable"});
        return ok(okRecs);
      }));
    });
    await waitFor(() => expect(screen.getAllByText(/حسب آخر تحديث/).length).toBeGreaterThan(0));
    fail = true;
    await queryClient.invalidateQueries();
    await waitFor(() => expect(screen.getByText("تعذر تحميل القراءة الحية")).toBeTruthy(), { timeout: 5000 });
    expect(screen.queryByText(/مراكز مفتوحة: 1/)).toBeNull();
    expect(screen.queryByText("UT-42")).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByText(/العائد السعري يقيس تغيّر السعر/)).toBeNull();
    expect(screen.queryByText("CORE_STALE")).toBeNull();
  });

  it("withholds an older alert receipt on a failed read without hiding healthy Core snapshot data", async () => {
    let fail = false;
    const queryClient = renderWithRealClient(async url => Response.json(trpcEnvelope(url, path => {
      if (path.endsWith("myAlerts")) return fail ? failed : ok({state:"ready",read:{as_of:"2026-08-22T12:00:00Z",coverage:{limit:100},items:[{
        alert_id:5,recommendation_ref:"REC-FROM-VERIFIED-READ",detail_ref:null,asset:"BTCUSDT",side:"LONG",
        kind:"target",alert_type:"تحقّق هدف",title:"REC-FROM-VERIFIED-READ",detail:null,share:null,remaining:null,
        result_pct:null,delivery_state:"SENT",delivery_state_label:"وصل إلى تيليجرام",failed:false,
        failure_step_ar:null,created_at:null,sent_at:null,read_at:null,
      }]}});
      return ok(path.endsWith("traderSnapshot") ? okSnap : okRecs);
    })));
    await screen.findByText("REC-FROM-VERIFIED-READ");
    fail = true;
    await queryClient.invalidateQueries();
    await screen.findByText("تعذر تحميل تنبيهاتك الآن.");
    expect(screen.queryByText("REC-FROM-VERIFIED-READ")).toBeNull();
    expect(screen.getByText(/مراكز مفتوحة: 1/)).toBeTruthy();
  });

  it("a cold owner restriction shows Core's Arabic reason verbatim and no position data", async () => {
    renderWithRealClient(async url => Response.json(trpcEnvelope(url, path =>
      path.endsWith("traderSnapshot") ? restricted
        : path.endsWith("myAlerts") ? ok({state:"unavailable"}) : ok(okRecs))));
    await screen.findByText(restrictionReason);
    expect(screen.getByText("عرض بيانات الحساب مقيد بقرار المالك")).toBeTruthy();
    expect(screen.queryByText(/مراكز مفتوحة:/)).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByText(/0%/)).toBeNull();
  });

  it("restriction after a successful snapshot hides the old data, and reopening shows fresh data with no stale reason", async () => {
    let phase: "open" | "restricted" | "reopened" = "open";
    const reopenedSnap = {...okSnap, portfolio:{...okSnap.portfolio, open_position_count:0, positions:[]}};
    const queryClient = renderWithRealClient(async url => Response.json(trpcEnvelope(url, path => {
      if (path.endsWith("traderSnapshot"))
        return phase === "restricted" ? restricted : ok(phase === "open" ? okSnap : reopenedSnap);
      if (path.endsWith("myAlerts")) return ok({state:"unavailable"});
      return ok(okRecs);
    })));
    await waitFor(() => expect(screen.getByText(/مراكز مفتوحة: 1/)).toBeTruthy());
    phase = "restricted";
    await queryClient.invalidateQueries();
    await screen.findByText(restrictionReason);
    expect(screen.queryByText(/مراكز مفتوحة: 1/)).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
    phase = "reopened";
    await queryClient.invalidateQueries();
    await waitFor(() => expect(screen.getByText(/مراكز مفتوحة: 0/)).toBeTruthy(), {timeout:5000});
    expect(screen.queryByText(restrictionReason)).toBeNull();
  });

  it("an owner-decision reason containing a code-like word is shown verbatim under the restriction heading", async () => {
    renderWithRealClient(async url => Response.json(trpcEnvelope(url, path =>
      path.endsWith("traderSnapshot") ? codedRestricted
        : path.endsWith("myAlerts") ? ok({state:"unavailable"}) : ok(okRecs))));
    await screen.findByText(codedRestrictionReason);
    expect(screen.getByText("عرض بيانات الحساب مقيد بقرار المالك")).toBeTruthy();
    expect(screen.queryByText("تعذر تحميل القراءة الحية")).toBeNull();
    expect(screen.queryByText(/مراكز مفتوحة:/)).toBeNull();
  });

  it("the same code-like message without the owner-decision mark stays behind the raw-code guard", async () => {
    renderWithRealClient(async url => Response.json(trpcEnvelope(url, path =>
      path.endsWith("traderSnapshot") ? codedUnmarked
        : path.endsWith("myAlerts") ? ok({state:"unavailable"}) : ok(okRecs))));
    await waitFor(() => expect(screen.getByText("تعذر تحميل القراءة الحية")).toBeTruthy());
    expect(screen.queryByText(codedRestrictionReason)).toBeNull();
    expect(screen.queryByText("عرض بيانات الحساب مقيد بقرار المالك")).toBeNull();
  });

  it("a policy-read failure shows its declared reason as a read failure, not an owner restriction", async () => {
    renderWithRealClient(async url => Response.json(trpcEnvelope(url, path =>
      path.endsWith("traderSnapshot") ? policyFailed
        : path.endsWith("myAlerts") ? ok({state:"unavailable"}) : ok(okRecs))));
    await screen.findByText(policyFailureReason);
    expect(screen.getByText("تعذر تحميل القراءة الحية")).toBeTruthy();
    expect(screen.queryByText("عرض بيانات الحساب مقيد بقرار المالك")).toBeNull();
    expect(screen.queryByText(/مراكز مفتوحة:/)).toBeNull();
  });

  it("an empty qualified result is no measured result at denominator 0, never a 0% return", async () => {
    const emptySnap = {...okSnap, portfolio:{open_position_count:0,positions:[]},
      performance:{result_contract:{...okSnap.performance.result_contract,
        value:null,availability:"NO_RESULT",denominator:0,
        counts:{winning:0,losing:0,breakeven:0},
        win_rate_pct:{value:null,numerator:0,denominator:0}}}};
    renderWithRealClient(async url => Response.json(trpcEnvelope(url, path =>
      path.endsWith("traderSnapshot") ? ok(emptySnap)
        : path.endsWith("myAlerts") ? ok({state:"unavailable"}) : ok(okRecs))));
    await waitFor(() => expect(screen.getAllByText(/لا نتيجة مقاسة/).length).toBeGreaterThan(0));
    expect(screen.queryByText(/0%/)).toBeNull();
  });

  it("a measured 0% at denominator 2 stays a measured zero, not a failure", async () => {
    const zeroSnap = {...okSnap,
      performance:{result_contract:{...okSnap.performance.result_contract,
        value:"0.00",availability:"MEASURED",denominator:2,
        counts:{winning:1,losing:1,breakeven:0},
        win_rate_pct:{value:"50.00",numerator:1,denominator:2}}}};
    renderWithRealClient(async url => Response.json(trpcEnvelope(url, path =>
      path.endsWith("traderSnapshot") ? ok(zeroSnap)
        : path.endsWith("myAlerts") ? ok({state:"unavailable"}) : ok(okRecs))));
    await waitFor(() => expect(screen.getAllByText(/0\.00%/).length).toBeGreaterThan(0));
    expect(screen.queryByText("تعذر تحميل القراءة الحية")).toBeNull();
    expect(screen.queryByText(restrictionReason)).toBeNull();
  });

});
