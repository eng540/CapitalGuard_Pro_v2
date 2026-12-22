import { historicalIntakeCopy as copy } from "./arabic-user-copy.generated";
import { TELEGRAM_LAUNCH_REQUIRED } from "./telegram-launch";

/** Standalone RPC transport for the larger historical intake request envelope. */
export const HISTORICAL_INTAKE_PROCEDURE = "capitalguard.historicalIntake";

export const MAX_WEB_RPC_BATCH = 16;

/** Core's unified manual-card descriptor: Web renders it, never re-derives it. */
export type HistoricalManualCard = {
  kind: "AI_INCOMPLETE" | "PROVIDER_FAILURE" | "NOT_A_RECOMMENDATION" | "CONTRADICTION" | string;
  kind_ar: string;
  available?: boolean;
  button_ar?: string;
  read_values?: Record<string, unknown>;
  missing_fields?: string[];
  denominator?: string;
  official_denominator?: boolean;
  result_label_ar?: string;
  source?: { channel_title?: string | null; published_at?: string | null } | null;
};

export type HistoricalCorrectionEntry = {
  id: number;
  method_version: string;
  at: string;
  changes: Record<string, { before: unknown; after: unknown }>;
  note?: string | null;
};

const submitCopy = new Set<string>([...Object.values(copy.submit), TELEGRAM_LAUNCH_REQUIRED]);

/** Presentation only: allow known Arabic copy, never pass upstream text through. */
export function historicalIntakeSubmitMessage(raw: unknown, code?: string): string {
  const text = typeof raw === "string" ? raw : "";
  if (submitCopy.has(text)) return text;
  if (code === "UNAUTHORIZED" || text === "CAPITALGUARD_TMA_SESSION_REQUIRED") return TELEGRAM_LAUNCH_REQUIRED;
  if (code === "FORBIDDEN" || text === "CAPITALGUARD_CORE_API_403:Workspace role required") return copy.submit.role;
  if (code === "TOO_MANY_REQUESTS" || /^CAPITALGUARD_CORE_API_429(?::|$)/.test(text)) return copy.submit.rate;
  if (code === "PAYLOAD_TOO_LARGE" || /^CAPITALGUARD_CORE_API_413(?::|$)/.test(text)) return copy.submit.size;
  if (text === "CAPITALGUARD_CORE_TIMEOUT" || /^CAPITALGUARD_CORE_API_(408|504)(?::|$)/.test(text)) return copy.submit.timeout;
  if (text === "CAPITALGUARD_CORE_UNAVAILABLE" || /^CAPITALGUARD_CORE_API_(401|403|5\d\d)(?::|$)/.test(text)) return copy.submit.unavailable;
  const detail = text.replace(/^CAPITALGUARD_CORE_API_422:/, "");
  if (detail === "Historical intake requires between 1 and 5000 items" || detail === "items must contain between 1 and 5000 records") return copy.submit.itemCount;
  if (detail === "Invalid historical intake idempotency key" || detail.startsWith("Historical intake requires a valid operation key.")) return copy.submit.key;
  if (detail === "Historical intake operation identity could not be verified") return copy.submit.identity;
  if (/^Unsupported Web historical (source kind|input mode) \(allowed:/.test(detail)) return copy.submit.source;
  if (code === "BAD_REQUEST" || code === "PARSE_ERROR" || code === "UNSUPPORTED_MEDIA_TYPE" || detail !== text) return copy.submit.invalid;
  return copy.submit.unknown;
}

export function historicalIntakeItemReason(reason: unknown): string | null {
  if (typeof reason !== "string" || reason.length === 0) return null;
  if (reason === "raw_text exceeds 50000 characters; item not read" || reason === copy.item.tooLong) return copy.item.tooLong;
  if (reason === "Duplicate content within intake batch" || reason === copy.item.duplicate) return copy.item.duplicate;
  return copy.item.unknown;
}
