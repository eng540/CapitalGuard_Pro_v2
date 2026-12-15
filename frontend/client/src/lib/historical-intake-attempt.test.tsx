import { beforeEach, describe, expect, it, vi } from "vitest";
import { historicalIntakeAttempts } from "./historical-intake-attempt";

beforeEach(() => { sessionStorage.clear(); vi.restoreAllMocks(); });

const payload = { secretFixture: "never persist this input" };

describe("historical intake retry memory", () => {
  it("keeps only a fingerprint and key, isolates forms, and clears only on matching success", async () => {
    const first = historicalIntakeAttempts("historical");
    const attempt = await first.prepare("fixture account", payload);
    const raw = sessionStorage.getItem(attempt.slot)!;
    expect(JSON.parse(raw)).toEqual({ fingerprint: expect.stringMatching(/^[a-f0-9]{64}$/), key: attempt.key });
    expect(raw).not.toContain(payload.secretFixture);
    expect(attempt.slot).not.toContain("fixture account");
    first.confirm(attempt.slot, "old-key");
    const reloaded = historicalIntakeAttempts("historical");
    expect(await reloaded.prepare("fixture account", payload)).toEqual(attempt);
    expect((await historicalIntakeAttempts("smart-dropzone").prepare("fixture account", payload)).key).not.toBe(attempt.key);
    reloaded.confirm(attempt.slot, attempt.key);
    expect(sessionStorage.getItem(attempt.slot)).toBeNull();
    expect((await historicalIntakeAttempts("historical").prepare("fixture account", payload)).key).not.toBe(attempt.key);
  });

  it("keeps a newly issued key in-page when changing content but storage write fails", async () => {
    const memory = historicalIntakeAttempts("historical");
    const first = await memory.prepare("owner", payload);
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("blocked"); });
    const changed = await memory.prepare("owner", { different: true });
    expect(changed.key).not.toBe(first.key);
    expect(await memory.prepare("owner", { different: true })).toEqual(changed);
  });
  it("does not let a late confirmation from another instance delete a newer key", async () => {
    const first = historicalIntakeAttempts("historical");
    const stale = await first.prepare("owner", payload);
    const second = historicalIntakeAttempts("historical");
    const changed = { different: true };
    const newer = await second.prepare("owner", changed);
    expect(newer.key).not.toBe(stale.key);
    first.confirm(stale.slot, stale.key);
    expect(await first.prepare("owner", changed)).toEqual(newer);
    expect(await historicalIntakeAttempts("historical").prepare("owner", changed)).toEqual(newer);
    second.confirm(newer.slot, newer.key);
    expect(sessionStorage.getItem(newer.slot)).toBeNull();
  });
});
