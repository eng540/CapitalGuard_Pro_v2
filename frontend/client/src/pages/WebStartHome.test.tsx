import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import Home from "./Home";
import { TelegramLaunchGate } from "@/components/TmaBridge";

afterEach(cleanup);

it("explains the audience with a real Telegram button and secondary methodology", () => {
  render(<Home />);
  expect(screen.getByText("للمتداولين والمحللين في تيليجرام")).toBeTruthy();
  expect(screen.getByRole("heading", { name: /كل توصية بسجلها الكامل/ })).toBeTruthy();
  const bot = screen.getByRole("link", { name: /افتح في تيليجرام/ });
  expect(bot.getAttribute("href")).toMatch(/^https:\/\/t\.me\//);
  expect(screen.queryByRole("link", { name: "افتح مساحة العمل" })).toBeNull();
  expect(screen.queryByText(/INTELLIGENCE OS|مساحة أدلة عامة/)).toBeNull();
  expect(screen.getByRole("link", { name: "اقرأ المنهجية" }).getAttribute("href")).toBe("/methodology");
});

it("offers one canonical workspace transition for a verified launch", () => {
  render(<TelegramLaunchGate.Provider value={{ state: "verified", actor: "telegram:101" }}><Home /></TelegramLaunchGate.Provider>);
  expect(screen.queryByRole("link", { name: "دخول المنصة" })).toBeNull();
  expect(screen.getByRole("link", { name: "افتح مساحة العمل" }).getAttribute("href")).toBe("/portfolio");
  
});
