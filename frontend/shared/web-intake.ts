/** Standalone RPC transport for the larger historical intake request envelope. */
export const HISTORICAL_INTAKE_PROCEDURE = "capitalguard.historicalIntake";

export const MAX_WEB_RPC_BATCH = 16;

export type HistoricalCorrectionEntry = {
  id: number;
  method_version: string;
  at: string;
  changes: Record<string, { before: unknown; after: unknown }>;
  note?: string | null;
};
