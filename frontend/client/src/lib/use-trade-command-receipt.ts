import { useEffect, useRef, useState } from "react";
import type { TradeCommandOutcome } from "@shared/trade-command-outcome";
import { readTradeCommandAttempt, type TradeCommandAttempt } from "./trade-command-attempt";

type ReceiptRead = (input: TradeCommandAttempt & { accountId: number }) => Promise<TradeCommandOutcome>;
type State = { phase: "idle" | "reading" | "blocked-storage" }
  | { phase: "clear" }
  | { phase: "attempt"; attempt: TradeCommandAttempt; result: TradeCommandOutcome | null; error: boolean };

export function useTradeCommandReceipt(accountId: number | undefined, publicRef: string | null, read: ReceiptRead, defer = false) {
  const readNow = useRef(read);
  readNow.current = read;
  const [version, setVersion] = useState(0);
  const [checkpoint, setCheckpoint] = useState<{ accountId: number; publicRef: string; version: number; state: State } | null>(null);
  const state: State = !accountId || !publicRef ? { phase: "idle" }
    : checkpoint?.accountId === accountId && checkpoint.publicRef === publicRef && checkpoint.version === version
      ? checkpoint.state : { phase: "reading" };
  useEffect(() => {
    if (!accountId || !publicRef || defer) return;
    let current = true;
    const publish = (state: State) => {
      if (current) setCheckpoint({ accountId, publicRef, version, state });
    };
    let attempt: TradeCommandAttempt | null;
    try { attempt = readTradeCommandAttempt(window.sessionStorage, accountId, publicRef); }
    catch { publish({ phase: "blocked-storage" }); return; }
    if (attempt === null) { publish({ phase: "clear" }); return; }
    const pointer = attempt;
    publish({ phase: "attempt", attempt: pointer, result: null, error: false });
    void (async () => {
      try {
        const result = await readNow.current({ ...pointer, accountId });
        publish({ phase: "attempt", attempt: pointer, result, error: false });
      } catch {
        publish({ phase: "attempt", attempt: pointer, result: null, error: true });
      }
    })();
    return () => { current = false; };
  }, [accountId, publicRef, version, defer]);
  return { state, recheck: () => setVersion(current => current + 1) };
}
