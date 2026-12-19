import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { StatusPill } from "@/components/finance-ui";
import ErrorBoundary from "@/components/ErrorBoundary";
import NotFound from "./NotFound";
import Home from "./Home";
import { TelegramLaunchGate } from "@/components/TmaBridge";

// the vitest JSX transform in this repo is classic: components that do not import React need it global
(globalThis as unknown as { React: typeof React }).React = React;

vi.mock("wouter", async () => {
  const actual = await vi.importActual<Record<string, unknown>>("wouter");
  return { ...actual, useLocation: () => ["/", () => undefined] };
});

describe("W3 honest surfaces", () => {
  afterEach(() => cleanup());

  it("an unmapped status gets a truthful Arabic label, never the vague one and never raw text", () => {
    render(<StatusPill value="SOME_NEW_INTERNAL_STATE" />);
    expect(screen.getByText("حالة غير معرّفة في الواجهة")).toBeTruthy();
    expect(screen.queryByText("غير محددة")).toBeNull();
    expect(screen.queryByText("SOME_NEW_INTERNAL_STATE")).toBeNull();
    expect(document.querySelector('[title="SOME_NEW_INTERNAL_STATE"]')).toBeNull();  // no raw value in the tooltip either
  });

  it("the read-model badge has honest mapped labels for live and stale Core reads", () => {
    const { getByText, queryByText, unmount } = render(<StatusPill value="CORE_LIVE" />);
    expect(getByText("قراءة حية من Core")).toBeTruthy();
    expect(queryByText("حالة غير معرّفة في الواجهة")).toBeNull();
    unmount();
    render(<StatusPill value="CORE_STALE" />);
    expect(getByText("آخر قراءة ناجحة")).toBeTruthy();
    expect(queryByText("حالة غير معرّفة في الواجهة")).toBeNull();
    expect(queryByText("قراءة حية من Core")).toBeNull();
  });

  it("the 404 page is Arabic and RTL", () => {
    const { container } = render(<NotFound />);
    expect(screen.getByText("الصفحة غير موجودة")).toBeTruthy();
    expect(container.querySelector('[dir="rtl"]')).toBeTruthy();
    expect(screen.queryByText("Page Not Found")).toBeNull();
    expect(screen.getByText("العودة إلى الرئيسية")).toBeTruthy();
    expect(screen.queryByText("Go Home")).toBeNull();
  });

  it("the error boundary shows an Arabic message and never the stack trace", () => {
    const Boom = () => { throw new Error("SECRET_INTERNAL_DETAIL"); };
    const spy = vi.spyOn(console, "error").mockImplementation(() => undefined);
    render(<ErrorBoundary><Boom /></ErrorBoundary>);
    spy.mockRestore();
    expect(screen.getByText("حدث خطأ غير متوقع.")).toBeTruthy();
    expect(screen.queryByText(/SECRET_INTERNAL_DETAIL/)).toBeNull();
    expect(screen.queryByText(/unexpected error/i)).toBeNull();
    expect(screen.queryByText(/لم يُحفظ/)).toBeNull();  // no claim about what was or was not saved
  });

  it("the landing removes illustrative figures and links the public evidence pages without relabeling private tools", () => {
    render(<TelegramLaunchGate.Provider value={{ state: "verified", actor: "telegram:101" }}><Home /></TelegramLaunchGate.Provider>);
    expect(screen.queryByText(/24,860|AN-000001\/R-000012|LIVE REVIEW|Live Signals|Review Queue/)).toBeNull();
    expect(screen.getByRole("link", {name: "اقرأ المنهجية دون تسجيل"}).getAttribute("href")).toBe("/methodology");
    expect(screen.getByRole("link", {name: "تحقق من بصمة ملف"}).getAttribute("href")).toBe("/archive/verify");
    expect(screen.getByRole("link", {name: "افتح مساحة العمل"}).getAttribute("href")).toBe("/portfolio");
  });
});
