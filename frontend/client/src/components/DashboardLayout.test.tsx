import React from "react";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import DashboardLayout from "./DashboardLayout";

const state = vi.hoisted(() => ({ role: "trader", canCreateRecommendation: false }));
vi.mock("@/_core/hooks/useAuth", () => ({ useAuth: () => ({ user: {
  ...state, name: "حساب تجريبي", email: null,
}, loading: false, logout: vi.fn() }) }));

beforeEach(() => window.history.replaceState(null, "", "/portfolio"));
afterEach(cleanup);

describe("one workspace navigation", () => {
  it.each([
    ["admin", true, ["مراكزي", "إنشاء توصية", "محللون", "مخاطر", "إدارة"]],
    // Restricted destinations stay visible naming what opens them (E-6),
    // never silently hidden; audit stays off the user face (E-9).
    ["admin", false, ["مراكزي", "إنشاء توصية", "محللون", "مخاطر", "إدارة"]],
    ["analyst", true, ["مراكزي", "إنشاء توصية", "محللون", "مخاطر", "إدارة"]],
    ["analyst", false, ["مراكزي", "إنشاء توصية", "محللون", "مخاطر", "إدارة"]],
    ["trader", false, ["مراكزي", "إنشاء توصية", "محللون", "مخاطر", "إدارة"]],
  ] as const)("renders role %s, composer capability %s", (role, capability, labels) => {
    state.role = role;
    state.canCreateRecommendation = capability;
    render(<DashboardLayout><main>content</main></DashboardLayout>);
    const menus = screen.getAllByRole("navigation", {name: "محاور CapitalGuard"});
    expect(menus).toHaveLength(1);
    const links = within(menus[0]).getAllByRole("link");
    expect(links.map(link => (link.getAttribute("aria-label") ?? "").split(" — ")[0])).toEqual(labels);
    expect(new Set(links.map(link => link.getAttribute("href"))).size).toBe(links.length);
    expect(within(menus[0]).getByRole("link", {name: "مراكزي"}).getAttribute("aria-current")).toBe("page");
  });

  it("changes pages through one link and marks the current workspace", async () => {
    state.role = "trader";
    state.canCreateRecommendation = false;
    render(<DashboardLayout><main>content</main></DashboardLayout>);
    const nav = within(screen.getByRole("navigation", {name: "محاور CapitalGuard"}));
    await userEvent.click(nav.getByRole("link", {name: "محللون"}));
    expect(location.pathname).toBe("/analysts");
    expect(nav.getByRole("link", {name: "محللون"}).getAttribute("aria-current")).toBe("page");
    expect(nav.getByRole("link", {name: "مراكزي"}).getAttribute("aria-current")).toBeNull();
  });

  it.each([
    ["/analysts/S3/proof/REC-1?market=Spot&days=7#detail", "محللون"],
    ["/recommendations?ref=TRADE-1#recommendations", "مراكزي"],
    ["/signal-discovery", "مراكزي"],
  ])("keeps the parent active without overriding a distinct link: %s", (path, label) => {
    state.role = "trader";
    window.history.replaceState(null, "", path);
    render(<DashboardLayout><main>content</main></DashboardLayout>);
    expect(screen.getByRole("link", {name: label}).getAttribute("aria-current")).toBe("location");
    expect(`${location.pathname}${location.search}${location.hash}`).toBe(path);
  });
});
