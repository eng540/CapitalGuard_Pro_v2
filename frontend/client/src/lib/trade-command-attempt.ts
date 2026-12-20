import { tradeCommandOutcomeInput } from "@shared/trade-command-outcome";
import type { z } from "zod";

export type TradeCommandAttempt = z.infer<typeof tradeCommandOutcomeInput>;

// A tab-local Core lookup pointer. Numeric review terms are kept only to check
// the fingerprint for partial close or entry; no receipt or write path uses this.
const slot = (accountId: number, publicRef: string) => `capitalguard.trade-command.v1:${accountId}:${publicRef}`;
export function readTradeCommandAttempt(storage: Pick<Storage, "getItem">, accountId: number, publicRef: string): TradeCommandAttempt | null {
  const raw = storage.getItem(slot(accountId, publicRef));
  if (raw === null) return null;
  const parsed = tradeCommandOutcomeInput.safeParse(JSON.parse(raw));
  if (!parsed.success || parsed.data.publicRef !== publicRef) throw new Error("Invalid management attempt pointer");
  return parsed.data;
}

export function saveTradeCommandAttempt(storage: Pick<Storage, "getItem" | "setItem">, accountId: number, attempt: TradeCommandAttempt, replaceKey: string | null): boolean {
  const next = tradeCommandOutcomeInput.parse(attempt);
  const present = readTradeCommandAttempt(storage, accountId, attempt.publicRef);
  if ((present?.idempotencyKey ?? null) !== replaceKey || present?.idempotencyKey === next.idempotencyKey) return false;
  const key = slot(accountId, next.publicRef);
  storage.setItem(key, JSON.stringify(next));
  return readTradeCommandAttempt(storage, accountId, next.publicRef)?.idempotencyKey === next.idempotencyKey;
}
