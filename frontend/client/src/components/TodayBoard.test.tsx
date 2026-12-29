// @vitest-environment jsdom
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AnalystFace, DecisionBoard } from "./TodayBoard";

// Outputs E board guards: proximity only on a price whose own observed
// stamp is fresh (never the account wrapper's), and an analyst draft is
// resumable through the working bot review path.
let workspaceState: Record<string, unknown> = {};
vi.mock("@/lib/trpc", () => ({ trpc: { capitalguard: {
  analystWorkspace: { useQuery: () => workspaceState },
} } }));

afterEach(() => { cleanup(); vi.unstubAllGlobals(); workspaceState = {}; });

const basePosition = {
  id: 1, public_ref: "TR-1", asset: "BTCUSDT", side: "LONG", market: "Spot",
  entry: 70000, stop_loss: 69000, live_price: 69500,
  live_price_as_of: new Date().toISOString(), pnl_live_pct: 0,
  open_size_percent: 100, status: "ACTIVE", source_type: "RECOMMENDATION",
  targets: [{ price: 71000, percent: 100, hit: false }], created_at: null,
};
const position = basePosition as never;

it("announces proximity only when the price's own stamp is fresh", () => {
  vi.stubGlobal("React", React);
  const fresh = render(<DecisionBoard items={[]} positions={[position]}
    canCreate={false} readNote={null} priceAsOf={new Date().toISOString()} />);
  expect(screen.getByText(/قريب من Stop Loss/)).toBeTruthy();
  // The displayed price carries its own observation stamp and age.
  expect(screen.getByText(/رُصد .* بتوقيت عدن · عمره \d+ ثانية/)).toBeTruthy();
  fresh.unmount();

  // Fresh wrapper, old price: the wrapper never rebases the price.
  const oldPrice = { ...basePosition,
    live_price_as_of: new Date(Date.now() - 10 * 60_000).toISOString() } as never;
  const stale = render(<DecisionBoard items={[]} positions={[oldPrice]}
    canCreate={false} readNote={null} priceAsOf={new Date().toISOString()} />);
  expect(screen.queryByText(/قريب من Stop Loss/)).toBeNull();
  expect(screen.getByText(/آخر قراءة سعرية قديمة/)).toBeTruthy();
  stale.unmount();

  // Unstamped price: unavailable for proximity, however fresh the wrapper.
  const unstamped = { ...basePosition, live_price_as_of: null } as never;
  render(<DecisionBoard items={[]} positions={[unstamped]}
    canCreate={false} readNote={null} priceAsOf={new Date().toISOString()} />);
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

it("latest event shows proven event time with basis, or unproven, never save time as event time", () => {
  vi.stubGlobal("React", React);
  const pub = (latest_events: unknown[]) => ({
    public_ref: null, asset: "BTCUSDT", side: "LONG", market: "Futures",
    leverage: null, status_label: "Active", entry: "70000", stop_loss: "69000",
    remaining: null, latest_events,
  });
  workspaceState = { data: {
    timezone_label_ar: "كل الأوقات هنا بتوقيت عدن", as_of: "2026-12-29T08:00:00Z",
    drafts: [],
    publications: [
      pub([{ label_ar: "إغلاق التوصية", at: "2026-12-29T07:32:00Z",
             recorded_at: "2026-12-29T07:32:00Z", event_at: "2026-12-29T07:31:58Z",
             event_time_basis_ar: "نقطة تداول في المنصة" }]),
      pub([{ label_ar: "تحقّق الهدف 1", at: "2026-12-29T07:32:00Z",
             recorded_at: "2026-12-29T07:32:00Z", event_at: null,
             event_time_basis_ar: "وقت الحدث غير مثبت" }]),
    ],
  } };
  const { container } = render(<AnalystFace />);
  // Aden = UTC+3: proven event 10:31 with its basis, save 10:32 named;
  // the unproven plan event says so instead of dressing save time up.
  const text = container.textContent ?? "";
  expect(text).toContain("وقت الحدث");
  expect(text).toContain("10:31");
  expect(text).toContain("(نقطة تداول في المنصة)");
  expect(text).toContain("وقت الحدث غير مثبت");
  expect(text.match(/وقت الحفظ/g)).toHaveLength(2);
  expect(text.match(/10:32/g)).toHaveLength(2);
});
