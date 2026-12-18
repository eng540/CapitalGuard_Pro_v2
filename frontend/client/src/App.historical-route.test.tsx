import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import App from "./App";

vi.mock("./components/TmaBridge", () => ({ default: ({ children }: { children: React.ReactNode }) => <>{children}</> }));
vi.mock("./components/ui/sonner", () => ({ Toaster: () => null }));
vi.mock("./components/ErrorBoundary", () => ({ default: ({ children }: { children: React.ReactNode }) => <>{children}</> }));
vi.mock("./contexts/ThemeContext", () => ({ ThemeProvider: ({ children }: { children: React.ReactNode }) => <>{children}</> }));
vi.mock("./components/WorkspaceAccess", () => ({ WorkspaceAccess: ({ destination, children }: { destination: string; children: React.ReactNode }) => <div data-testid={destination}>{children}</div> }));
vi.mock("./pages/Historical", () => ({ default: () => <h1>صفحة التدقيق الوحيدة</h1> }));

afterEach(cleanup);

it.each(["/radar", "/smart", "/historical"])("opens one audit page from %s and preserves the batch link", async (path) => {
  window.history.replaceState(null, "", `${path}?batch=42&keep=source#intake`);
  render(<App />);
  expect(await screen.findByRole("heading", { name: "صفحة التدقيق الوحيدة" })).toBeTruthy();
  expect(screen.getByTestId("audit")).toBeTruthy();
  expect(`${location.pathname}${location.search}${location.hash}`).toBe("/historical?batch=42&keep=source#intake");
});
