import type { AnalystDays } from "@/components/AnalystScopedMetrics";
import type { AnalystMarket } from "../../../server/core-adapter";

export function withWorkspaceQuery(
  path: string,
  search: string,
  hash: string,
  changes: Record<string, string | null>,
) {
  const params = new URLSearchParams(search);
  for (const [key, value] of Object.entries(changes)) {
    if (value === null) params.delete(key);
    else params.set(key, value);
  }
  return `${path}${params.size ? `?${params}` : ""}${hash}`;
}

export function readAnalystScope(search: string) {
  const params = new URLSearchParams(search);
  const requestedMarket = params.get("market"); // Keep market-only proof links compatible.
  const market: AnalystMarket = requestedMarket === "Spot" ? "Spot" : "Futures";
  const dayParams = params.getAll("days");
  const requestedDays = dayParams.length === 1 ? dayParams[0] : null;
  const days: AnalystDays = requestedDays === "7" ? 7 : requestedDays === "90" ? 90 : requestedDays === "365" ? 365 : 30;
  return { market, days, requestedMarket };
}

// Only these view filters travel between dossier and proof. No arbitrary return URL,
// account, authorization, response data or unrelated source parameters are forwarded.
export function analystScopeLink(path: string, market: AnalystMarket, days: AnalystDays, hash = "") {
  return withWorkspaceQuery(path, "", hash, { market, days: String(days) });
}
