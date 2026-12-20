import { describe, expect, it, vi } from "vitest";
import { coreReadUserTradeCommandOutcome } from "./core-adapter";

const input = { actorTelegramId: 71, publicRef: "TR-11", idempotencyKey: "opaque-command-key-01", action: "partial", reviewValue:25 } as const;
const env = { CAPITALGUARD_CORE_BASE_URL: "https://core.example", CAPITALGUARD_CORE_API_KEY: "fixture-only" };
const receipt = { status: "ACTIVATED", closed_percent: 25, remaining_open_size_percent: 75, partial_close_price: 110 };

describe("Core management outcome adapter", () => {
  it("reads via a private body-only POST and forwards only the documented receipt fields", async () => {
    const upstream = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({
      state: "CONFIRMED", action: "partial", receipt: { ...receipt, trade_id: 104, _meta: {} }, attempt_id: 5,
    }));
    await expect(coreReadUserTradeCommandOutcome(input, upstream as unknown as typeof fetch, env)).resolves.toEqual({state: "CONFIRMED", action: "partial", receipt});
    expect(upstream).toHaveBeenCalledTimes(1);
    const [url, init] = upstream.mock.calls[0];
    expect(url).toBe("https://core.example/api/webapp/read-models/trader/71/trade-command-outcome");
    expect(init?.method).toBe("POST");
    expect(JSON.parse(String(init?.body))).toEqual({actor_telegram_id: 71, public_ref: "TR-11", action: "partial", review_value:25, idempotency_key: input.idempotencyKey});
  });

  it.each([
    {state:"CONFIRMED", action:"close", receipt:{status:"CLOSED", close_price:110}},
    {state:"CONFIRMED", action:"partial", receipt:{...receipt, closed_percent:"25"}},
    {state:"UNCONFIRMED", action:"partial", receipt},
    {state:"REFUSED", action:"partial", receipt},
  ])("rejects mismatched or invalid receipt %j", async reply => {
    const upstream = vi.fn(async () => Response.json(reply));
    await expect(coreReadUserTradeCommandOutcome(input, upstream as typeof fetch, env)).rejects.toThrow("CAPITALGUARD_CORE_USER_TRADE_OUTCOME_INVALID");
  });
});
