import React from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mutate = vi.fn();
const batchMutate = vi.fn();
let account = "fixture-owner";

vi.mock("@/components/DashboardLayout", () => ({ default: ({ children }: { children: React.ReactNode }) => <main>{children}</main> }));
vi.mock("@/lib/trpc", () => ({
  trpc: { auth: { me: { useQuery: () => ({ data: { openId: account } }) } }, capitalguard: { smartAnalyze: { useMutation: () => ({ mutate, isPending: false, data: undefined, error: null }) }, historicalIntake: { useMutation: () => ({ mutateAsync: batchMutate, isPending: false, data: undefined, error: null }) }, historicalIntakeDetail: { useQuery: () => ({ data: undefined, isLoading: false, isError: false, refetch: vi.fn() }) }, historicalIntakeReport: { useQuery: () => ({ data: undefined, isLoading: false, isError: false, refetch: vi.fn() }) } } },
}));

import SmartDropzone from "./SmartDropzone";

describe("Smart Dropzone interaction", () => {
  beforeEach(() => { account = "fixture-owner"; sessionStorage.clear(); mutate.mockReset(); batchMutate.mockReset(); batchMutate.mockRejectedValue(new Error("synthetic lost response")); });
  afterEach(cleanup);

  it("enables analysis only after a usable message and sends text to the server mutation", async () => {
    const user = userEvent.setup();
    render(<SmartDropzone />);
    const button = screen.getByRole("button", { name: "حلّل الرسالة" });
    expect(button.hasAttribute("disabled")).toBe(true);
    await user.type(screen.getByPlaceholderText("الصق الرسالة هنا…"), "BTCUSDT LONG Entry 70000 Stop 69500");
    expect(button.hasAttribute("disabled")).toBe(false);
    await user.click(button);
    expect(mutate).toHaveBeenCalledWith({ text: "BTCUSDT LONG Entry 70000 Stop 69500" });
  });
  it("reuses the operation key after an unconfirmed request and changes it when the content changes", async () => {
    const user = userEvent.setup();
    render(<SmartDropzone />);
    const input = screen.getByPlaceholderText("الصق الرسالة هنا…");
    await user.type(input, "BTCUSDT LONG Entry 70000 Stop 69500");
    const submit = screen.getByRole("button", { name: "حفظ كدفعة واستعراض النتائج" });
    await user.click(submit);
    await waitFor(() => expect(batchMutate).toHaveBeenCalledTimes(1));
    await user.click(submit);
    await waitFor(() => expect(batchMutate).toHaveBeenCalledTimes(2));
    const first = batchMutate.mock.calls[0][0];
    const retry = batchMutate.mock.calls[1][0];
    expect(first.idempotencyKey).toMatch(/^[0-9a-f-]{36}$/);
    expect(retry.idempotencyKey).toBe(first.idempotencyKey);
    await user.type(input, " TP1 71000");
    await user.click(submit);
    await waitFor(() => expect(batchMutate).toHaveBeenCalledTimes(3));
    expect(batchMutate.mock.calls[2][0].idempotencyKey).not.toBe(first.idempotencyKey);
  });

  it("reuses an unconfirmed key after remount without storing the form or sending automatically", async () => {
    const user = userEvent.setup();
    const first = render(<SmartDropzone />);
    const submit = async () => {
      await user.type(screen.getByPlaceholderText("الصق الرسالة هنا…"), "synthetic private content");
      await user.click(screen.getByRole("button", { name: "حفظ كدفعة واستعراض النتائج" }));
    };
    await submit();
    await waitFor(() => expect(batchMutate).toHaveBeenCalledTimes(1));
    const original = batchMutate.mock.calls[0][0].idempotencyKey;
    expect(JSON.stringify(sessionStorage)).not.toMatch(/synthetic private content|fixture-owner/);
    first.unmount();
    const second = render(<SmartDropzone />);
    expect(batchMutate).toHaveBeenCalledTimes(1);
    await submit();
    await waitFor(() => expect(batchMutate).toHaveBeenCalledTimes(2));
    expect(batchMutate.mock.calls[1][0].idempotencyKey).toBe(original);
    second.unmount();
    account = "different-fixture-owner";
    render(<SmartDropzone />);
    await submit();
    await waitFor(() => expect(batchMutate).toHaveBeenCalledTimes(3));
    expect(batchMutate.mock.calls[2][0].idempotencyKey).not.toBe(original);
  });
});
