import { and, eq, gt, lte, sql } from "drizzle-orm";
import { drizzle } from "drizzle-orm/node-postgres";
import { Pool } from "pg";
import { InsertUser, users, webSessions } from "../drizzle/schema";
import { ENV } from "./_core/env";

let pool: Pool | null = null;
let db: ReturnType<typeof drizzle> | null = null;

/** Web-owned PostgreSQL only. Never point DATABASE_URL to the Core PostgreSQL service. */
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

function normalizedRole(role: InsertUser["role"] | "user" | undefined): "trader" | "analyst" | "admin" {
  return role === "analyst" || role === "admin" ? role : "trader";
}

function isConfiguredOwner(openId: string): boolean {
  return openId === ENV.ownerOpenId
    || (Boolean(ENV.ownerTelegramId) && openId === `telegram:${ENV.ownerTelegramId}`);
}

export async function upsertUser(user: InsertUser): Promise<void> {
  if (!user.openId) throw new Error("User openId is required for upsert");
  const database = await getDb();
  if (!database) {
    throw new Error("WEB_IDENTITY_STORE_UNAVAILABLE");
  }
  const role = user.role !== undefined ? normalizedRole(user.role) : isConfiguredOwner(user.openId) ? "admin" : "trader";
  const now = new Date();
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
  const database = await getDb();
  if (!database) return undefined;
  const result = await database.select().from(users).where(eq(users.openId, openId)).limit(1);
  return result[0];
}

export async function getWebUserCount() {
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
  const database = await requireSessionDb();
  await database.transaction(async tx => {
    await tx.delete(webSessions).where(lte(webSessions.expiresAt, new Date()));
    await tx.insert(webSessions).values(session);
  });
}

export async function hasActiveSession(id: string, appId: string, openId: string) {
  const database = await requireSessionDb();
  const result = await database.select({ id: webSessions.id }).from(webSessions).where(and(
    eq(webSessions.id, id), eq(webSessions.appId, appId), eq(webSessions.openId, openId),
    gt(webSessions.expiresAt, new Date()),
  )).limit(1);
  return result.length === 1;
}

export async function deleteSession(id: string, appId: string, openId: string) {
  const database = await requireSessionDb();
  await database.delete(webSessions).where(and(
    eq(webSessions.id, id), eq(webSessions.appId, appId), eq(webSessions.openId, openId),
  ));
}
