/** Same-tab retry memory for one outstanding submission per authenticated account.
 * No raw form data or account identifier is persisted; nothing is submitted on load.
 */
export function historicalIntakeAttempts() {
  type Attempt = { fingerprint: string; key: string };
  // Only failed persistence needs a fallback. If storage was readable, remember
  // the value we failed to replace and defer to any newer value from another form instance.
  const fallback = new Map<string, { attempt: Attempt; prior: string | null | undefined }>();

  async function digest(value: string) {
    const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value));
    return Array.from(new Uint8Array(bytes), byte => byte.toString(16).padStart(2, "0")).join("");
  }

  function stored(slot: string) {
    try { return window.sessionStorage.getItem(slot); } catch { return undefined; }
  }

  function parse(raw: string | null | undefined): Attempt | undefined {
    if (typeof raw !== "string") return;
    try {
      const value = JSON.parse(raw) as Partial<Attempt> | null;
      if (typeof value?.fingerprint === "string" && /^[a-f0-9]{64}$/.test(value.fingerprint) &&
          typeof value.key === "string" && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(value.key)) {
        return { fingerprint: value.fingerprint, key: value.key };
      }
    } catch { /* Ignore malformed storage. */ }
  }

  async function slots(account: string) {
    const owner = await digest(JSON.stringify(["historical-intake-account-v1", account]));
    return [`cg:historical-intake:v1:historical:${owner}`, `cg:historical-intake:v1:smart-dropzone:${owner}`] as const;
  }

  function at(slot: string) {
    const raw = stored(slot);
    const local = fallback.get(slot);
    return local && (raw === undefined || raw === local.prior) ? local.attempt : parse(raw);
  }

  async function outstanding(account: string) {
    return (await slots(account)).flatMap(slot => {
      const attempt = at(slot);
      return attempt ? [{ slot, ...attempt }] : [];
    });
  }

  return {
    outstanding,
    async match(account: string, payload: unknown) {
      const fingerprint = await digest(JSON.stringify(["historical-intake-payload-v1", account, payload]));
      return (await outstanding(account)).find(attempt => attempt.fingerprint === fingerprint);
    },
    async prepare(account: string, payload: unknown) {
      const [[slot, legacySlot], fingerprint] = await Promise.all([
        slots(account), digest(JSON.stringify(["historical-intake-payload-v1", account, payload])),
      ]);
      const raw = stored(slot);
      const local = fallback.get(slot);
      const useLocal = local && (raw === undefined || raw === local.prior);
      if (!useLocal) fallback.delete(slot);
      const last = useLocal ? local.attempt : parse(raw);
      if (last?.fingerprint === fingerprint) return { slot, key: last.key };
      // Retry an unresolved Radar submission with its original key when the same
      // content is supplied through the unified form after deployment.
      const legacy = parse(stored(legacySlot));
      if (legacy?.fingerprint === fingerprint) return { slot: legacySlot, key: legacy.key };
      const attempt = { fingerprint, key: crypto.randomUUID() };
      try {
        window.sessionStorage.setItem(slot, JSON.stringify(attempt));
        fallback.delete(slot);
      } catch {
        fallback.set(slot, { attempt, prior: raw });
      }
      return { slot, key: attempt.key };
    },
    confirm(slot: string, key: string) {
      if (fallback.get(slot)?.attempt.key === key) fallback.delete(slot);
      // Never remove a value on the strength of a cached or fallback key.
      if (parse(stored(slot))?.key !== key) return;
      try { window.sessionStorage.removeItem(slot); } catch { /* Storage unavailable. */ }
    },
  };
}
