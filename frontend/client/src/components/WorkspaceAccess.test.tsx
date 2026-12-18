import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { canOpenWorkspace, workspaceDestinations } from "@shared/workspace-access";

const auth = vi.hoisted(() => ({ role: null as string | null, canCreateRecommendation: false }));
vi.mock("@/_core/hooks/useAuth", () => ({ useAuth: () => ({ user: auth.role ? { role: auth.role, canCreateRecommendation: auth.canCreateRecommendation } : null, loading: false }) }));
import { WorkspaceAccess } from "./WorkspaceAccess";

afterEach(cleanup);
describe("governance destinations and direct links", () => {
  it.each([
    ["admin", true, ["positions", "create", "audit", "operations", "risk"]],
    ["admin", false, ["positions", "audit", "operations", "risk"]],
    ["analyst", true, ["positions", "create", "audit", "risk"]],
    ["analyst", false, ["positions", "audit", "risk"]],
    ["trader", false, ["positions", "risk"]],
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
