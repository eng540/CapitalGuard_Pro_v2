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
afterEach(() => { cleanup(); delete window.Telegram; });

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
    fireEvent.click(screen.getByRole("button", { name: new RegExp(failure) }));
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
    await screen.findByRole("button", { name: new RegExp(failure) });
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
