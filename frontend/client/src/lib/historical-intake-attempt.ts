/** Same-tab retry memory for one outstanding submission per authenticated account and form.
 * No raw form data or account identifier is persisted; nothing is submitted on load.
 */
export function historicalIntakeAttempts(form: "historical" | "smart-dropzone") {
  type Attempt = { fingerprint: string; key: string };
  const inPage = new Map<string, Attempt>();

  async function digest(value: string) {
    const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value));
    return Array.from(new Uint8Array(bytes), byte => byte.toString(16).padStart(2, "0")).join("");
  }

  function read(slot: string): Attempt | undefined {
    const local = inPage.get(slot);
    if (local) return local;
    try {
      const saved = window.sessionStorage.getItem(slot);
      if (saved === null) return;
      const value = JSON.parse(saved) as Partial<Attempt> | null;
      if (typeof value?.fingerprint === "string" && /^[a-f0-9]{64}$/.test(value.fingerprint) &&
          typeof value.key === "string" && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(value.key)) {
        return { fingerprint: value.fingerprint, key: value.key };
      }
    } catch { /* Keep the previous in-page retry behavior if storage is unavailable. */ }
  }

  return {
    async prepare(account: string, payload: unknown) {
      const [owner, fingerprint] = await Promise.all([
        digest(JSON.stringify(["historical-intake-account-v1", account])),
        digest(JSON.stringify(["historical-intake-payload-v1", account, payload])),
      ]);
      const slot = `cg:historical-intake:v1:${form}:${owner}`;
      const last = read(slot);
      if (last?.fingerprint === fingerprint) return { slot, key: last.key };
      const attempt = { fingerprint, key: crypto.randomUUID() };
      inPage.set(slot, attempt);
      try { window.sessionStorage.setItem(slot, JSON.stringify(attempt)); } catch { /* In-page fallback. */ }
      return { slot, key: attempt.key };
    },
    confirm(slot: string, key: string) {
      if (read(slot)?.key !== key) return;
      inPage.delete(slot);
      try { window.sessionStorage.removeItem(slot); } catch { /* No storage to clear. */ }
    },
  };
}
