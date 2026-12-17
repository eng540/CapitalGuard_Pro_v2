import { beforeEach, describe, expect, it, vi } from "vitest";
import { historicalIntakeAttempts } from "./historical-intake-attempt";

beforeEach(() => { sessionStorage.clear(); vi.restoreAllMocks(); });

const payload = { secretFixture: "never persist this input" };

describe("historical intake retry memory", () => {
  it("keeps only a fingerprint and key, isolates accounts, and clears only on matching success", async () => {
    const first = historicalIntakeAttempts();
    const attempt = await first.prepare("fixture account", payload);
    const raw = sessionStorage.getItem(attempt.slot)!;
    expect(JSON.parse(raw)).toEqual({ fingerprint: expect.stringMatching(/^[a-f0-9]{64}$/), key: attempt.key });
    expect(raw).not.toContain(payload.secretFixture);
    expect(attempt.slot).not.toContain("fixture account");
    first.confirm(attempt.slot, "old-key");
    const reloaded = historicalIntakeAttempts();
    expect(await reloaded.prepare("fixture account", payload)).toEqual(attempt);
    expect((await historicalIntakeAttempts().prepare("different fixture account", payload)).key).not.toBe(attempt.key);
    reloaded.confirm(attempt.slot, attempt.key);
    expect(sessionStorage.getItem(attempt.slot)).toBeNull();
    expect((await historicalIntakeAttempts().prepare("fixture account", payload)).key).not.toBe(attempt.key);
  });

  it("preserves unresolved Radar identity when retrying the same payload after migration", async () => {
    const old = await historicalIntakeAttempts().prepare("owner", payload);
    const legacySlot = old.slot.replace(":historical:", ":smart-dropzone:");
    sessionStorage.setItem(legacySlot, sessionStorage.getItem(old.slot)!);
    sessionStorage.removeItem(old.slot);
    const current = historicalIntakeAttempts();
    expect(await current.prepare("owner", payload)).toEqual({ slot: legacySlot, key: old.key });
    expect((await current.prepare("other owner", payload)).key).not.toBe(old.key);
    current.confirm(legacySlot, old.key);
    expect(sessionStorage.getItem(legacySlot)).toBeNull();
  });
  it("keeps a newly issued key in-page when changing content but storage write fails", async () => {
    const memory = historicalIntakeAttempts();
    const first = await memory.prepare("owner", payload);
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("blocked"); });
    const changed = await memory.prepare("owner", { different: true });
    expect(changed.key).not.toBe(first.key);
    expect(await memory.prepare("owner", { different: true })).toEqual(changed);
  });
  it("does not let a late confirmation from another instance delete a newer key", async () => {
    const first = historicalIntakeAttempts();
    const stale = await first.prepare("owner", payload);
    const second = historicalIntakeAttempts();
    const changed = { different: true };
    const newer = await second.prepare("owner", changed);
    expect(newer.key).not.toBe(stale.key);
    first.confirm(stale.slot, stale.key);
    expect(await first.prepare("owner", changed)).toEqual(newer);
    expect(await historicalIntakeAttempts().prepare("owner", changed)).toEqual(newer);
    second.confirm(newer.slot, newer.key);
    expect(sessionStorage.getItem(newer.slot)).toBeNull();
  });
});
