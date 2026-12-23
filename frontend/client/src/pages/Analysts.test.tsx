import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Route, Router } from "wouter";
import { memoryLocation } from "wouter/memory-location";

// Outputs E face: analyst directory + dossier with record links; comparison
// and proof hidden from the user face (engines/routes stay internal).
let analystsState: Record<string, unknown>;
let dossierState: Record<string, unknown>;
let actorId: number | null;
vi.mock("@/_core/hooks/useAuth", () => ({ useAuth: () => ({ user: actorId == null ? null : { id: actorId, role: "trader" }, loading: false, error: null }) }));
vi.mock("@/components/DashboardLayout", () => ({ default: ({ children }: { children: React.ReactNode }) => <main>{children}</main> }));
vi.mock("@/components/finance-ui", () => ({ SectionTitle: ({ title }: { title: string }) => <h2>{title}</h2> }));
vi.mock("@/lib/trpc", () => ({ trpc: { capitalguard: {
  discoverAnalysts: { useQuery: () => analystsState },
  analystDossier: { useQuery: () => dossierState },
  analystProof: { useQuery: () => ({}) },
} } }));
import Analysts from "./Analysts";
import AnalystDossier from "./AnalystDossier";

const scope = { market: "Futures", days: 30, created_from_utc: "2026-11-17T00:00:00Z", created_through_utc: "2026-12-17T00:00:00Z", audience: "AUTHORIZED_PUBLISHED", method: "summary_c_v1", outside_scope: ["NATIVE_PAPER"] };
const info = { code: "AN-1", name: "الأول", bio: null, own: false };
const row = { ref: "REC-ONE", proof_link: true, asset: "BTCUSDT", side: "LONG", state: "CLOSED",
  created_at: scope.created_from_utc, remaining_pct: "0", result_pct: "2.5", basis: "WEIGHTED_EXITS", unavailable_reason: null };

describe("analyst directory and dossier face", () => {
  afterEach(cleanup);
  beforeEach(() => {
    actorId = 71;
    analystsState = { data: { items: [] } };
    dossierState = {};
  });

  it("renders explicit empty and read errors without substitute figures", () => {
    const view = render(<Analysts/>);
    expect(screen.getByText(/لا ملفات محللين متاحة لهذا الحساب بعد/)).toBeTruthy();
    analystsState = { isError: true };
    view.rerender(<Analysts/>);
    expect(screen.getByRole("alert").textContent).toMatch(/تعذرت قراءة/);
  });

  it("lists analysts to their dossiers with no comparison face", () => {
    analystsState = { data: { items: [info, { ...info, code: "AN-2", name: "الثاني" }] } };
    render(<Analysts/>);
    expect(screen.getAllByRole("link", { name: "عرض الملف" })).toHaveLength(2);
    expect(screen.queryByText(/مقارنة/)).toBeNull();
    expect(screen.queryByText(/إثبات/)).toBeNull();
  });

  it("dossier rows open the layered record with result and costs phrase", () => {
    dossierState = { isSuccess: true, isFetchedAfterMount: true, fetchStatus: "idle",
      data: { authorization: { accountId: 71, code: "AN-1", market: "Futures", days: 30 },
        report: { analyst: info, scope, received: 1, denominator: 1, wins: 1, losses: 0, breakeven: 0,
          win_rate_pct: 100, basis_mix: {}, denominator_exclusions: {}, recommendations: [row] } } };
    const memory = memoryLocation({ path: "/analysts/AN-1?market=Futures&days=30" });
    render(<Router hook={memory.hook} searchHook={memory.searchHook}>
      <Route path="/analysts/:code"><AnalystDossier/></Route></Router>);
    const link = screen.getByRole("link", { name: "سجل التوصية" });
    expect(link.getAttribute("href")).toBe("/record/REC-ONE");
    expect(screen.queryByText(/رابط الإثبات/)).toBeNull();
    expect(screen.getByText(/Result/)).toBeTruthy();
    expect(screen.getAllByText(/قبل الرسوم والتمويل والانزلاق/).length).toBeGreaterThan(0);
    expect(screen.queryByText("summary_c_v1")).toBeNull();
  });
});
