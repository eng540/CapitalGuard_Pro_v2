import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

// Outputs E: discovery journey opens the layered record; review-selection,
// proof and minimum-return filter are hidden from the user face.
const at = "2026-12-18T09:00:00Z";
const rows = [
  { public_ref: "REC-FIRST", analyst_code: "AN-FIRST", analyst_name: "الأول", asset: "BTCUSDT",
    side: "LONG", status: "CLOSED", proof_market: "Spot", pnl_pct: 17, created_at: at, closed_at: at },
  { public_ref: "REC-SECOND", analyst_code: "AN-SECOND", analyst_name: "الثاني", asset: "ETHUSDT",
    side: "SHORT", status: "CLOSED", proof_market: "Futures", pnl_pct: -2, created_at: at, closed_at: at },
];
vi.mock("@/_core/hooks/useAuth", () => ({ useAuth: () => ({ user: { id: 71, role: "trader" }, loading: false, error: null }) }));
vi.mock("@/components/DashboardLayout", () => ({ default: ({ children }: { children: React.ReactNode }) => <div>{children}</div> }));
vi.mock("@/lib/trpc", () => ({ trpc: { capitalguard: {
  signalDiscovery: { useQuery: () => ({ data: { as_of: at, window_days: 30,
    coverage: { scope: "APPROVED_PUBLISHED_ONLY", examined_count: 2, limit: 200 }, items: rows } }) },
} } }));
import SignalDiscovery from "./SignalDiscovery";

afterEach(cleanup);

it("discovery shows every result (no winner filter) and opens records only", () => {
  render(<SignalDiscovery/>);
  expect(screen.getByText(/\+17\.00%/)).toBeTruthy();
  expect(screen.getByText(/-2\.00%/)).toBeTruthy();
  expect(screen.getAllByRole("link", { name: "سجل التوصية" })).toHaveLength(2);
  expect(screen.queryByRole("button", { name: /للمراجعة|إثبات/ })).toBeNull();
  expect(screen.queryByLabelText(/الحد الأدنى للعائد/)).toBeNull();
});
