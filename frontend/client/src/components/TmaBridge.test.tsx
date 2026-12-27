import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { sendLogin, refreshAccount } = vi.hoisted(() => ({ sendLogin: vi.fn(), refreshAccount: vi.fn() }));
vi.mock("@/lib/trpc", () => ({ trpc: {
  useUtils: () => ({ auth: { me: { fetch: refreshAccount } } }),
  auth: { telegram: { useMutation: () => ({ mutateAsync: sendLogin }) } },
} }));
import TmaBridge, { useTelegramLaunchGate } from "./TmaBridge";

const ready = vi.fn();
const expand = vi.fn();
const onBack = vi.fn();
const offBack = vi.fn();
const sdk = { ready, expand, BackButton: { onClick: onBack, offClick: offBack } };
const failure = "تعذر التحقق من جلسة Telegram";
const viewBridge = (client = new QueryClient(), children?: React.ReactNode) => render(
  <QueryClientProvider client={client}><TmaBridge>{children}</TmaBridge></QueryClientProvider>,
);

function ActiveRecord() {
  const gate = useTelegramLaunchGate();
  return gate.state === "verified" ? <p>private-{gate.actor}</p> : null;
}

beforeEach(() => vi.resetAllMocks());
afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); delete window.Telegram; });

describe("Telegram launch status", () => {
  it.each([undefined, "", "  "])("does not open a workspace or offer retry without launch data (%s)", initData => {
    window.Telegram = { WebApp: { ...sdk, initData } };
    const view = viewBridge(undefined, <ActiveRecord/>);
    expect(view.container.textContent).toBe("");
    expect(sendLogin).not.toHaveBeenCalled();
    expect(refreshAccount).not.toHaveBeenCalled();
  });

  it("removes account A and its cache immediately as account B starts, keeps it hidden on refusal, and then shows B only", async () => {
    const account = (id: number) => ({ openId: `telegram:${id}` });
    const privateQueryKey = [["capitalguard", "core", "traderSnapshot"], { type:"query" }];
    const client = new QueryClient();
    window.Telegram = { WebApp: { ...sdk, initData:"synthetic-A" } };
    sendLogin.mockResolvedValueOnce(account(101));
    refreshAccount.mockResolvedValueOnce(account(101));
    const view = viewBridge(client, <ActiveRecord/>);
    expect(screen.queryByText(/private-/)).toBeNull();
    await screen.findByText("private-telegram:101");
    client.setQueryData(privateQueryKey, {items:["private-A-cache"]});
    let refuse!: (error: Error) => void;
    sendLogin.mockImplementationOnce(() => new Promise((_, reject) => { refuse = reject; }));
    act(() => {
      window.Telegram!.WebApp!.initData = "synthetic-B";
      window.dispatchEvent(new Event("focus"));
    });
    expect(screen.queryByText("private-telegram:101")).toBeNull();
    await waitFor(() => expect(sendLogin).toHaveBeenLastCalledWith({ initData:"synthetic-B" }));
    expect(client.getQueryData(privateQueryKey)).toBeUndefined();
    await act(async () => refuse(new Error("fixture refusal")));
    expect(screen.queryByText(/private-/)).toBeNull();
    sendLogin.mockResolvedValueOnce(account(202));
    refreshAccount.mockResolvedValueOnce(account(202));
    fireEvent.click(screen.getByRole("button", { name: /أعد المحاولة/ }));
    await screen.findByText("private-telegram:202");
    expect(screen.queryByText("private-telegram:101")).toBeNull();
    view.unmount();
    expect(offBack).toHaveBeenCalledWith(onBack.mock.calls[0][0]);
  });

  it("never renders the existing cookie owner if the checked identity does not match the login result", async () => {
    window.Telegram = { WebApp: { ...sdk, initData:"synthetic-B" } };
    sendLogin.mockResolvedValueOnce({openId:"telegram:202"});
    refreshAccount.mockResolvedValueOnce({openId:"telegram:101"});
    viewBridge(undefined, <ActiveRecord/>);
    await screen.findByRole("button", { name: /أعد المحاولة/ });
    expect(screen.queryByText(/private-/)).toBeNull();
  });
});

it("does not display a slower old-account response before the new launch can be bound", async () => {
  window.Telegram = { WebApp: { ...sdk, initData:"first-launch" } };
  let finish!: (result: {openId:string}) => void;
  sendLogin.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
  sendLogin.mockResolvedValueOnce({openId:"telegram:202"});
  refreshAccount.mockResolvedValueOnce({openId:"telegram:202"});
  viewBridge(undefined, <ActiveRecord/>);
  await waitFor(() => expect(sendLogin).toHaveBeenCalledTimes(1));
  act(() => {
    window.Telegram!.WebApp!.initData = "second-launch";
    window.dispatchEvent(new Event("focus"));
  });
  expect(screen.queryByText(/private-/)).toBeNull();
  expect(sendLogin).toHaveBeenCalledTimes(1);
  await act(async () => finish({ openId:"telegram:101" }));
  await screen.findByText("private-telegram:202");
  expect(screen.queryByText("private-telegram:101")).toBeNull();
  expect(refreshAccount).toHaveBeenCalledTimes(1);
});

it.each([
  { role: "admin", id: 41001, bridgeAtMount: false },
  { role: "analyst", id: 41002, bridgeAtMount: true },
])("checks late SDK proof for the $role without requiring another focus event", async ({role, id, bridgeAtMount}) => {
  const account = { openId: `telegram:${id}`, role, canCreateRecommendation: true };
  if (bridgeAtMount) window.Telegram = { WebApp: { ...sdk, initData: "" } };
  sendLogin.mockResolvedValueOnce(account);
  refreshAccount.mockResolvedValueOnce(account);
  viewBridge(undefined, <ActiveRecord />);
  await act(async () => {});
  expect(sendLogin).not.toHaveBeenCalled();
  const proof = `synthetic-ready-${role}`;
  window.Telegram = { WebApp: { ...sdk, initData: proof } };
  await screen.findByText(`private-${account.openId}`);
  expect(sendLogin).toHaveBeenCalledOnce();
  expect(sendLogin).toHaveBeenCalledWith({initData: proof});
  expect(refreshAccount).toHaveBeenCalledOnce();
});


function LaunchStage() {
  const gate = useTelegramLaunchGate();
  return <>{gate.state === "missing" && <button onClick={gate.recheck}>Check launch</button>}
    <p>{gate.state}{"stage" in gate && `:${gate.stage}`}</p></>;
}

it("uses a bounded SDK-only wait; an unsigned user object cannot start authentication", async () => {
  vi.useFakeTimers();
  window.Telegram = { WebApp: { ...sdk, initData: "", initDataUnsafe: { user: { id: 41100 } } } };
  viewBridge(undefined, <LaunchStage/>);
  await act(async () => { await vi.advanceTimersByTimeAsync(2200); });
  expect(screen.getByText("missing")).toBeTruthy();
  expect(sendLogin).not.toHaveBeenCalled();
  expect(refreshAccount).not.toHaveBeenCalled();
  expect(vi.getTimerCount()).toBe(0);
  const account = { openId: "telegram:41002", role: "analyst" };
  sendLogin.mockResolvedValueOnce(account);
  refreshAccount.mockResolvedValueOnce(account);
  window.Telegram.WebApp!.initData = "synthetic-sdk-proof-after-window";
  fireEvent.click(screen.getByRole("button", {name:"Check launch"}));
  await act(async () => {});
  expect(screen.getByText("verified")).toBeTruthy();
  expect(sendLogin).toHaveBeenCalledOnce();
});

it("separates verifier refusal from the follow-up session and role check", async () => {
  window.Telegram = { WebApp: {...sdk, initData: "synthetic-stage-proof"} };
  sendLogin.mockRejectedValueOnce(new Error("internal-fixture-refusal"));
  viewBridge(undefined, <LaunchStage/>);
  expect(await screen.findByText("failed:verification")).toBeTruthy();
  expect(refreshAccount).not.toHaveBeenCalled();
  sendLogin.mockResolvedValueOnce({openId:"telegram:41002", role:"analyst"});
  refreshAccount.mockResolvedValueOnce({openId:"telegram:41001", role:"admin"});
  fireEvent.click(screen.getByRole("button", {name: /أعد المحاولة/}));
  expect(await screen.findByText("failed:session")).toBeTruthy();
  expect(screen.queryByText(/internal-fixture-refusal/)).toBeNull();
});

const launchFor = (id: number, ageSeconds: number) =>
  `user=${encodeURIComponent(JSON.stringify({ id, first_name: "Fixture" }))}&auth_date=${Math.floor(Date.now() / 1000) - ageSeconds}&hash=fixturehash`;
const reopenGuidance = /أعد فتح التطبيق من زر CapitalGuard داخل محادثتك الخاصة مع البوت في تيليجرام/;

describe("re-entry with an aged launch", () => {
  it("keeps a verified session on focus and pageshow after the freshness window, checking auth.me only", async () => {
    const account = { openId: "telegram:101" };
    const client = new QueryClient();
    const privateQueryKey = [["capitalguard", "core", "traderSnapshot"], { type: "query" }];
    window.Telegram = { WebApp: { ...sdk, initData: launchFor(101, 10) } };
    sendLogin.mockResolvedValueOnce(account);
    refreshAccount.mockResolvedValueOnce(null);
    refreshAccount.mockResolvedValueOnce(account);
    viewBridge(client, <ActiveRecord />);
    await screen.findByText("private-telegram:101");
    client.setQueryData(privateQueryKey, { items: ["private-A-cache"] });
    const later = Date.now() + 11 * 60_000;
    vi.spyOn(Date, "now").mockReturnValue(later);
    refreshAccount.mockResolvedValueOnce(account);
    act(() => { window.dispatchEvent(new Event("focus")); });
    expect(screen.getByText("private-telegram:101")).toBeTruthy();
    await waitFor(() => expect(refreshAccount).toHaveBeenCalledTimes(3));
    expect(sendLogin).toHaveBeenCalledOnce();
    expect(screen.getByText("private-telegram:101")).toBeTruthy();
    expect(client.getQueryData(privateQueryKey)).toEqual({ items: ["private-A-cache"] });
    refreshAccount.mockResolvedValueOnce(account);
    act(() => { window.dispatchEvent(new Event("pageshow")); });
    await waitFor(() => expect(refreshAccount).toHaveBeenCalledTimes(4));
    expect(sendLogin).toHaveBeenCalledOnce();
    expect(screen.getByText("private-telegram:101")).toBeTruthy();
  });

  it("keeps a verified session when the re-entry session check fails in transport", async () => {
    const account = { openId: "telegram:101" };
    window.Telegram = { WebApp: { ...sdk, initData: launchFor(101, 10) } };
    sendLogin.mockResolvedValueOnce(account);
    refreshAccount.mockResolvedValueOnce(null);
    refreshAccount.mockResolvedValueOnce(account);
    viewBridge(undefined, <ActiveRecord />);
    await screen.findByText("private-telegram:101");
    vi.spyOn(Date, "now").mockReturnValue(Date.now() + 11 * 60_000);
    refreshAccount.mockRejectedValueOnce(new Error("fixture transport failure"));
    act(() => { window.dispatchEvent(new Event("focus")); });
    await waitFor(() => expect(refreshAccount).toHaveBeenCalledTimes(3));
    expect(screen.getByText("private-telegram:101")).toBeTruthy();
    expect(sendLogin).toHaveBeenCalledOnce();
  });

  it("closes a verified session explicitly when auth.me proves it is gone, without re-sending the expired launch", async () => {
    const account = { openId: "telegram:101" };
    window.Telegram = { WebApp: { ...sdk, initData: launchFor(101, 10) } };
    sendLogin.mockResolvedValueOnce(account);
    refreshAccount.mockResolvedValueOnce(null);
    refreshAccount.mockResolvedValueOnce(account);
    viewBridge(undefined, <ActiveRecord />);
    await screen.findByText("private-telegram:101");
    vi.spyOn(Date, "now").mockReturnValue(Date.now() + 11 * 60_000);
    refreshAccount.mockResolvedValueOnce(null);
    act(() => { window.dispatchEvent(new Event("focus")); });
    expect(await screen.findByText(reopenGuidance)).toBeTruthy();
    expect(screen.queryByText(/private-/)).toBeNull();
    expect(screen.queryByRole("button", { name: /أعد المحاولة/ })).toBeNull();
    expect(sendLogin).toHaveBeenCalledOnce();
  });

  it("refuses a first expired launch with reopen guidance and never sends it to login, even on refocus", async () => {
    window.Telegram = { WebApp: { ...sdk, initData: launchFor(101, 301) } };
    refreshAccount.mockResolvedValue(null);
    viewBridge(undefined, <ActiveRecord />);
    expect(await screen.findByText(reopenGuidance)).toBeTruthy();
    expect(screen.getByText(new RegExp(failure))).toBeTruthy();
    expect(screen.queryByRole("button", { name: /أعد المحاولة/ })).toBeNull();
    expect(screen.queryByText(/private-/)).toBeNull();
    expect(sendLogin).not.toHaveBeenCalled();
    expect(refreshAccount).toHaveBeenCalledOnce();
    act(() => { window.dispatchEvent(new Event("focus")); });
    await waitFor(() => expect(refreshAccount).toHaveBeenCalledTimes(2));
    expect(sendLogin).not.toHaveBeenCalled();
    expect(screen.getByText(reopenGuidance)).toBeTruthy();
  });

  it("admits an expired launch only through its existing launch-bound session for the same actor", async () => {
    window.Telegram = { WebApp: { ...sdk, initData: launchFor(101, 3600) } };
    refreshAccount.mockResolvedValueOnce({ openId: "telegram:101" });
    viewBridge(undefined, <ActiveRecord />);
    await screen.findByText("private-telegram:101");
    expect(sendLogin).not.toHaveBeenCalled();
  });

  it("never admits another actor's session behind an expired launch", async () => {
    window.Telegram = { WebApp: { ...sdk, initData: launchFor(101, 3600) } };
    refreshAccount.mockResolvedValueOnce({ openId: "telegram:202" });
    viewBridge(undefined, <ActiveRecord />);
    expect(await screen.findByText(reopenGuidance)).toBeTruthy();
    expect(screen.queryByText(/private-/)).toBeNull();
    expect(sendLogin).not.toHaveBeenCalled();
  });

  it.each([
    { outcome: "auth.me returns null", settle: (release: (user: null) => void) => release(null) },
    { outcome: "auth.me fails in transport", settle: (_release: (user: null) => void, refuse: (error: Error) => void) => refuse(new Error("fixture transport failure")) },
  ])("never sends initData to login when the launch crosses the freshness window while $outcome is held", async ({ settle }) => {
    const start = Date.now();
    const now = vi.spyOn(Date, "now").mockReturnValue(start);
    window.Telegram = { WebApp: { ...sdk, initData: launchFor(101, 299) } };
    let release!: (user: null) => void;
    let refuse!: (error: Error) => void;
    refreshAccount.mockImplementationOnce(() => new Promise((resolve, reject) => { release = resolve; refuse = reject; }));
    viewBridge(undefined, <ActiveRecord />);
    await waitFor(() => expect(refreshAccount).toHaveBeenCalledOnce());
    // The launch was inside the window when freshness was first read; it
    // crosses past 300 seconds while the session check is still held.
    now.mockReturnValue(start + 2_000);
    await act(async () => settle(release, refuse));
    expect(await screen.findByText(reopenGuidance)).toBeTruthy();
    expect(screen.getByText(new RegExp(failure))).toBeTruthy();
    expect(screen.queryByRole("button", { name: /أعد المحاولة/ })).toBeNull();
    expect(screen.queryByText(/private-/)).toBeNull();
    expect(sendLogin).not.toHaveBeenCalled();
  });

  it("does not re-send the same launch to login after a reload while its session stands", async () => {
    const account = { openId: "telegram:101" };
    window.Telegram = { WebApp: { ...sdk, initData: launchFor(101, 10) } };
    sendLogin.mockResolvedValueOnce(account);
    refreshAccount.mockResolvedValueOnce(null);
    refreshAccount.mockResolvedValueOnce(account);
    const first = viewBridge(undefined, <ActiveRecord />);
    await screen.findByText("private-telegram:101");
    first.unmount();
    refreshAccount.mockResolvedValueOnce(account);
    viewBridge(undefined, <ActiveRecord />);
    await screen.findByText("private-telegram:101");
    expect(sendLogin).toHaveBeenCalledOnce();
  });
});
