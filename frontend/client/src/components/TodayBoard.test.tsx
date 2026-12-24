// @vitest-environment jsdom
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AnalystFace, DecisionBoard } from "./TodayBoard";

// Outputs E board guards: proximity only on a fresh price read, and an
// analyst draft is resumable through the working bot review path.
let workspaceState: Record<string, unknown> = {};
vi.mock("@/lib/trpc", () => ({ trpc: { capitalguard: {
  analystWorkspace: { useQuery: () => workspaceState },
} } }));

afterEach(() => { cleanup(); vi.unstubAllGlobals(); workspaceState = {}; });

const position = {
  id: 1, public_ref: "TR-1", asset: "BTCUSDT", side: "LONG", market: "Spot",
  entry: 70000, stop_loss: 69000, live_price: 69500, pnl_live_pct: 0,
  open_size_percent: 100, status: "ACTIVE", source_type: "RECOMMENDATION",
  targets: [{ price: 71000, percent: 100, hit: false }], created_at: null,
} as never;

it("announces proximity only when the price read is fresh", () => {
  vi.stubGlobal("React", React);
  const fresh = render(<DecisionBoard items={[]} positions={[position]}
    canCreate={false} readNote={null} priceAsOf={new Date().toISOString()} />);
  expect(screen.getByText(/قريب من Stop Loss/)).toBeTruthy();
  fresh.unmount();

  render(<DecisionBoard items={[]} positions={[position]}
    canCreate={false} readNote={null}
    priceAsOf={new Date(Date.now() - 10 * 60_000).toISOString()} />);
  expect(screen.queryByText(/قريب من Stop Loss/)).toBeNull();
  expect(screen.getByText(/آخر قراءة سعرية قديمة/)).toBeTruthy();
});

it("draft card resumes through the bot draft review, not a dead read-only row", () => {
  vi.stubGlobal("React", React);
  workspaceState = { data: {
    timezone_label_ar: "كل الأوقات هنا بتوقيت عدن", as_of: "2026-12-23T10:00:00Z",
    drafts: [{ draft_id: 9, state_label_ar: "مسودة بانتظار مراجعتك — لا تُنشر إلا بعد معاينة واعتماد",
      asset: "BTCUSDT", side: "LONG", market: "Futures", entry: "70000",
      stop_loss: "69000", targets: [], created_at: "2026-12-23T09:00:00Z" }],
    publications: [],
  } };
  render(<AnalystFace />);
  const resume = screen.getByRole("link", { name: "استئناف مراجعة المسودة في البوت" });
  expect(resume.getAttribute("href")).toMatch(/^https:\/\/t\.me\//);
  expect(screen.getByText(/\/tvdrafts/)).toBeTruthy();
  // Aden is declared once on the board header, not repeated per section.
  expect(screen.queryByText(/بتوقيت عدن/)).toBeNull();
});
