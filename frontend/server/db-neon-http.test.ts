import { describe, expect, it, vi } from "vitest";
import { createNeonHttpExecutor, webDbDriver } from "./db";

describe("Web database driver selection", () => {
  it("uses Neon HTTP for Neon hosts and pg otherwise, with explicit override", () => {
    expect(webDbDriver({ DATABASE_URL: "postgresql://u:p@ep-x.eu-central-1.aws.neon.tech/db" } as NodeJS.ProcessEnv)).toBe("neon-http");
    expect(webDbDriver({ DATABASE_URL: "postgresql://u:p@db.internal:5432/db" } as NodeJS.ProcessEnv)).toBe("pg");
    expect(webDbDriver({ DATABASE_URL: "postgresql://u:p@ep-x.neon.tech/db", WEB_DB_DRIVER: "pg" } as NodeJS.ProcessEnv)).toBe("pg");
    expect(webDbDriver({} as NodeJS.ProcessEnv)).toBe("pg");
  });

  it("posts parameterized SQL to the Neon host and returns rows", async () => {
    const fetchImpl = vi.fn(async () => Response.json({ rows: [{ id: 1 }] }));
    const execute = createNeonHttpExecutor(
      "postgresql://u:p@ep-x.eu-central-1.aws.neon.tech/db?sslmode=require",
      fetchImpl as unknown as typeof fetch,
    );
    await expect(execute("SELECT $1::int AS id", [1])).resolves.toEqual([{ id: 1 }]);
    const [url, init] = fetchImpl.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("https://ep-x.eu-central-1.aws.neon.tech/sql");
    expect(new Headers(init.headers).get("neon-connection-string")).toContain("ep-x");
    expect(JSON.parse(String(init.body))).toEqual({ query: "SELECT $1::int AS id", params: [1] });
  });

  it("bounds provider failures without echoing bodies", async () => {
    const failing = createNeonHttpExecutor(
      "postgresql://u:p@ep-x.neon.tech/db",
      (async () => new Response("secret detail", { status: 500 })) as typeof fetch,
    );
    await expect(failing("SELECT 1", [])).rejects.toThrow("WEB_DB_HTTP_500");
    const down = createNeonHttpExecutor(
      "postgresql://u:p@ep-x.neon.tech/db",
      (async () => { throw new Error("network"); }) as typeof fetch,
    );
    await expect(down("SELECT 1", [])).rejects.toThrow("WEB_DB_HTTP_UNAVAILABLE");
  });
});
