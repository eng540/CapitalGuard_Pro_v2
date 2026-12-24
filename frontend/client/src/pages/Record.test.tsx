import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Route, Router } from "wouter";
import { memoryLocation } from "wouter/memory-location";
import Record from "./Record";

// Outputs E layered record: UI layer check mirrors the read response;
// only available layers are offered, body renders only on a match.
let state: Record<string, unknown>;
const useQuery = vi.fn((_input: unknown) => state);
vi.mock("@/lib/trpc", () => ({ trpc: { capitalguard: {
  recommendationRecord: { useQuery: (input: unknown) => useQuery(input) },
} } }));

const follower = {
  ok: true, layer: "follower", layer_label_ar: "سجل التوصية",
  layers_available: [{ id: "follower", label_ar: "سجل التوصية" }, { id: "trader", label_ar: "صفقتي" }],
  timezone: "Asia/Aden", timezone_label_ar: "كل الأوقات هنا بتوقيت عدن",
  record: {
    asset: "ETHUSDT", side: "SHORT", market: "Futures", leverage: "5x",
    status_label: "Active · 25% Realized", entry: "2000", stop_loss: "2020",
    targets: [{ n: 1, label: "TP1", price: "1950", share: "25%" }],
    final_target_note_ar: "حصص الأهداف مجموعها 25%؛ الباقي المعلن 75% يبقى مفتوحاً بعد الأهداف، يخضع لوقف الخسارة أو إغلاق المحلل.",
    remaining: "75%", result: { value_pct: "+1.25%", basis_ar: "المحقق على الكلي",
      remaining: "75%", costs_label_ar: "قبل الرسوم والتمويل والانزلاق — لم تُحتسب" },
    events: [{ label_ar: "تعديل وقف الخسارة", at: "2026-12-23T10:00:00Z", price: null,
      share: null, return_pct: null, is_edit: true,
      before_after: [{ field_ar: "Stop Loss", before: "2050", after: "2020" }] }],
    deleted_channel_notices: [{ text: "✅ TP1 تحقّق الهدف الأول", at: "2026-12-23T10:00:00Z" }],
    costs_label_ar: "قبل الرسوم والتمويل والانزلاق — لم تُحتسب",
  },
};

function page() {
  const memory = memoryLocation({ path: "/record/REC-ONE" });
  return render(<Router hook={memory.hook} searchHook={memory.searchHook}>
    <Route path="/record/:ref"><Record/></Route></Router>);
}

beforeEach(() => { vi.stubGlobal("React", React); state = {}; useQuery.mockClear(); });
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("renders follower layer: events, before/after, deleted notices, costs, Aden declared once", () => {
  state = { data: follower };
  page();
  expect(screen.getByText(/كل الأوقات هنا بتوقيت عدن/)).toBeTruthy();
  expect(screen.getByText("ETHUSDT")).toBeTruthy();
  expect(document.body.textContent).toContain("قبل 2050");
  expect(document.body.textContent).toContain("بعد 2020");
  expect(screen.getByText(/TP1 تحقّق الهدف الأول/)).toBeTruthy();
  expect(screen.getAllByText(/قبل الرسوم والتمويل والانزلاق/).length).toBeGreaterThan(0);
  expect(screen.getByRole("button", { name: "صفقتي" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: /الإدارة|قنواتي/ })).toBeNull();
  expect(screen.getByText(/الباقي المعلن 75% يبقى مفتوحاً بعد الأهداف/)).toBeTruthy();
});

it("never renders a body whose returned layer mismatches the request", () => {
  state = { data: { ...follower, layer: "admin" } };
  page();
  expect(screen.queryByText("ETHUSDT")).toBeNull();
});

it("refusal is one neutral Arabic answer with a way back, never distinguishing existence", () => {
  state = { data: follower };
  const view = page();
  fireEvent.click(screen.getByRole("button", { name: "صفقتي" }));
  expect(useQuery.mock.calls.at(-1)?.[0]).toEqual({ ref: "REC-ONE", layer: "trader" });
  state = { isError: true, error: { message: "upstream distinguishing text", data: { code: "NOT_FOUND" } } };
  view.rerender(<Router hook={memoryLocation({ path: "/record/REC-ONE" }).hook}>
    <Route path="/record/:ref"><Record/></Route></Router>);
  expect(screen.getByRole("alert").textContent).toContain("غير متاح لهذا الحساب أو رابطه غير صحيح");
  expect(screen.getByRole("alert").textContent).not.toContain("upstream");
});
