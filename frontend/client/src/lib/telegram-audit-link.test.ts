import { describe, expect, it } from "vitest";
import { inspectTelegramAuditLink } from "./telegram-audit-link";

describe("Telegram channel audit link shapes", () => {
  it.each([
    ["  HTTPS://T.ME/FixTure_Channel/  ", "https://t.me/fixture_channel"],
    ["t.me/s/fixture_channel", "https://t.me/fixture_channel"],
    ["https://t.me/Ab12", "https://t.me/ab12"],
  ])("normalizes the public profile shape %s without asserting a channel exists", (input, uri) => {
    expect(inspectTelegramAuditLink(input)).toEqual({ kind: "public-profile", uri });
  });

  it.each(["https://t.me/fixture_channel/17", "https://t.me/s/Fixture_Channel/17/"])(
    "separates one post from a channel-shaped link: %s", input => {
      expect(inspectTelegramAuditLink(input)).toEqual({ kind: "public-post", uri: "https://t.me/fixture_channel/17" });
    },
  );

  it.each(["https://t.me/+Fixture-token", "https://t.me/joinchat/fixtureToken", "https://t.me/c/100001/17"])(
    "does not return private URLs, tokens or IDs: %s", input => {
      expect(inspectTelegramAuditLink(input)).toEqual({ kind: "private" });
    },
  );

  it.each([
    "", "https://example.com/fixture_channel", "https://t.me.example.com/fixture_channel",
    "https://wrong@t.me/fixture_channel", "https://t.me:443/fixture_channel",
    "http://t.me/fixture_channel", "javascript:alert(1)", "//t.me/fixture_channel",
    "https://t.me/../fixture_channel", "https://t.me/%2ffixture_channel", "https://t.me\\fixture_channel",
    "https://t.me/fixture_channel//17", "https://t.me/fixture_channel/17/other",
    "https://t.me/fixture_channel?start=fixture", "https://t.me/fixture_channel#fixture",
    "https://t.me/share", "https://t.me/s/proxy", "https://t.me/joinchat", "https://t.me/fixture_channel/0",
  ])("rejects unsupported or unclear shape %s", input => {
    expect(inspectTelegramAuditLink(input)).toEqual({ kind: "invalid" });
  });
});
