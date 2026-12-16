import { afterEach, describe, expect, it, vi } from "vitest";
import { ENV } from "./env";
import { invokeLLM } from "./llm";

const previousKey = ENV.forgeApiKey;
afterEach(() => { ENV.forgeApiKey = previousKey; vi.unstubAllGlobals(); });

describe("bounded analysis provider request", () => {
  it("makes one bounded request and does not relay provider error contents", async () => {
    ENV.forgeApiKey = "fixture-provider-key-not-for-live-use";
    const network = vi.fn(async (_url: unknown, _opts: RequestInit) => new Response("not-for-client", { status: 503 }));
    vi.stubGlobal("fetch", network);
    await expect(invokeLLM({ messages: [{ role: "user", content: "fixture" }] })).rejects.toThrow(/^AI_ANALYSIS_PROVIDER_503$/);
    expect(network).toHaveBeenCalledTimes(1);
    expect(network.mock.calls[0][1]).toMatchObject({ signal: expect.any(AbortSignal), redirect: "error" });
  });
});
