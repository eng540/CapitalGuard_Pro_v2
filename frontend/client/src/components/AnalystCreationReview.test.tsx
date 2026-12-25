// @vitest-environment jsdom
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AnalystCreationReview } from "./AnalystCreationReview";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("shows entered stop/target percents beside signed preview prices and shares", () => {
  vi.stubGlobal("React", React);
  const preview = {
    asset: "BTCUSDT", market: "Futures", side: "LONG", order_type: "MARKET",
    entry: "104", stop_loss: "98.8", leverage_x: null,
    market_entry_band: { min: "103.896", max: "104.104" },
    market_slippage_pct: "0.1",
    targets: [{ price: "114.4", close_percent: 60 }, { price: "124.8", close_percent: 40 }],
    publication: { eligible_channel_count: 1, channels: [{ id: 1, title: "قناة" }] },
    notes: "", worst_case_reward_risk_ratio: "2",
    market_review_observed_at: "2026-12-19T17:00:00Z",
    market_review_expires_at: "2026-12-19T17:10:00Z",
    preview_expires_at: "2026-12-19T17:10:00Z",
    initial_lifecycle_status: "ACTIVE",
  } as never;
  render(<AnalystCreationReview preview={preview} headingRef={null} liveExact="105" delta="1"
    enteredStopPercent="5"
    enteredTargets={[{ kind: "percent", raw: "10" }, { kind: "risk", raw: "4" }]}
    onEditTerms={() => {}} onEditChannels={() => {}} />);
  expect(screen.getByText("وقف الخسارة").parentElement?.textContent).toContain("نسبة الإدخال: 5%");
  expect(screen.getByText(/هدف 1/).parentElement?.textContent).toContain("نسبة الإدخال: 10%");
  expect(screen.getByText(/هدف 1/).parentElement?.textContent).toContain("الحصة: 60%");
  expect(screen.getByText(/هدف 2/).parentElement?.textContent).toContain("مضاعف الإدخال: 4R");
});

it("signed review declares the remainder and its fate after the targets", () => {
  vi.stubGlobal("React", React);
  const preview = {
    asset: "ETHUSDT", market: "Futures", side: "SHORT", order_type: "LIMIT",
    entry: "2000", stop_loss: "2050", leverage_x: 5,
    targets: [{ price: "1950", close_percent: 25 }, { price: "1900", close_percent: 25 }],
    publication: { eligible_channel_count: 1, channels: [{ id: 1, title: "قناة" }] },
    notes: "", worst_case_reward_risk_ratio: "2",
    preview_expires_at: "2026-12-19T17:10:00Z",
    initial_lifecycle_status: "PENDING", valid_until: null,
  } as never;
  render(<AnalystCreationReview preview={preview} headingRef={null} liveExact={null} delta={null}
    onEditTerms={() => {}} onEditChannels={() => {}} />);
  expect(screen.getByText(/مجموع حصص الأهداف:/).textContent).toContain("50%");
  expect(screen.getByText(/الباقي المعلن:/).textContent).toContain("50%");
  expect(screen.getByText(/يبقى مفتوحاً بعد الأهداف/)).toBeTruthy();
});

it("signed review declares a 0.05% remainder as written, never complete", () => {
  vi.stubGlobal("React", React);
  const preview = {
    asset: "BTCUSDT", market: "Spot", side: "LONG", order_type: "LIMIT",
    entry: "47763", stop_loss: "46800", leverage_x: null,
    targets: [{ price: "48600", close_percent: 99.95 }],
    publication: { eligible_channel_count: 1, channels: [{ id: 1, title: "قناة" }] },
    notes: "", worst_case_reward_risk_ratio: "2",
    preview_expires_at: "2026-12-24T08:10:00Z",
    initial_lifecycle_status: "PENDING", valid_until: null,
  } as never;
  render(<AnalystCreationReview preview={preview} headingRef={null} liveExact={null} delta={null}
    onEditTerms={() => {}} onEditChannels={() => {}} />);
  expect(screen.getByText(/الباقي المعلن:/).textContent).toContain("0.05%");
  expect(screen.getByText(/يبقى مفتوحاً بعد الأهداف/)).toBeTruthy();
  expect(screen.queryByText(/الحصص كاملة/)).toBeNull();
});

it("a finer-than-stored share is never promised a remainder", () => {
  vi.stubGlobal("React", React);
  const preview = {
    asset: "BTCUSDT", market: "Spot", side: "LONG", order_type: "LIMIT",
    entry: "47763", stop_loss: "46800", leverage_x: null,
    targets: [{ price: "48600", close_percent: 99.999 }],
    publication: { eligible_channel_count: 1, channels: [{ id: 1, title: "قناة" }] },
    notes: "", worst_case_reward_risk_ratio: "2",
    preview_expires_at: "2026-12-24T08:10:00Z",
    initial_lifecycle_status: "PENDING", valid_until: null,
  } as never;
  render(<AnalystCreationReview preview={preview} headingRef={null} liveExact={null} delta={null}
    onEditTerms={() => {}} onEditChannels={() => {}} />);
  expect(screen.queryByText(/الباقي المعلن:/)).toBeNull();
  expect(screen.queryByText(/0\.001%/)).toBeNull();
});

it("signed review shows every weighted leg, allocation and unfunded remainder", () => {
  vi.stubGlobal("React", React);
  const preview = {
    asset: "ETHUSDT", market: "Futures", side: "LONG", order_type: "LIMIT",
    entry: "1495", stop_loss: "1400", leverage_x: 5,
    entry_plan_terms: { legs: [
      { price: "1495", price_to: null, weight: "40" },
      { price: "1480", price_to: null, weight: "35" },
      { price: "1460", price_to: null, weight: "10" }] },
    targets: [{ price: "1600", close_percent: 50 }, { price: "1700", close_percent: 50 }],
    publication: { eligible_channel_count: 1, channels: [{ id: 1, title: "قناة" }] },
    notes: "", worst_case_reward_risk_ratio: "2",
    preview_expires_at: "2026-12-19T17:10:00Z",
    initial_lifecycle_status: "PENDING", valid_until: null,
  } as never;
  render(<AnalystCreationReview preview={preview} headingRef={null} liveExact={null} delta={null}
    onEditTerms={() => {}} onEditChannels={() => {}} />);
  expect(screen.getByText(/مستوى 3/).parentElement?.textContent).toContain("1460");
  expect(screen.getByText(/مجموع حصص الدخول:/).textContent).toContain("85%");
  expect(screen.getByText(/الباقي غير الممول المعلن:/).textContent).toContain("15%");
});
