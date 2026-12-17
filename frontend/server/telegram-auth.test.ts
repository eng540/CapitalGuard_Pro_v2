import { describe, expect, it } from "vitest";
import { authenticateTelegramInitData, parseFreshTelegramInitData, telegramAuthRejection } from "./telegram-auth";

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

  it("maps only proven Telegram auth rejections to UNAUTHORIZED", () => {
    for (const code of ["TELEGRAM_AUTH_INVALID", "TELEGRAM_AUTH_EXPIRED", "CAPITALGUARD_TMA_INITDATA_INVALID", "CAPITALGUARD_TMA_AUTH_DENIED"]) {
      const mapped = telegramAuthRejection(new Error(code));
      expect(mapped).not.toBeNull();
      expect(mapped?.code).toBe("UNAUTHORIZED");
      expect(mapped?.message).toBe(code);
    }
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
