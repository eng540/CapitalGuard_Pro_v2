import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { TradeCommandOutcome } from "@shared/trade-command-outcome";
import { saveTradeCommandAttempt } from "./trade-command-attempt";
import { useTradeCommandReceipt } from "./use-trade-command-receipt";

const pointer = { publicRef:"TR-A", idempotencyKey:"opaque-command-key-001", action:"close" } as const;
const confirmed = {state:"CONFIRMED", action:"close", receipt:{status:"CLOSED",close_price:110}} as const;

describe("read-only trade receipt hook", () => {
  beforeEach(() => sessionStorage.clear());

  it("ignores an in-flight receipt after an account change, even if the detail reference stays the same", async () => {
    saveTradeCommandAttempt(sessionStorage, 1, pointer, null);
    let resolve!: (result: TradeCommandOutcome) => void;
    const read = vi.fn(async () => new Promise<TradeCommandOutcome>(done => { resolve = done; }));
    const { result, rerender } = renderHook(({ accountId }) => useTradeCommandReceipt(accountId, "TR-A", read), {initialProps:{accountId:1}});
    await waitFor(() => expect(read).toHaveBeenCalledWith({ ...pointer, accountId:1 }));
    rerender({accountId:2});
    await act(async () => resolve(confirmed));
    expect(result.current.state).toEqual({phase:"clear"});
    expect(read).toHaveBeenCalledTimes(1);
  });

  it("rechecks the same Core-only tuple and never treats failure as a refusal", async () => {
    saveTradeCommandAttempt(sessionStorage, 1, pointer, null);
    const read = vi.fn().mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce(confirmed);
    const { result } = renderHook(() => useTradeCommandReceipt(1, "TR-A", read));
    await waitFor(() => expect(result.current.state).toEqual({phase:"attempt",attempt:pointer,result:null,error:true}));
    act(() => result.current.recheck());
    await waitFor(() => expect(result.current.state).toEqual({phase:"attempt",attempt:pointer,result:confirmed,error:false}));
    expect(read.mock.calls).toEqual([[{...pointer,accountId:1}],[{...pointer,accountId:1}]]);
  });
});
