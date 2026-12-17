import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { coreReadWorkspaceRole } from "./core-adapter";

const env = { CAPITALGUARD_CORE_BASE_URL: "https://core.example.invalid", CAPITALGUARD_CORE_API_KEY: "fixture" } as NodeJS.ProcessEnv;
const gatewayError = () => new Response("Bad Gateway", { status: 502 });
const role = (value: string) => Response.json({ ok: true, role: value, can_create_recommendation: value === "analyst" });

describe("workspace role read during a brief Core handover", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("retrieves a fresh role across the observed seven-second gateway gap, with the exact same read only", async () => {
    const fetcher = vi.fn<typeof fetch>()
      .mockImplementationOnce(async () => gatewayError())
      .mockImplementationOnce(async () => gatewayError())
      .mockImplementationOnce(async () => gatewayError())
      .mockImplementationOnce(async () => role("analyst"));
    const pending = coreReadWorkspaceRole(123, fetcher, env);
    await vi.advanceTimersByTimeAsync(7_999);
    expect(fetcher).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(1);
    await expect(pending).resolves.toEqual({ role: "analyst", canCreateRecommendation: true });
    expect(fetcher.mock.calls.map(([url, options]) => [String(url), options?.method])).toEqual(
      Array.from({ length: 4 }, () => ["https://core.example.invalid/api/webapp/identity/workspace-role?actor_telegram_id=123", "GET"]),
    );
  });

  it("fails closed after four gateway errors instead of granting a cached or default role", async () => {
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async () => gatewayError());
    const result = expect(coreReadWorkspaceRole(123, fetcher, env)).rejects.toMatchObject({ status: 502 });
    await vi.advanceTimersByTimeAsync(15_000);
    await result;
    expect(fetcher).toHaveBeenCalledTimes(4);
  });

  it("keeps all attempts and waits inside the existing request deadline", async () => {
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async () => gatewayError());
    const result = expect(coreReadWorkspaceRole(123, fetcher, { ...env, CAPITALGUARD_CORE_TIMEOUT_MS: "1000" }))
      .rejects.toThrow("CAPITALGUARD_CORE_TIMEOUT");
    await vi.advanceTimersByTimeAsync(1_000);
    await result;
    expect(fetcher).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(20_000);
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it.each([401, 403, 503])("does not repeat an explicit non-gateway response (%s)", async status => {
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async () => Response.json({ detail: "fixture" }, { status }));
    await expect(coreReadWorkspaceRole(123, fetcher, env)).rejects.toMatchObject({ status });
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it("returns the ordinary inactive user value, and never retries malformed role data", async () => {
    const fetcher = vi.fn<typeof fetch>().mockImplementationOnce(async () => role("user"))
      .mockImplementationOnce(async () => role("unknown"));
    await expect(coreReadWorkspaceRole(123, fetcher, env)).resolves.toEqual({ role: "user", canCreateRecommendation: false });
    await expect(coreReadWorkspaceRole(123, fetcher, env)).rejects.toThrow("CAPITALGUARD_CORE_WORKSPACE_ROLE_INVALID");
    expect(fetcher).toHaveBeenCalledTimes(2);
  });
});
