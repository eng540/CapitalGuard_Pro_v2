import { analystClosedScope, personalClosedScope, type ClosedResultScope } from "@shared/closed-results";
import type { AnalystDays } from "@/components/AnalystScopedMetrics";
import type { AnalystMarket } from "../../../server/core-adapter";
import { workspacePaths, type WorkspaceDestination } from "@shared/workspace-access";

// Exact, same-origin compatibility routes, never inferred from input. Keep deep
// links to the real feature; each old duplicate goes straight to its one route.
export const workspaceAliases = [
  ["/app", workspacePaths.positions],
  ["/studio", workspacePaths.create],
  ["/radar", workspacePaths.audit],
  ["/smart", workspacePaths.audit],
] as const;

export function workspaceSection(path: string): WorkspaceDestination | undefined {
  if (path === "/recommendations" || path === "/signal-discovery") return "positions";
  if (path.startsWith(`${workspacePaths.analysts}/`)) return "analysts";
  return (Object.keys(workspacePaths) as WorkspaceDestination[]).find(id => workspacePaths[id] === path);
}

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


// Reuse the one proof route; accepts only trusted-shape coordinates, no return URL.
export function analystProofHref(code: unknown, ref: unknown, market: unknown, days?: AnalystDays) {
  if (typeof code !== "string" || !/^[A-Z0-9-]{1,40}$/.test(code)
    || typeof ref !== "string" || !/^REC-[A-Z0-9-]{1,36}$/.test(ref)
    || (market !== "Spot" && market !== "Futures")) return null;
  const path = `${workspacePaths.analysts}/${encodeURIComponent(code)}/proof/${encodeURIComponent(ref)}`;
  return days === undefined ? withWorkspaceQuery(path, "", "", {market}) : analystScopeLink(path, market, days);
}


export function closedArchiveSelection(search: string): {scope:ClosedResultScope; ref:string} | null {
  const params = new URLSearchParams(search);
  const scopes = params.getAll("closedScope"), refs = params.getAll("ref");
  const scope = scopes[0], ref = refs[0];
  return scopes.length === 1 && refs.length === 1 && (scope === personalClosedScope || scope === analystClosedScope)
    && ref && ref.length <= 40 && ref.trim() === ref && !/[\u0000-\u001f\u007f]/.test(ref) ? {scope, ref} : null;
}

export function closedArchiveDetailHref(scope: ClosedResultScope, ref: string) {
  return withWorkspaceQuery("/recommendations", "", "", {ref, closedScope: scope});
}

export function closedArchiveReturnHref(selection: ReturnType<typeof closedArchiveSelection>) {
  return withWorkspaceQuery(workspacePaths.positions, "", "#closed-results", {
    closedScope: selection?.scope ?? null, ref: selection?.ref ?? null,
  });
}
