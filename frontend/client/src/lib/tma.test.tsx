import { describe, expect, it } from "vitest";
import { applyTelegramViewport, getTelegramWebApp, isTelegramLaunchExpired, telegramLaunchAgeSeconds, telegramLaunchClaimedOpenId } from "./tma";

describe("getTelegramWebApp", () => {
  it("is safe when the platform runs as a standalone website", () => {
    expect(getTelegramWebApp()).toBeUndefined();
  });
});

describe("applyTelegramViewport", () => {
  it("maps optional safe-area and theme data without requiring Telegram-only APIs", () => {
    applyTelegramViewport({ colorScheme: "dark", contentSafeAreaInset: { bottom: 24 }, themeParams: { bg_color: "#101820" } });
    expect(document.documentElement.style.getPropertyValue("--tma-safe-bottom")).toBe("24px");
    expect(document.documentElement.dataset.tmaTheme).toBe("dark");
  });
});


describe("telegram launch freshness", () => {
  const nowMs = 1_800_000_000_000;
  const launch = (authDate: number, id: unknown = 101) =>
    `user=${encodeURIComponent(JSON.stringify({ id, first_name: "Fixture" }))}&auth_date=${authDate}&hash=fixturehash`;

  it("mirrors the 300-second server window at its boundary", () => {
    expect(isTelegramLaunchExpired(launch(1_800_000_000 - 300), nowMs)).toBe(false);
    expect(isTelegramLaunchExpired(launch(1_800_000_000 - 301), nowMs)).toBe(true);
    expect(telegramLaunchAgeSeconds(launch(1_800_000_000 - 42), nowMs)).toBe(42);
  });

  it("treats a missing or malformed auth_date as unknown, never as expired proof", () => {
    expect(telegramLaunchAgeSeconds("synthetic-launch", nowMs)).toBeNull();
    expect(isTelegramLaunchExpired("auth_date=soon&hash=fixturehash", nowMs)).toBe(false);
    expect(isTelegramLaunchExpired("auth_date=-5&hash=fixturehash", nowMs)).toBe(false);
  });

  it("reads the claimed actor only as a consistency value", () => {
    expect(telegramLaunchClaimedOpenId(launch(1_800_000_000))).toBe("telegram:101");
    expect(telegramLaunchClaimedOpenId(launch(1_800_000_000, "101"))).toBeNull();
    expect(telegramLaunchClaimedOpenId("user=not-json&auth_date=1800000000")).toBeNull();
    expect(telegramLaunchClaimedOpenId("auth_date=1800000000")).toBeNull();
  });
});
