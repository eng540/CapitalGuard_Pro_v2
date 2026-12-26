import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  createNeonExecutor, deleteSession, getUserByOpenId, getWebUserCount,
  hasActiveSession, insertSession, upsertUser, webDbDriver,
} from "./db";

// Mock at the official-client boundary: neon() is the only network edge.
const neonMock = vi.hoisted(() => ({
  connectionStrings: [] as string[],
  queries: [] as Array<{ query: string; params: unknown[]; options: unknown }>,
  rows: [] as unknown,
  error: null as Error | null,
}));
vi.mock("@neondatabase/serverless", () => ({
  neon: (connectionString: string) => {
    neonMock.connectionStrings.push(connectionString);
    return {
      query: async (query: string, params: unknown[], options: unknown) => {
        neonMock.queries.push({ query, params, options });
        if (neonMock.error) throw neonMock.error;
        return neonMock.rows;
      },
    };
  },
}));

const savedEnv = { ...process.env };
beforeEach(() => {
  neonMock.connectionStrings.length = 0;
  neonMock.queries.length = 0;
  neonMock.rows = [];
  neonMock.error = null;
});
afterEach(() => { process.env = { ...savedEnv }; });

describe("Web database driver selection", () => {
  it("uses Neon for Neon hosts and pg otherwise, with explicit override", () => {
    expect(webDbDriver({ DATABASE_URL: "postgresql://u:p@ep-x.eu-central-1.aws.neon.tech/db" } as NodeJS.ProcessEnv)).toBe("neon-http");
    expect(webDbDriver({ DATABASE_URL: "postgresql://u:p@db.internal:5432/db" } as NodeJS.ProcessEnv)).toBe("pg");
    expect(webDbDriver({ DATABASE_URL: "postgresql://u:p@ep-x.neon.tech/db", WEB_DB_DRIVER: "pg" } as NodeJS.ProcessEnv)).toBe("pg");
    expect(webDbDriver({} as NodeJS.ProcessEnv)).toBe("pg");
  });

  it("calls the official client shape: neon(connectionString).query(sql, params, fetchOptions signal)", async () => {
    const query = vi.fn(async () => [{ id: 1 }]);
    const createClient = vi.fn(() => ({ query }));
    const execute = createNeonExecutor(
      "postgresql://u:p@ep-x.eu-central-1.aws.neon.tech/db?sslmode=require",
      createClient,
    );
    await expect(execute("SELECT $1::int AS id", [1])).resolves.toEqual([{ id: 1 }]);
    expect(createClient).toHaveBeenCalledWith(
      "postgresql://u:p@ep-x.eu-central-1.aws.neon.tech/db?sslmode=require",
    );
    const [text, params, options] = query.mock.calls[0] as unknown as [
      string, unknown[], { fetchOptions: { signal: AbortSignal } },
    ];
    expect(text).toBe("SELECT $1::int AS id");
    expect(params).toEqual([1]);
    expect(options.fetchOptions.signal).toBeInstanceOf(AbortSignal);
  });

  it("bounds provider failures without echoing bodies, and rejects bad contracts", async () => {
    const failing = createNeonExecutor(
      "postgresql://u:p@ep-x.neon.tech/db",
      () => ({ query: async () => { throw new Error("secret provider detail"); } }),
    );
    await expect(failing("SELECT 1", [])).rejects.toThrow("WEB_DB_HTTP_UNAVAILABLE");
    await expect(failing("SELECT 1", [])).rejects.not.toThrow(/secret/);
    const badRows = createNeonExecutor(
      "postgresql://u:p@ep-x.neon.tech/db",
      () => ({ query: async () => ({ rows: [] }) }),
    );
    await expect(badRows("SELECT 1", [])).rejects.toThrow("WEB_DB_HTTP_CONTRACT_INVALID");
    const createClient = vi.fn(() => ({ query: async () => [] }));
    expect(() => createNeonExecutor("https://ep-x.neon.tech/db", createClient))
      .toThrow("WEB_IDENTITY_STORE_UNAVAILABLE");
    expect(createClient).not.toHaveBeenCalled();
  });
});

describe("Neon path row semantics (same tables and statements as pg)", () => {
  beforeEach(() => {
    process.env.DATABASE_URL = "postgresql://u:p@ep-x.neon.tech/db";
    delete process.env.WEB_DB_DRIVER;
  });

  it("upserts with coalesce name protection and reads the mapped user row", async () => {
    await upsertUser({
      openId: "telegram:111", name: "Trader One", email: null,
      loginMethod: "telegram", role: "trader",
    } as never);
    const upsert = neonMock.queries[0];
    expect(neonMock.connectionStrings).toEqual(["postgresql://u:p@ep-x.neon.tech/db"]);
    expect(upsert.query).toContain("INSERT INTO web_users");
    expect(upsert.query).toContain("ON CONFLICT (open_id) DO UPDATE SET");
    expect(upsert.query).toContain("name = coalesce(web_users.name, $");
    expect(upsert.params.slice(0, 5)).toEqual(
      ["telegram:111", "Trader One", null, "telegram", "trader"],
    );

    neonMock.rows = [{
      id: 7, openId: "telegram:111", name: "Trader One", email: null,
      loginMethod: "telegram", role: "trader",
      createdAt: "2026-12-26T00:00:00.000Z", updatedAt: "2026-12-26T00:00:00.000Z",
      lastSignedIn: "2026-12-26T00:00:00.000Z",
    }];
    const user = await getUserByOpenId("telegram:111");
    expect(user).toMatchObject({ id: 7, openId: "telegram:111", role: "trader" });
    expect(user?.createdAt).toBeInstanceOf(Date);

    neonMock.rows = [{ count: 3 }];
    await expect(getWebUserCount()).resolves.toBe(3);
  });

  it("keeps session expiry cleanup atomic in one statement and scopes session reads/deletes", async () => {
    await insertSession({
      id: "s1", openId: "telegram:111", appId: "app",
      expiresAt: new Date("2027-01-01T00:00:00.000Z"),
    } as never);
    expect(neonMock.queries).toHaveLength(1);
    expect(neonMock.queries[0].query).toContain(
      "WITH expired AS (DELETE FROM web_sessions WHERE expires_at <= now())",
    );
    expect(neonMock.queries[0].query).toContain("INSERT INTO web_sessions");
    expect(neonMock.queries[0].params).toEqual(
      ["s1", "telegram:111", "app", "2027-01-01T00:00:00.000Z"],
    );

    neonMock.rows = [{ id: "s1" }];
    await expect(hasActiveSession("s1", "app", "telegram:111")).resolves.toBe(true);
    expect(neonMock.queries[1].query).toContain("expires_at > now()");
    neonMock.rows = [];
    await expect(hasActiveSession("s1", "app", "telegram:222")).resolves.toBe(false);

    await deleteSession("s1", "app", "telegram:111");
    expect(neonMock.queries.at(-1)?.query).toContain(
      "DELETE FROM web_sessions WHERE id = $1 AND app_id = $2 AND open_id = $3",
    );
  });
});
