import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "./App";

vi.mock("./components/TmaBridge", () => ({ default: ({ children }: { children: React.ReactNode }) => <>{children}</> }));
vi.mock("./components/ui/sonner", () => ({ Toaster: () => null }));
vi.mock("./components/ErrorBoundary", () => ({ default: ({ children }: { children: React.ReactNode }) => <>{children}</> }));
vi.mock("./contexts/ThemeContext", () => ({ ThemeProvider: ({ children }: { children: React.ReactNode }) => <>{children}</> }));
vi.mock("./components/WorkspaceAccess", () => ({ WorkspaceAccess: ({ destination, children }: { destination: string; children: React.ReactNode }) => <div data-testid={destination}>{children}</div> }));
vi.mock("./pages/SignalDiscovery", () => ({ default: () => <h1>صفحة الاكتشاف</h1> }));

beforeEach(() => vi.stubGlobal("React", React));
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("mounts the existing discovery page at its one workspace-gated route", async () => {
  window.history.replaceState(null, "", "/signal-discovery");
  render(<App />);
  expect(await screen.findByRole("heading", { name: "صفحة الاكتشاف" })).toBeTruthy();
  expect(screen.getByTestId("positions")).toBeTruthy();
  expect(location.pathname).toBe("/signal-discovery");
});
