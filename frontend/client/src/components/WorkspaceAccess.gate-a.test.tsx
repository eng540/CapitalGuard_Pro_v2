import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { TelegramLaunchGate } from "./TmaBridge";
import { WorkspaceAccess } from "./WorkspaceAccess";

const auth = vi.hoisted(() => ({
  current: { openId: "telegram:750001", role: "admin", canCreateRecommendation: true },
}));
vi.mock("@/_core/hooks/useAuth", () => ({
  useAuth: () => ({ user: auth.current, loading: false, error: null, refresh: vi.fn() }),
}));
vi.mock("@/lib/trpc", () => ({ trpc: {} }));

afterEach(cleanup);

it("replaces the previous owner workspace with Arabic launch guidance until the analyst is verified", () => {
  const owner = { openId: "telegram:750001", role: "admin", canCreateRecommendation: true };
  const analyst = { openId: "telegram:750002", role: "analyst", canCreateRecommendation: true };
  auth.current = owner;
  const view = (gate: React.ContextType<typeof TelegramLaunchGate>) => (
    <TelegramLaunchGate.Provider value={gate}>
      <WorkspaceAccess destination="operations"><p>owner-only-operations</p></WorkspaceAccess>
      <WorkspaceAccess destination="positions"><p>positions-{auth.current.openId}</p></WorkspaceAccess>
    </TelegramLaunchGate.Provider>
  );
  const { rerender } = render(view({ state: "verified", actor: owner.openId }));
  expect(screen.getByText("owner-only-operations")).toBeTruthy();
  expect(screen.getByText(`positions-${owner.openId}`)).toBeTruthy();

  rerender(view({ state: "missing" }));
  expect(screen.getAllByText(/لا تُعرض بيانات حساب دون تسجيل دخول مثبت/)).toHaveLength(2);
  expect(screen.queryByText("owner-only-operations")).toBeNull();
  expect(screen.queryByText(`positions-${owner.openId}`)).toBeNull();

  for (const stage of ["verification", "session"] as const) {
    rerender(view({ state: "failed", stage }));
    expect(screen.getAllByRole("alert").map(el => el.textContent)).toEqual([
      expect.stringContaining("تعذر التحقق من حساب Telegram الحالي"),
      expect.stringContaining("تعذر التحقق من حساب Telegram الحالي"),
    ]);
    expect(screen.queryByText("owner-only-operations")).toBeNull();
    expect(screen.queryByText(`positions-${owner.openId}`)).toBeNull();
  }

  // Identity is current but the profile cache has not caught up.
  rerender(view({ state: "verified", actor: analyst.openId }));
  expect(screen.getAllByRole("alert")).toHaveLength(2);
  expect(screen.queryByText(`positions-${owner.openId}`)).toBeNull();
  expect(screen.queryByText("owner-only-operations")).toBeNull();

  auth.current = analyst;
  rerender(view({ state: "verified", actor: analyst.openId }));
  expect(screen.getByText(`positions-${analyst.openId}`)).toBeTruthy();
  expect(screen.getByRole("heading", { name: "لا يسمح دورك بفتح هذه الوجهة" })).toBeTruthy();
  expect(screen.queryByText(`positions-${owner.openId}`)).toBeNull();
  expect(screen.queryByText("owner-only-operations")).toBeNull();
});
