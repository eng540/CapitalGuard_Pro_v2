import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import App from "./App";

vi.mock("./components/TmaBridge", () => ({ default: ({ children }: { children: React.ReactNode }) => <>{children}</> }));
vi.mock("./components/ui/sonner", () => ({ Toaster: () => null }));
vi.mock("./components/ErrorBoundary", () => ({ default: ({ children }: { children: React.ReactNode }) => <>{children}</> }));
vi.mock("./contexts/ThemeContext", () => ({ ThemeProvider: ({ children }: { children: React.ReactNode }) => <>{children}</> }));
vi.mock("./components/WorkspaceAccess", () => ({ WorkspaceAccess: ({ destination, children }: { destination: string; children: React.ReactNode }) => <div data-testid={destination}>{children}</div> }));
vi.mock("./pages/Workspace", () => ({ default: () => <h1>صفحة المراكز</h1> }));
vi.mock("./pages/AnalystWorkspace", () => ({ default: () => <h1>صفحة الإنشاء</h1> }));
vi.mock("./pages/Historical", () => ({ default: () => <h1>صفحة التدقيق</h1> }));
vi.mock("./pages/Analysts", () => ({ default: () => <h1>صفحة المحللين</h1> }));
vi.mock("./pages/AnalystDossier", () => ({ default: () => <h1>صفحة الملف</h1>, AnalystProof: () => <h1>صفحة الدليل</h1> }));

const suffix = "?mode=market&batch=42&keep=x%2By&keep=another#intake";
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it.each([
  ["/app", "/portfolio", "positions", "صفحة المراكز"],
  ["/studio", "/analyst/workspace", "create", "صفحة الإنشاء"],
  ["/radar", "/historical", "audit", "صفحة التدقيق"],
  ["/smart", "/historical", "audit", "صفحة التدقيق"],
])("redirects %s to the one gated destination; replaces history without dropping the exact suffix", async (from, to, permission, title) => {
  window.history.replaceState(null, "", `${from}${suffix}`);
  const expectedLength = window.history.length;
  const replace = vi.spyOn(window.history, "replaceState");
  render(<App />);
  expect(await screen.findByRole("heading", { name: title })).toBeTruthy();
  expect(screen.getByTestId(permission)).toBeTruthy();
  expect(`${location.pathname}${location.search}${location.hash}`).toBe(`${to}${suffix}`);
  expect(replace).toHaveBeenCalledTimes(1);
  expect(window.history.length).toBe(expectedLength);
});

it.each([
  ["/analysts", "صفحة المحللين"],
  ["/analysts/S3", "صفحة الملف"],
  ["/analysts/S3/proof/REC-1?market=Spot&days=7#detail", "صفحة الدليل"],
])("keeps the analyst directory, dossier and proof separate and protected: %s", async (path, name) => {
  window.history.replaceState(null, "", path);
  render(<App />);
  expect(await screen.findByRole("heading", {name})).toBeTruthy();
  expect(screen.getByTestId("analysts")).toBeTruthy();
  expect(`${location.pathname}${location.search}${location.hash}`).toBe(path);
});
