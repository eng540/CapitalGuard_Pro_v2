export const workspaceDestinations = [
  { id: "positions", path: "/portfolio", label: "مراكزي" },
  { id: "create", path: "/analyst/workspace", label: "إنشاء توصية" },
  { id: "audit", path: "/historical", label: "تدقيق قناة" },
  { id: "analysts", path: "/analysts", label: "محللون" },
  { id: "risk", path: "/risk-studio", label: "مخاطر" },
  { id: "operations", path: "/admin", label: "إدارة" },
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
