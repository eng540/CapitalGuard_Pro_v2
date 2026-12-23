import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

// Outputs E: comparison/proof are hidden from the user face (post-launch
// discussion); the directory journey opens dossiers only. The comparison
// engine and authorized reads stay internal, undeleted.
const people = ["AN-1", "AN-2", "AN-3"].map((code, i) => ({ code, name: `محلل ${i + 1}`, own: false }));
vi.mock("@/_core/hooks/useAuth", () => ({ useAuth: () => ({ user: { id: 71, role: "analyst" }, loading: false, error: null }) }));
vi.mock("@/components/DashboardLayout", () => ({ default: ({ children }: { children: React.ReactNode }) => <div>{children}</div> }));
vi.mock("@/lib/trpc", () => ({ trpc: { capitalguard: {
  discoverAnalysts: { useQuery: () => ({ data: { items: people } }) },
} } }));
import Analysts from "./Analysts";

afterEach(cleanup);

it("directory journey offers dossiers and no comparison or proof controls", () => {
  render(<Analysts/>);
  expect(screen.getAllByRole("link", { name: "عرض الملف" })).toHaveLength(3);
  expect(screen.queryByText(/مقارنة|إثبات/)).toBeNull();
  expect(screen.queryByRole("button", { name: /أضف/ })).toBeNull();
});
