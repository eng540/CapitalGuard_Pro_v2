import React from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { canOpenWorkspace, workspaceDestinations } from "@shared/workspace-access";

const auth = vi.hoisted(() => ({ actor: "telegram:101", role: null as string | null, canCreateRecommendation: false,
  error: null as Error | null, refresh: vi.fn() }));
vi.mock("@/_core/hooks/useAuth", () => ({ useAuth: () => ({ user: auth.role ? { openId: auth.actor, role: auth.role, canCreateRecommendation: auth.canCreateRecommendation } : null, loading: false, error: auth.error, refresh: auth.refresh }) }));
vi.mock("./TmaBridge", () => ({ useTelegramLaunchGate: () => ({ state: "verified", actor: "telegram:101" }) }));
import { WorkspaceAccess } from "./WorkspaceAccess";

afterEach(() => { cleanup(); auth.role = null; auth.error = null; auth.refresh.mockReset(); });
describe("governance destinations and direct links", () => {
  it.each([
    ["admin", true, ["positions", "create", "audit", "analysts", "risk", "operations"]],
    ["admin", false, ["positions", "audit", "analysts", "risk", "operations"]],
    ["analyst", true, ["positions", "create", "audit", "analysts", "risk"]],
    ["analyst", false, ["positions", "audit", "analysts", "risk"]],
    ["trader", false, ["positions", "audit", "analysts", "risk"]],
    ["user", false, []],
    ["unknown", true, []],
    [null, false, []],
  ] as const)("matches role %s with creation capability %s in navigation and direct links", (role, capability, allowed) => {
    auth.role = role;
    auth.canCreateRecommendation = capability;
    const ids: readonly string[] = allowed;
    expect(workspaceDestinations.filter(item => canOpenWorkspace(role, item.id, capability)).map(item => item.id)).toEqual(ids);
    for (const { id } of workspaceDestinations) {
      const view = render(<WorkspaceAccess destination={id}><p>mounted-{id}</p></WorkspaceAccess>);
      expect(Boolean(screen.queryByText(`mounted-${id}`))).toBe(ids.includes(id));
      view.unmount();
    }
  });
});


describe("recovering an unavailable Core account check", () => {
  it("retries the same read once, keeps stale authorization gated, and opens the existing destination only after success", async () => {
    auth.role = "analyst";
    auth.canCreateRecommendation = true;
    auth.error = new Error("SYNTHETIC_INTERNAL_ACCOUNT_CHECK");
    let finish!: () => void;
    auth.refresh.mockImplementationOnce(() => new Promise<void>(resolve => {finish = resolve;}));
    const renderGate = () => <WorkspaceAccess destination="create"><p>protected-content</p></WorkspaceAccess>;
    const view = render(renderGate());
    const retry = screen.getByRole("button", {name:"أعد التحقق من الصلاحية"});
    expect(screen.getByRole("alert").textContent).toContain("تعذر التحقق من صلاحية Core");
    expect(screen.queryByText(/SYNTHETIC_INTERNAL/)).toBeNull();
    expect(screen.queryByText("protected-content")).toBeNull();
    fireEvent.click(retry);
    fireEvent.click(retry);
    expect(auth.refresh).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("status").textContent).toContain("جارٍ إعادة التحقق");
    expect(screen.queryByText("protected-content")).toBeNull();
    await act(async () => finish());
    expect(screen.getByRole("button", {name:"أعد التحقق من الصلاحية"})).toBeTruthy();
    await act(async () => { auth.refresh.mockResolvedValueOnce(undefined); fireEvent.click(screen.getByRole("button", {name:"أعد التحقق من الصلاحية"})); });
    expect(screen.queryByText("protected-content")).toBeNull();
    auth.error = null;
    view.rerender(renderGate());
    expect(screen.getByText("protected-content")).toBeTruthy();
  });

  it("does not offer Core retry for valid signed-out, inactive, or unauthorized results", () => {
    const gate = <WorkspaceAccess destination="create"><p>protected-content</p></WorkspaceAccess>;
    const view = render(gate);
    expect(screen.getByRole("heading", {name:"دخول CapitalGuard"})).toBeTruthy();
    auth.role = "user";
    view.rerender(React.cloneElement(gate));
    expect(screen.getByRole("heading", {name:"حسابك لم يُفعّل بعد"})).toBeTruthy();
    auth.role = "trader";
    view.rerender(React.cloneElement(gate));
    expect(screen.getByRole("heading", {name:"لا يسمح دورك بفتح هذه الوجهة"})).toBeTruthy();
    expect(screen.queryByRole("button", {name:"أعد التحقق من الصلاحية"})).toBeNull();
    expect(screen.queryByText("protected-content")).toBeNull();
    expect(auth.refresh).not.toHaveBeenCalled();
  });
});


it("gives a verified inactive account the existing activation steps, without a link or private data", () => {
  auth.role = "user";
  render(<WorkspaceAccess destination="positions"><p>private position</p></WorkspaceAccess>);
  const steps = screen.getAllByRole("listitem");
  expect(steps).toHaveLength(3);
  expect(steps[0].textContent).toContain("/start");
  expect(steps[1].textContent).toContain("إذا طلب البوت الاشتراك");
  expect(steps[2].textContent).toContain("بعد أن يؤكد البوت التفعيل");
  expect(screen.queryByRole("link")).toBeNull();
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.queryByText("private position")).toBeNull();
  expect(auth.refresh).not.toHaveBeenCalled();
});

it("does not mount a private destination with an account different from the bound launch", () => {
  auth.role = "analyst";
  auth.actor = "telegram:202";
  try {
    render(<WorkspaceAccess destination="positions"><p>private position</p></WorkspaceAccess>);
    expect(screen.getByRole("alert").textContent).toContain("تعذر التحقق من حساب Telegram الحالي");
    expect(screen.queryByText("private position")).toBeNull();
  } finally { auth.actor = "telegram:101"; }
});
