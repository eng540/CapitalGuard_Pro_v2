import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { AnalystScopedReport } from "../../../server/core-adapter";
import { AnalystScopedMetrics, wilson95 } from "./AnalystScopedMetrics";

const report: AnalystScopedReport = {
  analyst: { code: "AN-LAB", name: "محلل تجريبي", bio: null },
  scope: { market: "Futures", days: 90, audience: "AUTHORIZED_PUBLISHED", method: "summary_c_v1", created_from_utc: "2026-09-19", created_through_utc: "2026-12-18", unit: "PRICE_RETURN_PCT", outside_scope: [] },
  received: 42, denominator: 30, wins: 18, losses: 10, breakeven: 2, win_rate_pct: 60,
  basis_mix: {}, denominator_exclusions: { active: 12 },
};

afterEach(cleanup);

it("calculates the two-sided 95% Wilson interval from counts", () => {
  const interval = wilson95(18, 30);
  expect(interval?.lower).toBeCloseTo(0.4232036, 7);
  expect(interval?.upper).toBeCloseTo(0.7540937, 7);
  expect(wilson95(0, 30)?.lower).toBeCloseTo(0);
  expect(wilson95(30, 30)?.upper).toBeCloseTo(1);
  expect(wilson95(31, 30)).toBeNull();
});

it("shows the raw result at 29 but does not show a confidence interval until 30", () => {
  const { rerender } = render(<AnalystScopedMetrics report={{ ...report, denominator: 29, wins: 17, win_rate_pct: 58.62 }} showWinRateConfidence/>);
  expect(screen.getByText("58.62%")).toBeTruthy();
  expect(screen.getByText(/حُسبت النتائج من 29 توصية مغلقة/)).toBeTruthy();
  expect(screen.getByText("العينة غير كافية للحكم بعد")).toBeTruthy();
  expect(screen.queryByText(/مدى تقدير نسبة الفوز/)).toBeNull();

  rerender(<AnalystScopedMetrics report={report} showWinRateConfidence/>);
  expect(screen.getByText("60%")).toBeTruthy();
  expect(screen.getByText(/حُسبت النتائج من 30 توصية مغلقة/)).toBeTruthy();
  expect(screen.getByText(/رابحة 18 من 30/)).toBeTruthy();
  expect(screen.getByText("42%–75%")).toBeTruthy(); // Uses the exposed 30, not 42 received, or 28 non-breakeven.
  expect(screen.queryByText("العينة غير كافية للحكم بعد")).toBeNull();
});

it("shows zero measured recommendations rather than a 0% rate, even if a rate arrives with zero denominator", () => {
  render(<AnalystScopedMetrics report={{ ...report, denominator: 0, wins: 0, losses: 0, breakeven: 0, win_rate_pct: 0 }} showWinRateConfidence/>);
  expect(wilson95(0, 0)).toBeNull();
  expect(screen.getByText(/حُسبت النتائج من 0 توصية مغلقة/)).toBeTruthy();
  expect(screen.getByText(/نسبة الفوز غير متاحة/)).toBeTruthy();
  expect(screen.getByText("العينة غير كافية للحكم بعد")).toBeTruthy();
  expect(screen.queryByText("0%")).toBeNull();
  expect(screen.queryByText(/مدى تقدير نسبة الفوز/)).toBeNull();
});

it("keeps a real 0% when the sample has measured outcomes and no wins", () => {
  render(<AnalystScopedMetrics report={{ ...report, wins: 0, losses: 30, breakeven: 0, win_rate_pct: 0 }} showWinRateConfidence/>);
  expect(screen.getByText("0%")).toBeTruthy();
  expect(screen.getByText("0%–11%")).toBeTruthy();
});

it("does not add the dossier confidence display to the existing comparison or proof metrics", () => {
  const { rerender } = render(<AnalystScopedMetrics report={report} comparison/>);
  expect(screen.getByText("60%")).toBeTruthy();
  expect(screen.queryByText(/مدى تقدير نسبة الفوز/)).toBeNull();
  rerender(<AnalystScopedMetrics report={{ ...report, denominator: 1, wins: 1, win_rate_pct: 100 }}/>);
  expect(screen.getByText("100%")).toBeTruthy();
  expect(screen.queryByText("العينة غير كافية للحكم بعد")).toBeNull();
});


it("requires a valid measured sample and rate even in direct proof mode without a confidence badge", () => {
  const read = (denominator: number, win_rate_pct: number) => ({ ...report, denominator, wins: 0,
    losses: denominator > 0 ? denominator : 0, breakeven: 0, win_rate_pct });
  const { rerender } = render(<AnalystScopedMetrics report={read(0, 0)}/>);
  expect(screen.getByText(/حُسبت النتائج من 0 توصية مغلقة/)).toBeTruthy();
  expect(screen.getByText(/نسبة الفوز غير متاحة/)).toBeTruthy();
  expect(screen.queryByText("0%")).toBeNull();
  rerender(<AnalystScopedMetrics report={{ ...read(0, 0), denominator: undefined as unknown as number }}/>);
  expect(screen.getByText(/حجم عينة التوصيات المغلقة القابلة للقياس: غير متاح/)).toBeTruthy();
  expect(screen.queryByText("0%")).toBeNull();
  for (const invalid of [NaN, Infinity, -1, 101]) {
    rerender(<AnalystScopedMetrics report={read(1, invalid)}/>);
    expect(screen.getByText(/نسبة الفوز غير متاحة/)).toBeTruthy();
    expect(screen.queryByText(`${invalid}%`)).toBeNull();
  }
  rerender(<AnalystScopedMetrics report={read(1, 0)}/>);
  expect(screen.getByText("0%")).toBeTruthy();
  expect(screen.getByText(/رابحة 0 من 1/)).toBeTruthy();
  expect(screen.queryByText(/مدى تقدير نسبة الفوز/)).toBeNull();
});
