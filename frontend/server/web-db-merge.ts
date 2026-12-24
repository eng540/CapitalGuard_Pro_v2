import { Pool, type PoolClient } from "pg";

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
DO $$ BEGIN
  ALTER TABLE "web_sessions" ADD CONSTRAINT "web_sessions_open_id_web_users_open_id_fk"
    FOREIGN KEY ("open_id") REFERENCES "public"."web_users"("open_id")
    ON DELETE cascade ON UPDATE no action;
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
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

export function databaseUrlIsMerged(env: NodeJS.ProcessEnv = process.env): boolean {
  try {
    return new URL(env.DATABASE_URL ?? "").pathname === `/${WEB_DB_MERGE_TARGET_DB}`;
  } catch {
    return false;
  }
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
  const admin = new Pool({ connectionString: adminUrl, max: 1, connectionTimeoutMillis: 10_000, query_timeout: 30_000 });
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
  const target = new Pool({ connectionString: targetUrl.toString(), max: 1, connectionTimeoutMillis: 10_000, query_timeout: 30_000 });
  const source = new Pool({ connectionString: sourceUrl, max: 1, connectionTimeoutMillis: 10_000, query_timeout: 30_000 });
  try {
    await target.query(DDL);
    const switched = databaseUrlIsMerged(env);
    const sourceIdentity = new URL(sourceUrl);
    if (
      sourceIdentity.hostname !== "capitalguard-web-postgres.railway.internal" ||
      (sourceIdentity.port !== "" && sourceIdentity.port !== "5432") ||
      sourceIdentity.pathname !== "/railway"
    ) {
      throw new Error("web db merge source is not the old Web database service");
    }
    if (switched) {
      const appUrl = new URL(env.DATABASE_URL ?? "");
      if (appUrl.hostname !== targetUrl.hostname || appUrl.port !== targetUrl.port) {
        throw new Error("DATABASE_URL does not point at the merged database host");
      }
    }
    // Rollback mode: copy the merged database back into the old one before
    // DATABASE_URL is switched back, so post-switch writes are not lost and
    // deleted sessions are not resurrected.
    if (env.WEB_DB_MERGE_ROLLBACK === "1") {
      if (!switched) {
        throw new Error("web db merge rollback requires DATABASE_URL still on merged database");
      }
      const prior = await target.query(
        "SELECT source_counts FROM web_db_merge_state WHERE id = 1"
      );
      const priorPhase =
        (prior.rowCount ?? 0) > 0 ? prior.rows[0].source_counts?.phase : undefined;
      if (priorPhase !== "completed" && priorPhase !== "rollback") {
        throw new Error(
          `web db merge rollback refused before completed switch (phase=${priorPhase ?? "none"})`
        );
      }
      // Persistent rollback-in-progress state first: death after this point
      // blocks any normal forward copy until the reverse sync completes,
      // even if the rollback flag is removed meanwhile.
      await target.query(
        `INSERT INTO web_db_merge_state (id, source_counts) VALUES (1, $1)
         ON CONFLICT (id) DO UPDATE SET source_counts = EXCLUDED.source_counts`,
        [JSON.stringify({ phase: "rollback" })]
      );
      const counts = await syncWebTables(target, source, null);
      await target.query(
        `UPDATE web_db_merge_state SET source_counts = $1 WHERE id = 1`,
        [JSON.stringify({ ...counts, phase: "rolled-back" })]
      );
      console.log(`[Web DB Merge] rollback sync completed counts=${JSON.stringify(counts)}`);
      throw new Error(
        "web db merge rollback sync done; switch DATABASE_URL back and redeploy without WEB_DB_MERGE_ROLLBACK"
      );
    }
    const marker = await target.query(
      "SELECT source_counts FROM web_db_merge_state WHERE id = 1"
    );
    const phase = (marker.rowCount ?? 0) > 0 ? marker.rows[0].source_counts?.phase : undefined;
    if (phase === "rollback") {
      throw new Error("web db merge rollback in progress; complete it before normal boot");
    }
    if (phase === "rolled-back") {
      if (switched) throw new Error("web db merge was rolled back but DATABASE_URL is merged");
      console.log("[Web DB Merge] rolled back, serving old database, skipping copy");
      return;
    }
    if (phase === "completed" && !switched) {
      throw new Error(
        "web db merge completed on merged database; old database requires rolled-back state"
      );
    }
    const alreadyCompleted = phase === "completed";
    if (alreadyCompleted) {
      console.log("[Web DB Merge] already completed, skipping copy");
      return;
    }
    // Final sync happens on the boot where DATABASE_URL already points at
    // the merged database, before the server listens: delta upserts plus
    // deletion of rows removed from the source, content-hash verified, and
    // the completion marker written in the same target transaction.
    const counts = await syncWebTables(source, target, switched ? "completed" : "prepared");
    console.log(
      `[Web DB Merge] ${switched ? "completed" : "prepared"} counts=${JSON.stringify(counts)}`
    );
  } finally {
    await target.end();
    await source.end();
  }
}

type Queryable = { query: (text: string, params?: unknown[]) => Promise<{ rows: Record<string, string>[] }> };

/**
 * Full content sync of the web_* tables from one database to the other:
 * source read in one repeatable-read snapshot, target written in one
 * transaction (upsert every row, delete rows absent from the source),
 * then per-table content hashes compared before commit.
 */
async function syncWebTables(
  from: Pool,
  to: Pool,
  markerPhase: "prepared" | "completed" | null
): Promise<Record<string, number>> {
  let src: PoolClient | undefined;
  let dst: PoolClient | undefined;
  try {
    dst = await to.connect();
    src = await from.connect();
    const srcClient = src;
    const dstClient = dst;
    await srcClient.query("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY");
    await dstClient.query("BEGIN");
    const counts: Record<string, number> = {};
    const snapshot: Record<string, { names: string[]; types: string[]; rows: Record<string, unknown>[] }> = {};
    for (const table of WEB_TABLES) {
      const cols = await srcClient.query(
        `SELECT a.attname AS column_name,
                format_type(a.atttypid, a.atttypmod) AS pg_type
           FROM pg_attribute a
           JOIN pg_class c ON c.oid = a.attrelid
           JOIN pg_namespace n ON n.oid = c.relnamespace
          WHERE n.nspname = 'public' AND c.relname = $1
            AND a.attnum > 0 AND NOT a.attisdropped
          ORDER BY a.attnum`,
        [table]
      );
      const names = cols.rows.map((r: { column_name: string }) => r.column_name);
      const types = cols.rows.map((r: { pg_type: string }) => r.pg_type);
      // Read every value as text and cast back on insert: JavaScript Date
      // loses microsecond precision and a JSONB array would otherwise be
      // rebound as a PostgreSQL array.
      const rows =
        names.length === 0
          ? []
          : (
              await srcClient.query(
                `SELECT ${names.map(n => `${quoteIdent(n)}::text AS ${quoteIdent(n)}`).join(", ")} FROM ${quoteIdent(table)}`
              )
            ).rows;
      snapshot[table] = { names, types, rows };
      counts[table] = rows.length;
    }
    // Deletes first in reverse order (sessions before users), then upserts
    // in forward order (users before sessions) for the foreign key.
    for (const table of [...WEB_TABLES].reverse()) {
      const { names, rows } = snapshot[table];
      if (names.length === 0) continue;
      const keep = rows.map(r => r.id);
      const cast = table === "web_sessions" ? "text[]" : "int[]";
      await dstClient.query(
        `DELETE FROM ${quoteIdent(table)} WHERE NOT ("id" = ANY($1::${cast}))`,
        [keep]
      );
    }
    for (const table of WEB_TABLES) {
      const { names, rows } = snapshot[table];
      if (names.length === 0) continue;
      const updates = names
        .filter(n => n !== "id")
        .map(n => `${quoteIdent(n)} = EXCLUDED.${quoteIdent(n)}`)
        .join(", ");
      const { types } = snapshot[table];
      for (const row of rows) {
        const placeholders = names
          .map((_, i) => `$${i + 1}::${types[i]}`)
          .join(", ");
        await dstClient.query(
          `INSERT INTO ${quoteIdent(table)} (${names.map(quoteIdent).join(", ")})
           VALUES (${placeholders})
           ON CONFLICT (id) DO UPDATE SET ${updates}`,
          names.map(n => row[n])
        );
      }
      if (names.includes("id") && table !== "web_sessions") {
        await dstClient.query(
          `SELECT setval(pg_get_serial_sequence($1, 'id'), COALESCE((SELECT MAX(id) FROM ${quoteIdent(table)}), 1))`,
          [table]
        );
      }
      const srcHash = await tableHash(srcClient, table, names);
      const dstHash = await tableHash(dstClient, table, names);
      if (srcHash !== dstHash) {
        throw new Error(`web db merge content mismatch ${table}`);
      }
    }
    // Carry drizzle migration history so db:migrate stays a no-op after switch.
    const mig = await srcClient.query(
      "SELECT 1 FROM information_schema.tables WHERE table_schema = 'drizzle' AND table_name = '__drizzle_migrations'"
    );
    if ((mig.rowCount ?? 0) > 0) {
      await dstClient.query("CREATE SCHEMA IF NOT EXISTS drizzle");
      await dstClient.query(
        `CREATE TABLE IF NOT EXISTS drizzle.__drizzle_migrations (
           id serial PRIMARY KEY, hash text NOT NULL, created_at bigint)`
      );
      const rows = await srcClient.query("SELECT hash, created_at FROM drizzle.__drizzle_migrations");
      for (const row of rows.rows) {
        await dstClient.query(
          "INSERT INTO drizzle.__drizzle_migrations (hash, created_at) SELECT $1, $2 WHERE NOT EXISTS (SELECT 1 FROM drizzle.__drizzle_migrations WHERE hash = $1)",
          [row.hash, row.created_at]
        );
      }
    }
    if (markerPhase) {
      await dstClient.query(
        `INSERT INTO web_db_merge_state (id, source_counts) VALUES (1, $1)
         ON CONFLICT (id) DO UPDATE SET source_counts = EXCLUDED.source_counts,
           completed_at = now()`,
        [JSON.stringify({ ...counts, phase: markerPhase })]
      );
    }
    await dstClient.query("COMMIT");
    await srcClient.query("COMMIT");
    return counts;
  } catch (error) {
    await dst?.query("ROLLBACK").catch(() => undefined);
    await src?.query("ROLLBACK").catch(() => undefined);
    throw error;
  } finally {
    src?.release();
    dst?.release();
  }
}

async function tableHash(db: Queryable, table: string, names: string[]): Promise<string> {
  if (names.length === 0) return "empty";
  const expr = names.map(n => `COALESCE(${quoteIdent(n)}::text, '<null>')`).join(" || '|' || ");
  const r = await db.query(
    `SELECT COALESCE(md5(string_agg(h, ',' ORDER BY h)), 'empty') AS h
     FROM (SELECT md5(${expr}) AS h FROM ${quoteIdent(table)}) s`
  );
  return r.rows[0].h;
}

/** Never take the working Web down for the one-time merge. */
export async function runWebDbMergeSafely(env: NodeJS.ProcessEnv = process.env): Promise<void> {
  if (!mergeConfigured(env)) {
    if (env.WEB_DB_MERGE_ARMED === "1") {
      throw new Error("web db merge armed but merge variables are missing");
    }
    if (env.WEB_DB_MERGE_ROLLBACK === "1") {
      throw new Error("web db merge rollback requested but merge variables are missing");
    }
    if (databaseUrlIsMerged(env) && env.WEB_DB_MERGE_DONE !== "1") {
      throw new Error("web db merge variables missing after DATABASE_URL switch");
    }
    return;
  }
  try {
    await runWebDbMerge(env);
  } catch (error) {
    console.error("[Web DB Merge] FAILED", error instanceof Error ? error.message : error);
    // Before the switch the old database still serves, so failure must not
    // take the working Web down. After the switch (or in rollback mode)
    // serving would mean serving stale data: fail the boot instead. The
    // switch procedure stops the old Web deployment first, so no writer
    // races the final sync.
    const switched = databaseUrlIsMerged(env);
    const rollbackInProgress =
      error instanceof Error &&
      (error.message.includes("rollback in progress") ||
        error.message.includes("requires rolled-back state") ||
        error.message.includes("was rolled back but DATABASE_URL is merged"));
    if (
      switched ||
      env.WEB_DB_MERGE_ROLLBACK === "1" ||
      rollbackInProgress ||
      env.WEB_DB_MERGE_ARMED === "1"
    )
      throw error;
  }
}
