import { describe, expect, it } from "vitest";
import { mergeConfigured, WEB_DB_MERGE_TARGET_DB, WEB_TABLES } from "./web-db-merge";

describe("web db merge", () => {
  it("stays off unless all three merge variables are present", () => {
    expect(mergeConfigured({} as NodeJS.ProcessEnv)).toBe(false);
    expect(
      mergeConfigured({ WEB_DB_MERGE_ADMIN_URL: "x" } as NodeJS.ProcessEnv)
    ).toBe(false);
    expect(
      mergeConfigured({
        WEB_DB_MERGE_ADMIN_URL: "x",
        WEB_DB_MERGE_SOURCE_URL: "y",
        WEB_DB_MERGE_TARGET_PASSWORD: "z",
      } as NodeJS.ProcessEnv)
    ).toBe(true);
  });

  it("targets a separate internal database and only web_* tables", () => {
    expect(WEB_DB_MERGE_TARGET_DB).toBe("capitalguard_web");
    expect(WEB_TABLES.every(t => t.startsWith("web_"))).toBe(true);
    expect(WEB_TABLES).toContain("web_users");
    expect(WEB_TABLES).toContain("web_sessions");
  });
});
