import React from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { trpc } from "@/lib/trpc";
import { webRpcLinks } from "@/lib/web-rpc-links";

// No @/lib/trpc mock here: the real tRPC client talks to a stubbed fetch, so an
// adapter-thrown HTTP failure travels the real query boundary into the component.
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
  as_of: "2026-08-22T12:00:00Z",
  portfolio: { open_position_count: 1, positions: [{ id: 42, asset: "BTCUSDT", side: "LONG", entry: 70000, stop_loss: 69000, live_price: 70500, pnl_live_pct: 0.71, status: "ACTIVE", source_type: "RECOMMENDATION", targets: [{ price: 71000, percent: 100, hit: false }] }] },
  performance: { result_contract: { value: "1.20", availability: "MEASURED", denominator: 4, not_capital_return: true, basis_mix: { WEIGHTED_EXITS: 3, LEGACY_LAST_EXIT: 1, EXITS_INCOMPLETE: 0 }, excluded: { NO_RESULT: 2 }, counts: { winning: 3, losing: 1, breakeven: 0 }, win_rate_pct: { value: "75.00", numerator: 3, denominator: 4 } } },
  funnel: { activated: 3 },
};
const okRecs = { items: [] };

function trpcEnvelope(payload: unknown) {
  return [{ result: { data: { json: payload } } }];
}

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

  it("a failed refetch after a successful read shows the cached data flagged stale, not current", async () => {
    let fail = false;
    const queryClient = renderWithRealClient(async (url) => {
      const payload = url.includes("traderSnapshot") ? okSnap : okRecs;
      if (fail && url.includes("traderSnapshot")) return new Response("Internal Server Error", { status: 500 });
      return Response.json(trpcEnvelope(payload));
    });
    await waitFor(() => expect(screen.getAllByText(/حسب آخر تحديث/).length).toBeGreaterThan(0));
    fail = true;
    await queryClient.invalidateQueries();
    await waitFor(() => expect(screen.getByText("تعذر تحميل القراءة الحية")).toBeTruthy(), { timeout: 5000 });
    await waitFor(() => {
      expect(screen.queryByText("محفظتي الحية")).toBeNull();
      expect(screen.getAllByText(/من آخر قراءة ناجحة/).length).toBeGreaterThan(0);
    });
    expect(screen.getAllByText(/مراكز مفتوحة: 1/).length).toBeGreaterThan(0); // cached figure still shown, flagged
    expect(screen.queryByText("السعر الحي")).toBeNull();  // live-price header must not survive staleness
    expect(screen.getByText("السعر (آخر قراءة ناجحة)")).toBeTruthy();
    expect(screen.queryByText("PnL حي")).toBeNull();
    expect(screen.queryByText("CORE LIVE")).toBeNull();
    expect(screen.getByText("CORE_STALE")).toBeTruthy();  // the read-model badge tells the truth
  });
});
