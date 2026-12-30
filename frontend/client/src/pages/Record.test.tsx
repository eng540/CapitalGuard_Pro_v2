import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Route, Router } from "wouter";
import { memoryLocation } from "wouter/memory-location";
import Record from "./Record";
import { TelegramLaunchGate, type LaunchGate } from "@/components/TmaBridge";

// Outputs E layered record: UI layer check mirrors the read response;
// only available layers are offered, body renders only on a match.
let state: Record<string, unknown>;
const useQuery = vi.fn((_input: unknown, _options?: unknown) => state);
vi.mock("@/lib/trpc", () => ({ trpc: { capitalguard: {
  recommendationRecord: { useQuery: (input: unknown, options?: unknown) => useQuery(input, options) },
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
    notes: "سبب الدخول: كسر الدعم مع إعادة اختبار ناجحة",
    deleted_channel_notices: [{ text: "✅ TP1 تحقّق الهدف الأول", at: "2026-12-23T10:00:00Z" }],
    costs_label_ar: "قبل الرسوم والتمويل والانزلاق — لم تُحتسب",
  },
};

const verifiedGate: LaunchGate = { state: "verified", actor: "telegram:101" };
function gated(node: React.ReactNode, gate: LaunchGate = verifiedGate) {
  return <TelegramLaunchGate.Provider value={gate}>{node}</TelegramLaunchGate.Provider>;
}
function page(gate: LaunchGate = verifiedGate) {
  const memory = memoryLocation({ path: "/record/REC-ONE" });
  return render(gated(<Router hook={memory.hook} searchHook={memory.searchHook}>
    <Route path="/record/:ref"><Record/></Route></Router>, gate));
}

beforeEach(() => { vi.stubGlobal("React", React); state = {}; useQuery.mockReset(); useQuery.mockImplementation(() => state); });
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
  expect(screen.getByText("ملاحظات المحلل")).toBeTruthy();
  expect(screen.getByText(/كسر الدعم مع إعادة اختبار ناجحة/)).toBeTruthy();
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
  view.rerender(gated(<Router hook={memoryLocation({ path: "/record/REC-ONE" }).hook}>
    <Route path="/record/:ref"><Record/></Route></Router>));
  expect(screen.getByRole("alert").textContent).toContain("غير متاح لهذا الحساب أو رابطه غير صحيح");
  expect(screen.getByRole("alert").textContent).not.toContain("upstream");
});

const trader = {
  ...follower, layer: "trader", layer_label_ar: "صفقتي",
  layers_available: [{ id: "trader", label_ar: "صفقتي" }],
};
const neutralRefusal = {
  isError: true,
  error: { message: "upstream distinguishing text", data: { code: "NOT_FOUND" } },
};

it("honours an explicit trader layer in the link", () => {
  useQuery.mockImplementation((input: unknown) =>
    (input as { layer: string }).layer === "trader" ? { data: trader } : neutralRefusal);
  const memory = memoryLocation({ path: "/record/REC-ONE?layer=trader" });
  render(gated(<Router hook={memory.hook} searchHook={memory.searchHook}>
    <Route path="/record/:ref"><Record/></Route></Router>));
  expect(useQuery.mock.calls[0]?.[0]).toEqual({ ref: "REC-ONE", layer: "trader" });
  expect(screen.getByText("ETHUSDT")).toBeTruthy();
  expect(screen.getByRole("button", { name: "صفقتي" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "سجل التوصية" })).toBeNull();
});

it("trader-only reader reaches the trader layer without an explicit link", () => {
  // No publication membership: follower refuses neutrally, then the
  // authorized trader layer opens — existence is never distinguished.
  useQuery.mockImplementation((input: unknown) =>
    (input as { layer: string }).layer === "trader" ? { data: trader } : neutralRefusal);
  page();
  expect(screen.getByText("ETHUSDT")).toBeTruthy();
  expect(useQuery.mock.calls.map(call => (call[0] as { layer: string }).layer))
    .toEqual(["follower", "trader"]);
});

it("explicit wrong layer stays one neutral refusal with a way back", () => {
  useQuery.mockImplementation((input: unknown) =>
    (input as { layer: string }).layer === "trader" ? { data: trader } : neutralRefusal);
  const memory = memoryLocation({ path: "/record/REC-ONE?layer=admin" });
  render(gated(<Router hook={memory.hook} searchHook={memory.searchHook}>
    <Route path="/record/:ref"><Record/></Route></Router>));
  expect(screen.getByRole("alert").textContent)
    .toContain("غير متاح لهذا الحساب أو رابطه غير صحيح");
  expect(screen.getByRole("alert").textContent).not.toContain("upstream");
  fireEvent.click(screen.getByRole("button", { name: "افتح سجل التوصية" }));
  expect(screen.getByText("ETHUSDT")).toBeTruthy();
});

it("explicit invalid layer is the same neutral refusal, no probing", () => {
  useQuery.mockImplementation((input: unknown) =>
    (input as { layer: string }).layer === "trader" ? { data: trader } : neutralRefusal);
  const memory = memoryLocation({ path: "/record/REC-ONE?layer=owner" });
  render(gated(<Router hook={memory.hook} searchHook={memory.searchHook}>
    <Route path="/record/:ref"><Record/></Route></Router>));
  expect(screen.getByRole("alert").textContent)
    .toContain("غير متاح لهذا الحساب أو رابطه غير صحيح");
  expect(screen.queryByText("ETHUSDT")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "افتح سجل التوصية" }));
  expect(screen.getByText("ETHUSDT")).toBeTruthy();
});

it("never fires the protected record read before Telegram verification", () => {
  state = { data: follower };
  page({ state: "checking", stage: "verification" });
  expect(screen.getByRole("status").textContent).toContain("جارٍ التحقق من جلسة Telegram");
  expect(screen.queryByText("ETHUSDT")).toBeNull();
  for (const call of useQuery.mock.calls) {
    expect((call[1] as { enabled?: boolean }).enabled).toBe(false);
  }
});

it("missing launch names the way in and keeps the read disabled", () => {
  state = { data: follower };
  const recheck = vi.fn();
  page({ state: "missing", recheck });
  expect(screen.getByRole("alert").textContent).toContain("حسابك الموثق في تيليجرام");
  fireEvent.click(screen.getByRole("button", { name: "تحقق من الإطلاق مجدداً" }));
  expect(recheck).toHaveBeenCalledTimes(1);
  for (const call of useQuery.mock.calls) {
    expect((call[1] as { enabled?: boolean }).enabled).toBe(false);
  }
});

it("verified gate enables the record read", () => {
  state = { data: follower };
  page();
  expect(screen.getByText("ETHUSDT")).toBeTruthy();
  expect((useQuery.mock.calls.at(-1)?.[1] as { enabled?: boolean }).enabled).toBe(true);
});

// D36: a weighted plan's record shows every level with its share, the
// completion average and the Weighted tag — never the first level
// alone as "Entry". Values are the reported live cases.
function weightedRecord(asset: string, entry: string, legs: Array<[string, string]>, average: string) {
  return { ...follower, record: { ...follower.record, asset, entry,
    entry_plan: { kind: "weighted", label_ar: "خطة دخول موزونة · Weighted",
      legs: legs.map(([price, share], index) => ({ n: index + 1,
        label: `Entry ${index + 1}`, price, price_to: null, share })),
      average_entry: average, planned_share: "100%", unfunded_share: null } } };
}

it("D36 ETH weighted record shows both levels, shares, average and tag", () => {
  state = { data: weightedRecord("ETHUSDT", "1530", [["1530", "60%"], ["1525", "40%"]], "1528") };
  page();
  const text = document.body.textContent ?? "";
  expect(text).toContain("خطة دخول موزونة · Weighted");
  expect(text).toContain("Entry 1");
  expect(text).toContain("1,530");
  expect(text).toContain("60%");
  expect(text).toContain("Entry 2");
  expect(text).toContain("1,525");
  expect(text).toContain("40%");
  expect(text).toContain("Avg Entry");
  expect(text).toContain("1,528");
});

it("D36 BTC weighted record shows both levels, shares and average", () => {
  state = { data: weightedRecord("BTCUSDT", "48400", [["48400", "60%"], ["48300", "40%"]], "48360") };
  page();
  const text = document.body.textContent ?? "";
  expect(text).toContain("48,400");
  expect(text).toContain("48,300");
  expect(text).toContain("Avg Entry");
  expect(text).toContain("48,360");
});

it("D36 single MARKET record keeps its scalar Entry face, no plan block", () => {
  state = { data: { ...follower, record: { ...follower.record, entry_plan: null } } };
  page();
  const text = document.body.textContent ?? "";
  expect(text).toContain("Entry");
  expect(text).toContain("2,000");
  expect(text).not.toContain("Weighted");
  expect(text).not.toContain("Avg Entry");
});

it("D36 zone record shows both edges, no average", () => {
  state = { data: { ...follower, record: { ...follower.record, entry: "1530",
    entry_plan: { kind: "zone", label_ar: "منطقة الدخول · Zone",
      legs: [{ n: 1, label: "Entry", price: "1530", price_to: "1520", share: "100%" }],
      average_entry: null, planned_share: "100%", unfunded_share: null } } } };
  page();
  const text = document.body.textContent ?? "";
  expect(text).toContain("منطقة الدخول · Zone");
  expect(text).toContain("1,530");
  expect(text).toContain("1,520");
  expect(text).not.toContain("Avg Entry");
});
