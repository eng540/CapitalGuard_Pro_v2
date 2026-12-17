import { TRPCError } from "@trpc/server";
import { z } from "zod";
import { coreVerifyTelegramInitData } from "./core-adapter";

const MAX_TELEGRAM_AUTH_AGE_SECONDS = 5 * 60;
const MAX_FUTURE_SKEW_SECONDS = 60;

const telegramUserSchema = z.object({
  id: z.number().int().positive(),
  first_name: z.string().trim().min(1).max(128),
  last_name: z.string().trim().max(128).optional(),
  username: z.string().trim().max(64).optional(),
});

export type TelegramWebIdentity = {
  openId: string;
  name: string;
  loginMethod: "telegram_mini_app";
  role?: "user" | "trader" | "analyst" | "admin";
};

/** A proven Telegram auth rejection. Only verification and local initData
 * validation may raise this type; downstream (persistence, session, cookie)
 * failures can never be one, even if their text matches a known deny code. */
export class TelegramAuthRejectionError extends Error {
  readonly reason: string;
  constructor(reason: string) {
    super(reason);
    this.name = "TelegramAuthRejectionError";
    this.reason = reason;
  }
}

function authError(code: string): TelegramAuthRejectionError {
  return new TelegramAuthRejectionError(code);
}

/** Maps a proven Telegram auth rejection to an honest FORBIDDEN (HTTP 403); returns null for every other failure. */
export function telegramAuthRejection(error: unknown): TRPCError | null {
  if (error instanceof TelegramAuthRejectionError) {
    return new TRPCError({ code: "FORBIDDEN", message: error.reason });
  }
  return null;
}

// Fixed public copy for every non-rejection auth failure. Clients never see
// upstream or internal error text; the server log carries only this bounded
// classification, never exception text, initData, tokens or payloads.
export const TELEGRAM_AUTH_SERVICE_MESSAGE = "TELEGRAM_AUTH_SERVICE_UNAVAILABLE";

export function classifyTelegramAuthFailure(error: unknown): string {
  const code = error instanceof Error ? error.message : "";
  if (code === "CAPITALGUARD_CORE_UNAVAILABLE") return "core_unavailable";
  if (code === "CAPITALGUARD_CORE_TIMEOUT" || code === "CAPITALGUARD_CORE_CANCELLED") return "core_timeout";
  if (code === "CAPITALGUARD_CORE_API_401" || code === "CAPITALGUARD_CORE_API_403:Core service authorization rejected") return "core_service_key_rejected";
  if (code === "CAPITALGUARD_TMA_VERIFY_CONTRACT_INVALID") return "verify_contract_invalid";
  if (code === "TELEGRAM_WEB_USER_NOT_PERSISTED") return "user_persistence_failed";
  if (code.startsWith("CAPITALGUARD_CORE_API_5")) return "core_api_5xx";
  if (code.startsWith("CAPITALGUARD_CORE_API_")) return "core_api_other";
  return "unexpected";
}

/** Converts a non-rejection auth failure into a fixed public 5xx with a bounded server-side diagnostic. */
export function telegramAuthServiceError(error: unknown): TRPCError {
  console.error("Telegram auth failure (%s)", classifyTelegramAuthFailure(error));
  return new TRPCError({ code: "INTERNAL_SERVER_ERROR", message: TELEGRAM_AUTH_SERVICE_MESSAGE });
}

/** Parses only after Core has verified Telegram's HMAC signature. */
export function parseFreshTelegramInitData(initData: string, nowMs = Date.now()): TelegramWebIdentity {
  const params = new URLSearchParams(initData);
  const rawUser = params.get("user");
  const rawAuthDate = params.get("auth_date");
  if (!rawUser || !rawAuthDate) throw authError("TELEGRAM_AUTH_INVALID");

  const authDate = Number(rawAuthDate);
  if (!Number.isSafeInteger(authDate) || authDate <= 0) throw authError("TELEGRAM_AUTH_INVALID");

  const nowSeconds = Math.floor(nowMs / 1000);
  if (authDate > nowSeconds + MAX_FUTURE_SKEW_SECONDS) throw authError("TELEGRAM_AUTH_INVALID");
  if (nowSeconds - authDate > MAX_TELEGRAM_AUTH_AGE_SECONDS) throw authError("TELEGRAM_AUTH_EXPIRED");

  try {
    const user = telegramUserSchema.parse(JSON.parse(rawUser));
    const name = [user.first_name, user.last_name].filter(Boolean).join(" ").trim();
    return {
      openId: `telegram:${user.id}`,
      name: name || user.username || `Telegram ${user.id}`,
      loginMethod: "telegram_mini_app",
    };
  } catch {
    throw authError("TELEGRAM_AUTH_INVALID");
  }
}

export async function authenticateTelegramInitData(
  initData: string,
  verify: (value: string) => Promise<{ telegram_id: number; role?: TelegramWebIdentity["role"] }> = coreVerifyTelegramInitData,
  nowMs = Date.now(),
): Promise<TelegramWebIdentity> {
  if (!initData.trim() || initData.length > 10_000) throw authError("TELEGRAM_AUTH_INVALID");
  let verified: { telegram_id: number; role?: TelegramWebIdentity["role"] };
  try {
    verified = await verify(initData);
  } catch (error) {
    // Only the verifier's own fixed deny codes become typed rejections, and
    // only here at the verification boundary; every other verifier failure
    // (contract, outage, service key, transport) stays an untyped error.
    if (error instanceof Error && (error.message === "CAPITALGUARD_TMA_AUTH_DENIED" || error.message === "CAPITALGUARD_TMA_INITDATA_INVALID")) {
      throw new TelegramAuthRejectionError(error.message);
    }
    throw error;
  }
  // A malformed verifier result is a service contract failure, not a user denial.
  if (!verified || typeof verified.telegram_id !== "number" || !Number.isSafeInteger(verified.telegram_id) || verified.telegram_id <= 0
    || (verified.role !== undefined && verified.role !== "user" && verified.role !== "admin" && verified.role !== "analyst" && verified.role !== "trader")) {
    throw new Error("CAPITALGUARD_TMA_VERIFY_CONTRACT_INVALID");
  }
  const identity = parseFreshTelegramInitData(initData, nowMs);
  if (identity.openId !== `telegram:${verified.telegram_id}`) throw authError("TELEGRAM_AUTH_INVALID");
  return verified.role ? { ...identity, role: verified.role } : identity;
}
