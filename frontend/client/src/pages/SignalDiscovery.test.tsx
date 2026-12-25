import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import SignalDiscovery from "./SignalDiscovery";

// Outputs E face: discovery without a minimum-return filter; proof and
// comparison hidden from the user face; each card opens the layered record.
let state: Record<string, unknown>;
let currentRole = "trader";
vi.mock("@/_core/hooks/useAuth", () => ({ useAuth: () => ({ user: { id: 71, role: currentRole }, loading: false, error: null }) }));
const refetch = vi.fn();
const useQuery = vi.fn((_input: unknown) => ({ ...state, refetch }));
vi.mock("@/components/DashboardLayout", () => ({ default: ({ children }: { children: React.ReactNode }) => <main>{children}</main> }));
vi.mock("@/lib/trpc", () => ({ trpc: { capitalguard: { signalDiscovery: { useQuery: (input: unknown) => useQuery(input) } } } }));
const available = { as_of: "2026-12-18T09:00:00Z", window_days: 30, coverage: { scope: "APPROVED_PUBLISHED_ONLY", examined_count: 3, limit: 200 }, items: [] };
const row = { public_ref: "REC-ONLY", analyst_code: "AN-ONE", analyst_name: null, asset: "BTCUSDT", side: "LONG", status: "CLOSED", pnl_pct: null, created_at: null, closed_at: null };

beforeEach(() => { vi.stubGlobal("React", React); state = {}; currentRole = "trader"; refetch.mockReset(); useQuery.mockClear(); });
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("withholds unscoped rows, distinguishes failure from zero matches, retries only the read", () => {
  state = { isError: true, data: { ...available, items: [row] } };
  const view = render(<SignalDiscovery/>);
  expect(screen.getByRole("alert").textContent).toContain("تعذر تحميل الإشارات");
  expect(screen.queryByText("BTCUSDT")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "إعادة القراءة" }));
  expect(refetch.mock.calls).toEqual([[{ cancelRefetch: false }]]);
  state = { data: { ...available, coverage: { scope: "UNAVAILABLE", examined_count: null, limit: 200 } } };
  view.rerender(<SignalDiscovery/>);
  expect(screen.getByRole("alert").textContent).toContain("تعذر تحميل الإشارات");
  state = { data: available };
  view.rerender(<SignalDiscovery/>);
  expect(screen.getByText(/المطابقة: 0 من 3/)).toBeTruthy();
  expect(screen.getByText(/لا إشارات مطابقة/)).toBeTruthy();
});

it("names the denominator, shows result with costs, never invents a missing outcome", () => {
  state = { data: { ...available, items: [row, { ...row, public_ref: "REC-ZERO", pnl_pct: 0 }] } };
  render(<SignalDiscovery/>);
  expect(screen.getByText(/المطابقة: 2 من 3/)).toBeTruthy();
  expect(screen.getByText(/ليس كل السوق/)).toBeTruthy();
  expect(screen.getByText(/\+0\.00%/)).toBeTruthy();
  expect(screen.getByText(/قبل الرسوم والتمويل والانزلاق/)).toBeTruthy();
  expect(screen.queryByText("غير متاحة")).toBeNull();
  expect(screen.getAllByText("Closed").length).toBe(2);
});

it("has no minimum-return filter and applies asset/window only on submit", () => {
  state = { data: { ...available, items: [row] } };
  render(<SignalDiscovery/>);
  expect(screen.queryByLabelText(/الحد الأدنى للعائد/)).toBeNull();
  expect(screen.getByText(/بلا فلتر حد أدنى للعائد/)).toBeTruthy();
  fireEvent.change(screen.getByLabelText("الأصل"), { target: { value: " ethusdt " } });
  fireEvent.change(screen.getByLabelText("الفترة بالأيام"), { target: { value: "7" } });
  expect(screen.getByText(/لم تُطبَّق تعديلات الفلاتر/)).toBeTruthy();
  expect(useQuery.mock.calls.every(([input]) =>
    JSON.stringify(input) === JSON.stringify({ windowDays: 30, approvedScopeOnly: true }))).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "تطبيق" }));
  expect(useQuery.mock.calls.at(-1)?.[0]).toEqual({ asset: "ETHUSDT", windowDays: 7, approvedScopeOnly: true });
});

it("opens the layered record, never proof or comparison", () => {
  state = { data: { ...available, items: [row, { ...row, public_ref: "REC-FUT", asset: "ETHUSDT" }] } };
  const view = render(<SignalDiscovery/>);
  const links = screen.getAllByRole("link", { name: "سجل التوصية" });
  expect(links.map(link => link.getAttribute("href"))).toEqual(["/record/REC-ONLY", "/record/REC-FUT"]);
  expect(screen.queryByRole("link", { name: /إثبات|مقارنة/ })).toBeNull();
  currentRole = "user";
  view.rerender(<SignalDiscovery/>);
  expect(screen.queryByRole("link", { name: "سجل التوصية" })).toBeNull();
});
