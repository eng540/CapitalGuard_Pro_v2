import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import Home from "./Home";
import { TelegramLaunchGate } from "@/components/TmaBridge";

afterEach(cleanup);

it("explains the audience and shows no unverified bot destination to visitors", () => {
  render(<Home />);
  expect(screen.getByText("للمتداولين والمحللين")).toBeTruthy();
  expect(screen.getByRole("heading", { name: "تابع توصياتك ومراكزك في مكان واحد" })).toBeTruthy();
  expect(screen.getByText(/رابط البوت غير متاح/)).toBeTruthy();
  expect(document.querySelector('a[href^="https://t.me/"]')).toBeNull();
  expect(screen.queryByRole("link", { name: "افتح مساحة العمل" })).toBeNull();
  const intelligence = screen.getByRole("link", { name: "الذكاء" }).getAttribute("href");
  expect(intelligence).toBe("#intelligence");
  expect(document.querySelector(intelligence!)?.textContent).toContain("ذكاء قابل للتفسير");
  expect(screen.getByRole("link", { name: "اقرأ المنهجية دون تسجيل" }).getAttribute("href")).toBe("/methodology");
});

it("offers one canonical workspace transition for a verified launch", () => {
  render(<TelegramLaunchGate.Provider value={{ state: "verified", actor: "telegram:101" }}><Home /></TelegramLaunchGate.Provider>);
  expect(screen.queryByRole("link", { name: "دخول المنصة" })).toBeNull();
  expect(screen.getByRole("link", { name: "افتح مساحة العمل" }).getAttribute("href")).toBe("/portfolio");
  expect(screen.queryByText(/رابط البوت غير متاح/)).toBeNull();
});
