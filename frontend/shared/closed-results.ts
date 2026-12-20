export const personalClosedScope = "PERSONAL_CLOSED_TRADES";
export const analystClosedScope = "OWN_ANALYST_CLOSED_RECOMMENDATIONS";
export const closedResultScopes = [personalClosedScope, analystClosedScope] as const;
export type ClosedResultScope = typeof closedResultScopes[number];
export const closedResultEvidenceVersion = "closed-result-evidence.1";
export const closedResultMissing = "لا يوجد دليل متاح لهذا السجل من هذا الحساب.";
