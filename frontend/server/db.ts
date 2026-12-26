import { neon } from "@neondatabase/serverless";
import { and, eq, gt, lte, sql } from "drizzle-orm";
import { drizzle } from "drizzle-orm/node-postgres";
import { Pool } from "pg";
import { InsertUser, User, users, webSessions } from "../drizzle/schema";

let pool: Pool | null = null;
let db: ReturnType<typeof drizzle> | null = null;

/** Web-owned tables only, in the Web database. Never point DATABASE_URL at the Core database itself; the merged internal database capitalguard_web inside the postgres-ssl service is a separate database with its own user (owner decision 2026-12-24). */
export async function getDb() {
  if (!db && process.env.DATABASE_URL) {
    try {
      pool = new Pool({ connectionString: process.env.DATABASE_URL, max: 5, idleTimeoutMillis: 30_000 });
      db = drizzle(pool);
    } catch (error) {
      console.warn("[Web Database] Failed to create PostgreSQL pool:", error);
      pool = null;
      db = null;
    }
  }
  return db;
}

/**
 * Neon serverless backend for hosts without TCP sockets (Cloudflare
 * Pages Functions / Workers), through the official
 * @neondatabase/serverless client (neon()/sql.query) — never a
 * hand-rolled call to Neon's internal HTTP endpoint. Same Web tables,
 * same rows, same semantics as the pg/drizzle path below; only the
 * transport differs. Selected explicitly with WEB_DB_DRIVER=neon-http,
 * or automatically when DATABASE_URL is a Neon host. WEB_DB_DRIVER=pg
 * forces the Node pool. The connection string is handed only to the
 * official client, never logged.
 */
export type WebDbDriver = "pg" | "neon-http";

export function webDbDriver(env: NodeJS.ProcessEnv = process.env): WebDbDriver {
  const explicit = env.WEB_DB_DRIVER?.trim().toLowerCase();
  if (explicit === "neon-http" || explicit === "pg") return explicit;
  try {
    const host = new URL(env.DATABASE_URL ?? "").hostname.toLowerCase();
    if (host === "neon.tech" || host.endsWith(".neon.tech")) return "neon-http";
  } catch { /* unparsable URL: pg path reports its own failure */ }
  return "pg";
}

type SqlExecutor = (query: string, params: unknown[]) => Promise<Record<string, unknown>[]>;

/** The slice of the official Neon client this module uses. */
export type NeonSqlClient = {
  query(
    query: string, params: unknown[],
    options: { fetchOptions: { signal: AbortSignal } },
  ): Promise<unknown>;
};

export function createNeonExecutor(
  connectionString: string,
  createClient: (connectionString: string) => NeonSqlClient =
    cs => neon(cs) as unknown as NeonSqlClient,
): SqlExecutor {
  let protocol: string;
  try { protocol = new URL(connectionString).protocol; }
  catch { throw new Error("WEB_IDENTITY_STORE_UNAVAILABLE"); }
  if (protocol !== "postgres:" && protocol !== "postgresql:") {
    throw new Error("WEB_IDENTITY_STORE_UNAVAILABLE");
  }
  let client: NeonSqlClient;
  try { client = createClient(connectionString); }
  catch { throw new Error("WEB_IDENTITY_STORE_UNAVAILABLE"); }
  return async (query, params) => {
    let rows: unknown;
    try {
      rows = await client.query(query, params, {
        fetchOptions: { signal: AbortSignal.timeout(10_000) },
      });
    } catch {
      // Bounded classification only: provider errors can echo query text.
      throw new Error("WEB_DB_HTTP_UNAVAILABLE");
    }
    if (!Array.isArray(rows) || rows.some(row => !row || typeof row !== "object")) {
      throw new Error("WEB_DB_HTTP_CONTRACT_INVALID");
    }
    return rows as Record<string, unknown>[];
  };
}

function neonExecutor(): SqlExecutor | null {
  const connectionString = process.env.DATABASE_URL;
  if (!connectionString || webDbDriver() !== "neon-http") return null;
  return createNeonExecutor(connectionString);
}

function toDate(value: unknown): Date {
  return value instanceof Date ? value : new Date(String(value));
}

function mapUserRow(row: Record<string, unknown>): User {
  return {
    id: Number(row.id),
    openId: String(row.openId),
    name: (row.name as string | null) ?? null,
    email: (row.email as string | null) ?? null,
    loginMethod: (row.loginMethod as string | null) ?? null,
    role: row.role as User["role"],
    createdAt: toDate(row.createdAt),
    updatedAt: toDate(row.updatedAt),
    lastSignedIn: toDate(row.lastSignedIn),
  };
}

const USER_COLUMNS = `id, open_id AS "openId", name, email, login_method AS "loginMethod",
  role, created_at AS "createdAt", updated_at AS "updatedAt", last_signed_in AS "lastSignedIn"`;

function normalizedRole(role: InsertUser["role"] | "user" | undefined): "user" | "trader" | "analyst" | "admin" {
  return role ?? "user";
}

export async function upsertUser(user: InsertUser): Promise<void> {
  if (!user.openId) throw new Error("User openId is required for upsert");
  const role = user.role !== undefined ? normalizedRole(user.role) : "user";
  const now = new Date();
  const execute = neonExecutor();
  if (execute) {
    const params: unknown[] = [
      user.openId, user.name ?? null, user.email ?? null, user.loginMethod ?? null,
      role, (user.lastSignedIn ?? now).toISOString(), now.toISOString(),
    ];
    const sets = [
      // Never overwrite a stored display name with a login/activity default.
      ...(user.name ? [`name = coalesce(web_users.name, $${params.push(user.name)})`] : []),
      ...(user.email ? [`email = $${params.push(user.email)}`] : []),
      ...(user.loginMethod ? [`login_method = $${params.push(user.loginMethod)}`] : []),
      ...(user.role !== undefined ? [`role = $${params.push(role)}`] : []),
      `last_signed_in = $${params.push((user.lastSignedIn ?? now).toISOString())}`,
      `updated_at = $${params.push(now.toISOString())}`,
    ];
    await execute(
      `INSERT INTO web_users (open_id, name, email, login_method, role, last_signed_in, updated_at)
       VALUES ($1, $2, $3, $4, $5, $6, $7)
       ON CONFLICT (open_id) DO UPDATE SET ${sets.join(", ")}`,
      params,
    );
    return;
  }
  const database = await getDb();
  if (!database) {
    throw new Error("WEB_IDENTITY_STORE_UNAVAILABLE");
  }
  await database.insert(users).values({
    openId: user.openId,
    name: user.name ?? null,
    email: user.email ?? null,
    loginMethod: user.loginMethod ?? null,
    role,
    lastSignedIn: user.lastSignedIn ?? now,
    updatedAt: now,
  }).onConflictDoUpdate({
    target: users.openId,
    set: {
      // Never overwrite a stored display name with a login/activity default.
      ...(user.name ? { name: sql`coalesce(${users.name}, ${user.name})` } : {}),
      ...(user.email ? { email: user.email } : {}),
      ...(user.loginMethod ? { loginMethod: user.loginMethod } : {}),
      ...(user.role !== undefined ? { role } : {}),
      lastSignedIn: user.lastSignedIn ?? now,
      updatedAt: now,
    },
  });
}

export async function getUserByOpenId(openId: string) {
  const execute = neonExecutor();
  if (execute) {
    const rows = await execute(
      `SELECT ${USER_COLUMNS} FROM web_users WHERE open_id = $1 LIMIT 1`, [openId],
    );
    return rows[0] ? mapUserRow(rows[0]) : undefined;
  }
  const database = await getDb();
  if (!database) return undefined;
  const result = await database.select().from(users).where(eq(users.openId, openId)).limit(1);
  return result[0];
}

export async function getWebUserCount() {
  const execute = neonExecutor();
  if (execute) {
    const rows = await execute(`SELECT count(*)::int AS count FROM web_users`, []);
    return Number(rows[0]?.count ?? 0);
  }
  const database = await getDb();
  if (!database) return 0;
  return (await database.select().from(users)).length;
}

async function requireSessionDb() {
  const database = await getDb();
  if (!database) throw new Error("WEB_SESSION_STORE_UNAVAILABLE");
  return database;
}

export async function insertSession(session: typeof webSessions.$inferInsert) {
  const execute = neonExecutor();
  if (execute) {
    // One statement, so expiry cleanup and insert stay atomic over HTTP.
    await execute(
      `WITH expired AS (DELETE FROM web_sessions WHERE expires_at <= now())
       INSERT INTO web_sessions (id, open_id, app_id, expires_at) VALUES ($1, $2, $3, $4)`,
      [session.id, session.openId, session.appId, toDate(session.expiresAt).toISOString()],
    );
    return;
  }
  const database = await requireSessionDb();
  await database.transaction(async tx => {
    await tx.delete(webSessions).where(lte(webSessions.expiresAt, new Date()));
    await tx.insert(webSessions).values(session);
  });
}

export async function hasActiveSession(id: string, appId: string, openId: string) {
  const execute = neonExecutor();
  if (execute) {
    const rows = await execute(
      `SELECT id FROM web_sessions
       WHERE id = $1 AND app_id = $2 AND open_id = $3 AND expires_at > now() LIMIT 1`,
      [id, appId, openId],
    );
    return rows.length === 1;
  }
  const database = await requireSessionDb();
  const result = await database.select({ id: webSessions.id }).from(webSessions).where(and(
    eq(webSessions.id, id), eq(webSessions.appId, appId), eq(webSessions.openId, openId),
    gt(webSessions.expiresAt, new Date()),
  )).limit(1);
  return result.length === 1;
}

export async function deleteSession(id: string, appId: string, openId: string) {
  const execute = neonExecutor();
  if (execute) {
    await execute(
      `DELETE FROM web_sessions WHERE id = $1 AND app_id = $2 AND open_id = $3`,
      [id, appId, openId],
    );
    return;
  }
  const database = await requireSessionDb();
  await database.delete(webSessions).where(and(
    eq(webSessions.id, id), eq(webSessions.appId, appId), eq(webSessions.openId, openId),
  ));
}
