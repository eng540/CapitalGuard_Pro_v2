/** One presenter contract, mirroring Core's qualified_display_ref: a stored
 * qualified reference, or null. Manufactured REC-42/legacy-42/#42 never pass. */
export function qualifiedDisplayRef(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const text = value.trim();
  if (!text || /\s/.test(text) || /[<>"']/.test(text)) return null;
  if (/^#?[0-9]+$/.test(text)) return null;
  const manufactured = /^(REC|TRD|AN|USR|TR|UT|BATCH|LEGACY)-[0-9]+$/i;
  if (manufactured.test(text)) return null;
  if (text.includes("/")) {
    const [head, tail] = text.split("/", 2);
    if (manufactured.test(head)) {
      return /^(AN|USR)-[0-9]+$/i.test(head) && /^[RT]-[0-9]+$/i.test(tail ?? "") ? text : null;
    }
    if (text.split("/").slice(1).some(segment => manufactured.test(segment))) return null;
  }
  return text;
}
