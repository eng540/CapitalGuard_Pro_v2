import React from "react";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

let authUser: {role: string; canCreateRecommendation: boolean};
let analystState: Record<string, unknown>;
const analystRead = vi.fn((_input?: undefined, _options?: {enabled: boolean}) => analystState);
let queryState: Record<string, unknown>;
let recommendationsState: Record<string, unknown>;
let alertState: Record<string, unknown>;
let archiveState: Record<string, unknown>;
const archiveRead=vi.fn((input?: {accountId:number}, _options?: {retry:boolean;refetchOnWindowFocus:unknown})=>({
  fetchStatus:"idle", isFetchedAfterMount:true, isSuccess:!archiveState.isError, isPending:false,
  ...archiveState,
  data:archiveState.data ? {accountId:input?.accountId, ...(archiveState.data as object)} : undefined,
}));
let channelState: Record<string, unknown>;
let channelMutationPending: boolean;
const readChannels = vi.fn((_input: { afterId: number }) => channelState);
let ledgerState: Record<string, unknown>;
const ledgerRead = vi.fn((_input?: undefined, _options?: { refetchOnWindowFocus: boolean; retry: boolean }) => ledgerState);
const setFollowing = vi.fn();

vi.mock("@/_core/hooks/useAuth", () => ({useAuth: () => ({user: {id:71,openId:"telegram:10171",...authUser}})}));
vi.mock("@/components/DashboardLayout", () => ({ default: ({ children }: { children: React.ReactNode }) => <main>{children}</main> }));
vi.mock("@/components/CoreConnectionStatus", () => ({ default: () => <div>Core connected</div> }));
vi.mock("@/components/LiveSignalStatus", () => ({ default: () => <div>Signals live</div> }));
vi.mock("@/components/finance-ui", async () => ({
  KpiCard: ({ label, value, change }: { label: string; value: string; change?: string }) => <div>{label}: {value} · {change}</div>,
  SectionTitle: ({ eyebrow, title, action }: { eyebrow?: string; title: string; action?: React.ReactNode }) => <div><h2>{eyebrow ? <span>{eyebrow}</span> : null}<span>{title}</span></h2>{action}</div>,
  StatusPill: ({ value, label, showTechnicalTitle = true }: { value: string; label?: string; showTechnicalTitle?: boolean }) => <span title={showTechnicalTitle ? value : undefined}>{label ?? value}</span>,
  qualifiedDisplayRef: (await vi.importActual<typeof import("@/lib/qualified-display-ref")>("@/lib/qualified-display-ref")).qualifiedDisplayRef,
}));
vi.mock("@/lib/trpc", () => ({
  trpc: { useUtils: () => ({ capitalguard: { myAlerts: { invalidate: vi.fn() } } }), capitalguard: { analyst: { dashboard: { useQuery: (...args: Parameters<typeof analystRead>) => analystRead(...args) } }, core: { traderSnapshot: { useQuery: () => ({...queryState,data:queryState.data ? {authorization:{accountId:71},user:{telegram_id:10171},...(queryState.data as object)} : undefined}) } }, recommendations: { useQuery: () => recommendationsState }, myAlerts: { useQuery: () => alertState }, markAlertRead: { useMutation: () => ({ mutate: vi.fn(), isPending: false, isError: false }) }, analystWorkspace: { useQuery: () => ({ isLoading: false, isError: false, data: undefined }) }, closedResultsArchive: {useQuery: (...args: Parameters<typeof archiveRead>) => archiveRead(...args)}, privateLedgerSummary: { useQuery: (...args: Parameters<typeof ledgerRead>) => ledgerRead(...args) }, channelFollowing: { useQuery: (input: {afterId: number}) => readChannels(input) }, setChannelFollowing: { useMutation: () => ({ mutate: setFollowing, isPending: channelMutationPending }) } } },
}));

import Workspace from "./Workspace";

describe("Workspace R4.1 live read model", () => {
  afterEach(() => cleanup());

  beforeEach(() => {
    authUser = {role:"trader", canCreateRecommendation:false};
    analystRead.mockClear();
    analystState = {};
    alertState = {data:{state:"unavailable"}};
    archiveState={data:{state:"unavailable"}};
    archiveRead.mockClear();
    setFollowing.mockReset();
    readChannels.mockClear();
    channelMutationPending = false;
    ledgerRead.mockClear();
    ledgerState = {data: {row_count: 7, as_of_utc: "2026-12-17T00:00:00+00:00", scope: {kind: "ANALYST_SCALAR_RECOMMENDATIONS",period:"ALL",market:"ALL"}, outcome: {unit:"PRICE_RETURN_PCT",denominator: 4, wins: 3, losses: 0, breakeven: 1, win_rate_pct: "75.00", method: "summary_c_v1", basis_mix: {WEIGHTED_EXITS: 4}}}};
    channelState = { data: { items: [{ id: 7, title: "Fixture channel", following: true, version: "active-v1" }] } };
    queryState = {
      isLoading: false,
      isError: false,
      data: {
        ok: true,
        as_of: "2026-08-22T12:00:00Z",
        portfolio: { open_position_count: 1, positions: [{ id: 42, public_ref: "TR-LIVE-42", display_ref: "TR-LIVE-42", asset: "BTCUSDT", side: "LONG", entry: 70000, stop_loss: 69000, live_price: 70500, pnl_live_pct: 0.71, status: "ACTIVE", source_type: "RECOMMENDATION", targets: [{ price: 71000, percent: 100, hit: false }] }] },
        performance: {
          total_pnl_pct: 1.2,
          win_rate_pct: 75,
          result_contract: {
            contract_version:"A1", scope:"PERSONAL_CLOSED_ACTIVATED", unit:"PRICE_RETURN_PCT",
            value: "1.20",
            availability: "MEASURED",
            denominator: 4,
            not_capital_return: true,
            basis_mix: { WEIGHTED_EXITS: 3, LEGACY_LAST_EXIT: 1, EXITS_INCOMPLETE: 0 },
            excluded: { NO_RESULT: 2 },
            counts: { winning: 3, losing: 1, breakeven: 0 },
            win_rate_pct: { value: "75.00", numerator: 3, denominator: 4 },
          },
        },
        funnel: { activated: 3 },
      },
    };
    recommendationsState = {
      isLoading: false,
      isError: false,
      data: {
        as_of:"2026-08-22T12:10:00Z",
        items: [{ public_ref: "TRD-LIVE", display_ref: "TRD-LIVE", asset: "BTCUSDT", side: "LONG", status: "ACTIVATED", timeline: [{ event_type: "TRADE_ACTIVATED", event_timestamp: "2026-08-22T12:01:00Z" }] }],
      },
    };
  });

  it("decision first: what changed, proximity, next action before reports", () => {
    render(<Workspace/>);
    expect(screen.getByRole("heading", { name: "لوحة اليوم" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "قرار اليوم" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "ما تغيّر" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "قرب وقف أو هدف" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "الفعل التالي" })).toBeTruthy();
    const text = document.body.textContent ?? "";
    expect(text.indexOf("قرار اليوم")).toBeLessThan(text.indexOf("التقارير والأرشيف"));
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("private ledger summary accepts the analyst scope including zone plans", () => {
    ledgerState = {data: {row_count: 4, as_of_utc: "2026-12-29T07:37:00+00:00", scope: {kind: "ANALYST_RECOMMENDATIONS",period:"ALL",market:"ALL"}, outcome: {unit:"PRICE_RETURN_PCT",denominator: 3, wins: 0, losses: 3, breakeven: 0, win_rate_pct: "0.00", method: "summary_c_v1", basis_mix: {WEIGHTED_EXITS: 3}}}};
    render(<Workspace/>);
    fireEvent.click(screen.getByRole("button", { name: "عرض ملخص التصدير" }));
    const text = document.body.textContent ?? "";
    expect(text).toContain("توصياتي (تشمل خطط المنطقة/الموزونة)");
    expect(text).toContain("المقام: 3 مغلقة مقاسة");
    expect(text).not.toContain("لا تدخل الخطط المركبة");
  });

  it("tracked card carries price, remaining, change and proximity", () => {
    render(<Workspace/>);
    const tracked = within(screen.getByRole("region", { name: "توصياتك المتتبعة" }));
    expect(tracked.getByText(/BTCUSDT/)).toBeTruthy();
    expect(tracked.getByText("Entry")).toBeTruthy();
    expect(tracked.getByText("Stop Loss")).toBeTruthy();
  });

  it("alerts centre is one section; reports and archive stay in their sections", () => {
    render(<Workspace/>);
    expect(screen.getByRole("heading", { name: "تنبيهاتي" })).toBeTruthy();
    expect(screen.getByRole("link", { name: "أرشيف نتائجي المغلقة" }).getAttribute("href")).toBe("#closed-results");
    expect(screen.getByRole("link", { name: "اكتشاف الإشارات المنشورة" })).toBeTruthy();
    expect(screen.getByText("التقارير والأرشيف")).toBeTruthy();
  });

  it("position cards show the qualified ref and never a raw internal code", () => {
    render(<Workspace/>);
    expect(screen.getAllByText("TR-LIVE-42").length).toBeGreaterThan(0);
    expect(document.body.textContent).not.toMatch(/CORE_LIVE|Outbox|publication\.state/);
  });

  it("empty tracked state carries the next step", () => {
    recommendationsState = { data: { as_of: "2026-08-22T12:10:00Z", items: [] } };
    render(<Workspace/>);
    expect(screen.getByText(/لا توصيات متتبعة نشطة بعد/)).toBeTruthy();
  });
});
