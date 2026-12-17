import React from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { sendLogin, refreshAccount } = vi.hoisted(() => ({ sendLogin: vi.fn(), refreshAccount: vi.fn() }));
let result: { onSuccess: () => Promise<void>; onError: () => void };
vi.mock("@/lib/trpc", () => ({ trpc: {
  useUtils: () => ({ auth: { me: { invalidate: refreshAccount } } }),
  auth: { telegram: { useMutation: (callbacks: typeof result) => {
    result = callbacks;
    return { mutate: sendLogin, isPending: false };
  } } },
} }));
import TmaBridge from "./TmaBridge";

const ready = vi.fn();
const expand = vi.fn();
const onBack = vi.fn();
const offBack = vi.fn();
const sdk = { ready, expand, BackButton: { onClick: onBack, offClick: offBack } };
const failure = "تعذر التحقق من جلسة Telegram";

beforeEach(() => vi.clearAllMocks());
afterEach(() => { cleanup(); delete window.Telegram; });

describe("Telegram launch status", () => {
  it.each([undefined, "", "  "])("does not offer a Telegram retry for an SDK shell with no launch data (%s)", initData => {
    window.Telegram = { WebApp: { ...sdk, initData } };
    const view = render(<TmaBridge />);
    expect(view.container.textContent).toBe("");
    expect(screen.queryByRole("button", { name: new RegExp(failure) })).toBeNull();
    expect(sendLogin).not.toHaveBeenCalled();
    expect(refreshAccount).not.toHaveBeenCalled();
  });

  it("forwards a launch payload to the existing verifier and only claims success after verification", async () => {
    const initData = "synthetic-launch-for-transport-fixture";
    window.Telegram = { WebApp: { ...sdk, initData } };
    const view = render(<TmaBridge />);
    expect(sendLogin).toHaveBeenCalledOnce();
    expect(sendLogin).toHaveBeenCalledWith({ initData });
    expect(ready).toHaveBeenCalledOnce();
    expect(expand).toHaveBeenCalledOnce();
    expect(screen.getByText("جارٍ تأمين جلسة Telegram…")).toBeTruthy();
    expect(screen.queryByText("جلسة Telegram مؤمنة")).toBeNull();

    act(() => result.onError());
    fireEvent.click(screen.getByRole("button", { name: new RegExp(failure) }));
    expect(sendLogin).toHaveBeenCalledTimes(2);
    expect(sendLogin).toHaveBeenLastCalledWith({ initData });
    expect(refreshAccount).not.toHaveBeenCalled();

    await act(async () => { await result.onSuccess(); });
    expect(refreshAccount).toHaveBeenCalledOnce();
    expect(screen.getByText("جلسة Telegram مؤمنة")).toBeTruthy();
    view.unmount();
    expect(offBack).toHaveBeenCalledOnce();
    expect(offBack).toHaveBeenCalledWith(onBack.mock.calls[0][0]);
  });
});
