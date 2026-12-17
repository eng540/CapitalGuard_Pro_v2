import { describe, expect, it } from "vitest";
import { authenticateTelegramInitData, classifyTelegramAuthFailure, parseFreshTelegramInitData, TELEGRAM_AUTH_SERVICE_MESSAGE, TelegramAuthRejectionError, telegramAuthRejection, telegramAuthServiceError } from "./telegram-auth";

const NOW_MS = 1_780_000_000_000;

function initData(overrides: Record<string, string> = {}) {
  const params = new URLSearchParams({
    user: JSON.stringify({ id: 123456, first_name: "Capital", last_name: "Guard", username: "capitalguard" }),
    auth_date: String(Math.floor(NOW_MS / 1000) - 30),
    hash: "telegram-signature-validated-by-core",
    ...overrides,
  });
  return params.toString();
}

describe("Telegram-first authentication", () => {
  it("creates a Web identity only after Core confirms a fresh Telegram payload", async () => {
    const identity = await authenticateTelegramInitData(initData(), async () => ({ telegram_id: 123456, role: "analyst" }), NOW_MS);
    expect(identity).toEqual({
      openId: "telegram:123456",
      name: "Capital Guard",
      loginMethod: "telegram_mini_app",
      role: "analyst",
    });
  });

  it("requires the Core identity to match the parsed Telegram identity", async () => {
    await expect(authenticateTelegramInitData(initData(), async () => ({ telegram_id: 222 }), NOW_MS))
      .rejects.toThrow("TELEGRAM_AUTH_INVALID");
  });

  it("rejects a signature rejected by Core before creating an identity", async () => {
    await expect(
      authenticateTelegramInitData(initData(), async () => {
        throw new Error("CAPITALGUARD_TMA_INITDATA_INVALID");
      }, NOW_MS),
    ).rejects.toThrow("CAPITALGUARD_TMA_INITDATA_INVALID");
  });

  it("rejects expired, future-dated, and malformed Telegram data", () => {
    expect(() => parseFreshTelegramInitData(initData({ auth_date: String(Math.floor(NOW_MS / 1000) - 301) }), NOW_MS)).toThrow("TELEGRAM_AUTH_EXPIRED");
    expect(() => parseFreshTelegramInitData(initData({ auth_date: String(Math.floor(NOW_MS / 1000) + 61) }), NOW_MS)).toThrow("TELEGRAM_AUTH_INVALID");
    expect(() => parseFreshTelegramInitData(initData({ user: "not-json" }), NOW_MS)).toThrow("TELEGRAM_AUTH_INVALID");
  });

  it("propagates a Core auth denial as its own fixed code", async () => {
    await expect(
      authenticateTelegramInitData(initData(), async () => {
        throw new Error("CAPITALGUARD_TMA_AUTH_DENIED");
      }, NOW_MS),
    ).rejects.toThrow("CAPITALGUARD_TMA_AUTH_DENIED");
  });

  it("treats a malformed verifier result as a contract failure, not a user denial", async () => {
    for (const broken of [{}, { telegram_id: -4 }, { telegram_id: Number.MAX_SAFE_INTEGER + 1 }, { telegram_id: 123456, role: "superuser" }]) {
      await expect(authenticateTelegramInitData(initData(), async () => broken as { telegram_id: number }, NOW_MS))
        .rejects.toThrow("CAPITALGUARD_TMA_VERIFY_CONTRACT_INVALID");
    }
    expect(telegramAuthRejection(new Error("CAPITALGUARD_TMA_VERIFY_CONTRACT_INVALID"))).toBeNull();
  });

  it("serves a fixed public 5xx with bounded diagnostics for non-rejection failures", () => {
    expect(classifyTelegramAuthFailure(new Error("CAPITALGUARD_CORE_UNAVAILABLE"))).toBe("core_unavailable");
    expect(classifyTelegramAuthFailure(new Error("CAPITALGUARD_CORE_TIMEOUT"))).toBe("core_timeout");
    expect(classifyTelegramAuthFailure(new Error("CAPITALGUARD_CORE_API_403:Core service authorization rejected"))).toBe("core_service_key_rejected");
    expect(classifyTelegramAuthFailure(new Error("CAPITALGUARD_TMA_VERIFY_CONTRACT_INVALID"))).toBe("verify_contract_invalid");
    expect(classifyTelegramAuthFailure(new Error("CAPITALGUARD_CORE_API_502:Bad Gateway"))).toBe("core_api_5xx");
    expect(classifyTelegramAuthFailure(new Error("TELEGRAM_WEB_USER_NOT_PERSISTED"))).toBe("user_persistence_failed");
    expect(classifyTelegramAuthFailure(new Error("socket closed at core.internal:8080"))).toBe("unexpected");
    expect(classifyTelegramAuthFailure("not-an-error")).toBe("unexpected");

    const raw = new Error("socket closed at core.internal:8080");
    const mapped = telegramAuthServiceError(raw);
    expect(mapped.code).toBe("INTERNAL_SERVER_ERROR");
    expect(mapped.message).toBe(TELEGRAM_AUTH_SERVICE_MESSAGE);
    expect(mapped.message).not.toContain("socket");
    expect(mapped.message).not.toContain("core.internal");
  });

  it("maps only typed Telegram auth rejections to FORBIDDEN", () => {
    for (const code of ["TELEGRAM_AUTH_INVALID", "TELEGRAM_AUTH_EXPIRED", "CAPITALGUARD_TMA_INITDATA_INVALID", "CAPITALGUARD_TMA_AUTH_DENIED"]) {
      const mapped = telegramAuthRejection(new TelegramAuthRejectionError(code));
      expect(mapped).not.toBeNull();
      expect(mapped?.code).toBe("FORBIDDEN");
      expect(mapped?.message).toBe(code);
    }
  });

  it("never maps an untyped error to FORBIDDEN, even when its text matches a deny code", () => {
    for (const code of ["TELEGRAM_AUTH_INVALID", "TELEGRAM_AUTH_EXPIRED", "CAPITALGUARD_TMA_INITDATA_INVALID", "CAPITALGUARD_TMA_AUTH_DENIED"]) {
      expect(telegramAuthRejection(new Error(code))).toBeNull();
    }
  });

  it("raises typed rejections from verification and untyped errors for contract failures", async () => {
    const denied = await authenticateTelegramInitData(initData(), async () => {
      throw new Error("CAPITALGUARD_TMA_AUTH_DENIED");
    }, NOW_MS).catch((error: unknown) => error);
    expect(denied).toBeInstanceOf(TelegramAuthRejectionError);
    expect((denied as Error).message).toBe("CAPITALGUARD_TMA_AUTH_DENIED");

    const contract = await authenticateTelegramInitData(initData(), async () => ({} as { telegram_id: number }), NOW_MS).catch((error: unknown) => error);
    expect(contract).not.toBeInstanceOf(TelegramAuthRejectionError);
    expect((contract as Error).message).toBe("CAPITALGUARD_TMA_VERIFY_CONTRACT_INVALID");
  });

  it("never disguises an upstream or server failure as an auth rejection", () => {
    for (const failure of [
      new Error("CAPITALGUARD_CORE_UNAVAILABLE"),
      new Error("CAPITALGUARD_CORE_TIMEOUT"),
      new Error("CAPITALGUARD_CORE_API_403:Core service authorization rejected"),
      new Error("CAPITALGUARD_CORE_API_500:Internal Server Error"),
      new Error("TELEGRAM_WEB_USER_NOT_PERSISTED"),
      "not-an-error",
      null,
    ]) {
      expect(telegramAuthRejection(failure)).toBeNull();
    }
  });
});
