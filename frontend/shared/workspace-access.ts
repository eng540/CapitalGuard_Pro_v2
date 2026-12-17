export const workspaceDestinations = [
  { id: "positions", path: "/portfolio", label: "مراكزي وتوصياتي" },
  { id: "create", path: "/analyst/workspace", label: "إنشاء توصية" },
  { id: "audit", path: "/historical", label: "التدقيق التاريخي" },
  { id: "operations", path: "/admin", label: "العمليات" },
] as const;

export type WorkspaceDestination = typeof workspaceDestinations[number]["id"];
export function canOpenWorkspace(role: string | null | undefined, destination: WorkspaceDestination, canCreateRecommendation = false) {
  if (destination === "create") return (role === "admin" || role === "analyst") && canCreateRecommendation;
  if (role === "admin") return true;
  if (role === "analyst") return destination !== "operations";
  return role === "trader" && destination === "positions";
}
