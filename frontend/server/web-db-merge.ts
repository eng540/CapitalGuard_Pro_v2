import { Pool } from "pg";

/**
 * One-time Web database merge (owner decision 2026-12-24).
 *
 * The Railway trial allows five services and all five are in use, so a new
 * Redis service cannot be created until one slot is freed. The Web-owned
 * PostgreSQL (web_* tables only: users, sessions, preferences) is merged
 * into a separate internal database with its own user inside the existing
 * postgres-ssl service. Core tables and the Core database are never touched;
 * the Web tables stay in their own database, never in the Core database.
 *
 * Runs at Web startup only when all three merge variables are present:
 *   WEB_DB_MERGE_ADMIN_URL   admin connection to the postgres-ssl service
 *   WEB_DB_MERGE_SOURCE_URL  current Web database (rollback source)
 *   WEB_DB_MERGE_TARGET_PASSWORD  password for the new web database user
 * It is idempotent: a completion marker in the target database makes later
 * boots skip the copy, so newer rows written after the switch are never
 * overwritten. Failure is logged and never takes the working Web down; the
 * old database service stays untouched until the merged database is proven
 * live, which keeps rollback a single DATABASE_URL change.
 */

export const WEB_DB_MERGE_TARGET_DB = "capitalguard_web";
export const WEB_DB_MERGE_TARGET_USER = "capitalguard_web";

export const WEB_TABLES = [
  "web_users",
  "web_sessions",
  "web_preferences",
  "web_saved_comparisons",
  "web_notification_preferences",
  "web_audit_events",
] as const;

const DDL = `
DO $$ BEGIN
  CREATE TYPE "public"."web_notification_channel" AS ENUM('browser', 'telegram', 'email');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
  CREATE TYPE "public"."web_user_role" AS ENUM('user', 'trader', 'analyst', 'admin');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
CREATE TABLE IF NOT EXISTS "web_users" (
  "id" serial PRIMARY KEY NOT NULL,
  "open_id" varchar(128) NOT NULL,
  "name" text,
  "email" varchar(320),
  "login_method" varchar(64),
  "role" "web_user_role" DEFAULT 'trader' NOT NULL,
  "created_at" timestamp with time zone DEFAULT now() NOT NULL,
  "updated_at" timestamp with time zone DEFAULT now() NOT NULL,
  "last_signed_in" timestamp with time zone DEFAULT now() NOT NULL,
  CONSTRAINT "web_users_open_id_unique" UNIQUE("open_id")
);
CREATE TABLE IF NOT EXISTS "web_sessions" (
  "id" varchar(36) PRIMARY KEY NOT NULL,
  "open_id" varchar(128) NOT NULL,
  "app_id" varchar(128) NOT NULL,
  "expires_at" timestamp with time zone NOT NULL
);
CREATE TABLE IF NOT EXISTS "web_preferences" (
  "id" serial PRIMARY KEY NOT NULL,
  "user_id" integer NOT NULL,
  "locale" varchar(16) DEFAULT 'ar' NOT NULL,
  "timezone" varchar(64) DEFAULT 'UTC' NOT NULL,
  "theme" varchar(24) DEFAULT 'dark' NOT NULL,
  "dashboard_layout" jsonb DEFAULT '{}'::jsonb NOT NULL,
  "updated_at" timestamp with time zone DEFAULT now() NOT NULL
);
CREATE TABLE IF NOT EXISTS "web_saved_comparisons" (
  "id" serial PRIMARY KEY NOT NULL,
  "user_id" integer NOT NULL,
  "label" varchar(128) NOT NULL,
  "analyst_codes" jsonb NOT NULL,
  "filters" jsonb DEFAULT '{}'::jsonb NOT NULL,
  "created_at" timestamp with time zone DEFAULT now() NOT NULL
);
CREATE TABLE IF NOT EXISTS "web_notification_preferences" (
  "id" serial PRIMARY KEY NOT NULL,
  "user_id" integer NOT NULL,
  "channel" "web_notification_channel" NOT NULL,
  "enabled" boolean DEFAULT true NOT NULL,
  "topics" jsonb DEFAULT '{}'::jsonb NOT NULL,
  "updated_at" timestamp with time zone DEFAULT now() NOT NULL
);
CREATE TABLE IF NOT EXISTS "web_audit_events" (
  "id" serial PRIMARY KEY NOT NULL,
  "user_id" integer,
  "action" varchar(96) NOT NULL,
  "request_id" varchar(96),
  "metadata" jsonb DEFAULT '{}'::jsonb NOT NULL,
  "created_at" timestamp with time zone DEFAULT now() NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS "web_preferences_user_unique" ON "web_preferences" USING btree ("user_id");
CREATE INDEX IF NOT EXISTS "web_saved_comparisons_user_index" ON "web_saved_comparisons" USING btree ("user_id");
CREATE UNIQUE INDEX IF NOT EXISTS "web_notification_preferences_user_channel_unique" ON "web_notification_preferences" USING btree ("user_id","channel");
CREATE INDEX IF NOT EXISTS "web_audit_events_user_created_index" ON "web_audit_events" USING btree ("user_id","created_at");
CREATE INDEX IF NOT EXISTS "web_sessions_expiry_index" ON "web_sessions" USING btree ("expires_at");
CREATE TABLE IF NOT EXISTS "web_db_merge_state" (
  "id" integer PRIMARY KEY NOT NULL,
  "completed_at" timestamp with time zone DEFAULT now() NOT NULL,
  "source_counts" jsonb NOT NULL
);
`;

function quoteIdent(name: string): string {
  if (!/^[a-z_][a-z0-9_]*$/.test(name)) throw new Error(`unsafe identifier ${name}`);
  return `"${name}"`;
}

export function mergeConfigured(env: NodeJS.ProcessEnv = process.env): boolean {
  return Boolean(
    env.WEB_DB_MERGE_ADMIN_URL && env.WEB_DB_MERGE_SOURCE_URL && env.WEB_DB_MERGE_TARGET_PASSWORD
  );
}

export async function runWebDbMerge(env: NodeJS.ProcessEnv = process.env): Promise<void> {
  if (!mergeConfigured(env)) return;
  const adminUrl = env.WEB_DB_MERGE_ADMIN_URL as string;
  const sourceUrl = env.WEB_DB_MERGE_SOURCE_URL as string;
  const password = env.WEB_DB_MERGE_TARGET_PASSWORD as string;
  const admin = new Pool({ connectionString: adminUrl, max: 1 });
  try {
    const exists = await admin.query("SELECT 1 FROM pg_database WHERE datname = $1", [
      WEB_DB_MERGE_TARGET_DB,
    ]);
    const role = await admin.query("SELECT 1 FROM pg_roles WHERE rolname = $1", [
      WEB_DB_MERGE_TARGET_USER,
    ]);
    // PostgreSQL does not accept a bind parameter for the password in
    // CREATE/ALTER ROLE, so embed a safely quoted literal. The password is
    // generated server-side (token_urlsafe) and never logged.
    if (password.includes("\\") || password.includes("\0")) {
      throw new Error("web db merge password contains unsupported characters");
    }
    const literal = `'${password.replace(/'/g, "''")}'`;
    if (role.rowCount === 0) {
      await admin.query(
        `CREATE ROLE ${quoteIdent(WEB_DB_MERGE_TARGET_USER)} LOGIN PASSWORD ${literal}`
      );
    } else {
      await admin.query(
        `ALTER ROLE ${quoteIdent(WEB_DB_MERGE_TARGET_USER)} WITH LOGIN PASSWORD ${literal}`
      );
    }
    if (exists.rowCount === 0) {
      await admin.query(
        `CREATE DATABASE ${quoteIdent(WEB_DB_MERGE_TARGET_DB)} OWNER ${quoteIdent(WEB_DB_MERGE_TARGET_USER)}`
      );
    }
  } finally {
    await admin.end();
  }

  const targetUrl = new URL(adminUrl);
  targetUrl.pathname = `/${WEB_DB_MERGE_TARGET_DB}`;
  targetUrl.username = WEB_DB_MERGE_TARGET_USER;
  targetUrl.password = password;
  const target = new Pool({ connectionString: targetUrl.toString(), max: 1 });
  const source = new Pool({ connectionString: sourceUrl, max: 1 });
  try {
    await target.query(DDL);
    const marker = await target.query("SELECT id FROM web_db_merge_state WHERE id = 1");
    if ((marker.rowCount ?? 0) > 0) {
      console.log("[Web DB Merge] already completed, skipping copy");
      return;
    }
    const counts: Record<string, number> = {};
    for (const table of WEB_TABLES) {
      const cols = await source.query(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = $1 ORDER BY ordinal_position",
        [table]
      );
      if (cols.rowCount === 0) {
        counts[table] = 0;
        continue;
      }
      const names = cols.rows.map((r: { column_name: string }) => r.column_name);
      const rows = await source.query(
        `SELECT ${names.map(quoteIdent).join(", ")} FROM ${quoteIdent(table)}`
      );
      for (const row of rows.rows) {
        const placeholders = names.map((_, i) => `$${i + 1}`).join(", ");
        await target.query(
          `INSERT INTO ${quoteIdent(table)} (${names.map(quoteIdent).join(", ")}) VALUES (${placeholders}) ON CONFLICT DO NOTHING`,
          names.map(n => row[n])
        );
      }
      const after = await target.query(`SELECT count(*)::int AS n FROM ${quoteIdent(table)}`);
      counts[table] = after.rows[0].n;
      if (counts[table] < rows.rowCount) {
        throw new Error(
          `web db merge count mismatch ${table}: source ${rows.rowCount} target ${counts[table]}`
        );
      }
      if (names.includes("id")) {
        await target.query(
          `SELECT setval(pg_get_serial_sequence($1, 'id'), COALESCE((SELECT MAX(id) FROM ${quoteIdent(table)}), 1))`,
          [table]
        ).catch(() => undefined);
      }
    }
    // Carry drizzle migration history so db:migrate stays a no-op after switch.
    const mig = await source.query(
      "SELECT 1 FROM information_schema.tables WHERE table_schema = 'drizzle' AND table_name = '__drizzle_migrations'"
    );
    if ((mig.rowCount ?? 0) > 0) {
      await target.query("CREATE SCHEMA IF NOT EXISTS drizzle");
      await target.query(
        `CREATE TABLE IF NOT EXISTS drizzle.__drizzle_migrations (
           id serial PRIMARY KEY, hash text NOT NULL, created_at bigint)`
      );
      const rows = await source.query("SELECT hash, created_at FROM drizzle.__drizzle_migrations");
      for (const row of rows.rows) {
        await target.query(
          "INSERT INTO drizzle.__drizzle_migrations (hash, created_at) SELECT $1, $2 WHERE NOT EXISTS (SELECT 1 FROM drizzle.__drizzle_migrations WHERE hash = $1)",
          [row.hash, row.created_at]
        );
      }
    }
    await target.query(
      "INSERT INTO web_db_merge_state (id, source_counts) VALUES (1, $1) ON CONFLICT (id) DO NOTHING",
      [JSON.stringify(counts)]
    );
    console.log(`[Web DB Merge] completed counts=${JSON.stringify(counts)}`);
  } finally {
    await target.end();
    await source.end();
  }
}

/** Never take the working Web down for the one-time merge. */
export async function runWebDbMergeSafely(env: NodeJS.ProcessEnv = process.env): Promise<void> {
  try {
    await runWebDbMerge(env);
  } catch (error) {
    console.error("[Web DB Merge] FAILED", error instanceof Error ? error.message : error);
  }
}
