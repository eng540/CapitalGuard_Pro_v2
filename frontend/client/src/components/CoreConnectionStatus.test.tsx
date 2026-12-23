import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

let authState: Record<string, unknown>;
let coreState: Record<string, unknown>;
const retryCore = vi.fn();
const retryAuth = vi.fn();

vi.mock("@/lib/tma", () => ({ getTelegramInitData: () => "raw-init-data-present" }));
vi.mock("@/lib/trpc", () => ({
  trpc: {
    capitalguard: { core: { health: { useQuery: () => ({...coreState,refetch:retryCore}) } } },
    auth: { me: { useQuery: () => ({...authState,refetch:retryAuth}) } },
  },
}));

import CoreConnectionStatus from "./CoreConnectionStatus";

describe("CoreConnectionStatus Telegram verification", () => {
  afterEach(cleanup);

  beforeEach(() => {
    coreState = {data:{status:"ok"},fetchStatus:"idle"};
    retryCore.mockClear(); retryAuth.mockClear();
    authState = { data: null, isLoading: false };
  });

  it("does not claim Telegram identity is ready from raw initData alone", () => {
    render(<CoreConnectionStatus />);
    expect(screen.getByText("جلسة Telegram غير موثقة")).toBeTruthy();
    expect(screen.queryByText("هوية Telegram جاهزة")).toBeNull();
  });

  it("shows secured only after the authenticated session carries a Telegram identity", () => {
    authState = { data: { openId: "telegram:123456" }, isLoading: false };
    render(<CoreConnectionStatus />);
    expect(screen.getByText("جلسة Telegram مؤمنة")).toBeTruthy();
  });

  it("shows loading, failed and successful Core checks separately without retrying Telegram authentication", () => {
    authState = {data:{openId:"telegram:123456"}};
    coreState = {isLoading:true,isFetching:true,fetchStatus:"fetching"};
    const view = render(<CoreConnectionStatus/>);
    expect(screen.getByRole("status").textContent).toContain("جارٍ التحقق من اتصال الخدمة");
    expect(screen.queryByText("نجح فحص اتصال الخدمة")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    coreState = {data:{status:"ok"},isError:true,fetchStatus:"idle"};
    view.rerender(<CoreConnectionStatus/>);
    expect(screen.getByRole("alert").textContent).toContain("لا يمكن تأكيد حالة الخدمة");
    expect(screen.queryByText("نجح فحص اتصال الخدمة")).toBeNull();
    expect(screen.getByText("جلسة Telegram مؤمنة")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", {name:"إعادة القراءة"}));
    expect(retryCore.mock.calls).toEqual([[{cancelRefetch:false}]]);
    expect(retryAuth).not.toHaveBeenCalled();
    coreState = {...coreState,isFetching:true,fetchStatus:"fetching"};
    view.rerender(<CoreConnectionStatus/>);
    expect(screen.getByRole("status")).toBeTruthy();
    expect(screen.queryByRole("button", {name:"إعادة القراءة"})).toBeNull();
    coreState = {data:{status:"ok"},fetchStatus:"idle"};
    view.rerender(<CoreConnectionStatus/>);
    expect(screen.getByText("نجح فحص اتصال الخدمة")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
  });
});
