// Every destination names what opens it; a locked destination stays
// visible with its reason instead of silently disappearing. The audit
// destination is internal/post-launch and hidden from the user face
// (its route and engine stay intact, nothing is deleted).
export const workspaceDestinations = [
  { id: "positions", path: "/portfolio", label: "مراكزي", opensAr: "للمتداول والمحلل والمالك", inNav: true },
  { id: "create", path: "/analyst/workspace", label: "إنشاء توصية", opensAr: "للمحللين المفعّلين", inNav: true },
  { id: "audit", path: "/historical", label: "التدقيق التاريخي", opensAr: "داخلي", inNav: false },
  { id: "analysts", path: "/analysts", label: "محللون", opensAr: "للمتداول والمحلل والمالك", inNav: true },
  { id: "risk", path: "/risk-studio", label: "مخاطر", opensAr: "للمتداول والمحلل والمالك", inNav: true },
  { id: "operations", path: "/admin", label: "إدارة", opensAr: "لمالك النظام", inNav: true },
] as const;

export type WorkspaceDestination = typeof workspaceDestinations[number]["id"];
export const workspacePaths = Object.fromEntries(workspaceDestinations.map(({ id, path }) => [id, path])) as Record<WorkspaceDestination, typeof workspaceDestinations[number]["path"]>;

export function canOpenWorkspace(role: string | null | undefined, destination: WorkspaceDestination, canCreateRecommendation = false) {
  if (destination === "risk") return role === "trader" || role === "analyst" || role === "admin";
  if (destination === "create") return (role === "admin" || role === "analyst") && canCreateRecommendation;
  if (role === "admin") return true;
  if (role === "analyst") return destination !== "operations";
  // Analyst directory and proof keep the same audience as their former positions gate.
  return role === "trader" && (destination === "positions" || destination === "analysts" || destination === "audit");
}
