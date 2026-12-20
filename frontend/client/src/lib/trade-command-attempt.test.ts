import { describe, expect, it } from "vitest";
import { readTradeCommandAttempt, saveTradeCommandAttempt, type TradeCommandAttempt } from "./trade-command-attempt";

const attempt = { publicRef: "TR-OWNED", action: "partial", reviewValue:25, idempotencyKey: "opaque-command-key-01" } satisfies TradeCommandAttempt;
function storage() {
  const values = new Map<string, string>();
  return { values, getItem: (key: string) => values.get(key) ?? null, setItem: (key: string, value: string) => { values.set(key, value); } };
}

describe("management attempt pointer", () => {
  it("isolates account, trade, and tab; stores a pointer with no result or payload", () => {
    const tab = storage();
    expect(readTradeCommandAttempt(tab, 1, attempt.publicRef)).toBeNull();
    expect(saveTradeCommandAttempt(tab, 1, attempt, null)).toBe(true);
    expect(readTradeCommandAttempt(tab, 1, attempt.publicRef)).toEqual(attempt);
    expect(readTradeCommandAttempt(tab, 2, attempt.publicRef)).toBeNull();
    expect(readTradeCommandAttempt(tab, 1, "TR-OTHER")).toBeNull();
    expect(readTradeCommandAttempt(storage(), 1, attempt.publicRef)).toBeNull();
    expect(JSON.parse([...tab.values.values()][0])).toEqual(attempt);
    expect(() => saveTradeCommandAttempt(tab, 1, {...attempt, closePercent: 25} as TradeCommandAttempt, null)).toThrow();
  });

  it("never drops an old pointer or rewrites a same-key attempt silently", () => {
    const tab = storage();
    const next = {...attempt, action:"close", reviewValue:undefined, idempotencyKey:  "opaque-command-key-02"} satisfies TradeCommandAttempt;
    expect(saveTradeCommandAttempt(tab, 1, attempt, null)).toBe(true);
    expect(saveTradeCommandAttempt(tab, 1, next, null)).toBe(false);
    expect(saveTradeCommandAttempt(tab, 1, attempt, attempt.idempotencyKey)).toBe(false);
    expect(readTradeCommandAttempt(tab, 1, attempt.publicRef)).toEqual(attempt);
    expect(saveTradeCommandAttempt(tab, 1, next, attempt.idempotencyKey)).toBe(true);
    expect(readTradeCommandAttempt(tab, 1, attempt.publicRef)).toEqual({ publicRef:next.publicRef, action:next.action, idempotencyKey:next.idempotencyKey });
  });
});
