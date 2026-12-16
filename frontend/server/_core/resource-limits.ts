import { isIP } from "node:net";
import { performance } from "node:perf_hooks";
import { TRPCError } from "@trpc/server";
import type { Request, Response } from "express";

export const ORDINARY_JSON_BYTES = 32 * 1024;
export const INTAKE_JSON_BYTES = 4 * 1024 * 1024;
export const MINIAPP_RESPONSE_BYTES = 2 * 1024 * 1024;
export const MAX_RPC_BATCH = 16;

const policies = {
  rpcMutation: { perKey: 90, total: 360, concurrent: 16, concurrentPerKey: 8 },
  rpcIntake: { perKey: 16, total: 60, concurrent: 4, concurrentPerKey: 2 },
  login: { perKey: 24, total: 120, concurrent: 8, concurrentPerKey: 4 },
  analysis: { perKey: 6, total: 30, concurrent: 4, concurrentPerKey: 1 },
  intake: { perKey: 4, total: 24, concurrent: 4, concurrentPerKey: 1 },
  miniRead: { perKey: 180, total: 900, concurrent: 24, concurrentPerKey: 10 },
  miniWrite: { perKey: 30, total: 150, concurrent: 12, concurrentPerKey: 6 },
} as const;

type Scope = keyof typeof policies;
type Permit = { release: () => void } | { retryAfter: number };
type Window = {
  starts: number;
  attempts: number;
  keys: Map<string, number>;
  active: number;
  activeKeys: Map<string, number>;
};
const WINDOW_MS = 60_000;

/** Per-process safety budgets. Key memory is bounded by admitted requests and in-flight work. */
export function createWebResourceLimits(now = () => performance.now()) {
  const scopes = new Map<Scope, Window>();
  return {
    enter(scope: Scope, key: string): Permit {
      const clock = now();
      const current = scopes.get(scope) ?? {
        starts: clock, attempts: 0, keys: new Map(), active: 0, activeKeys: new Map(),
      };
      scopes.set(scope, current);
      if (clock - current.starts >= WINDOW_MS) {
        current.starts = clock;
        current.attempts = 0;
        current.keys.clear();
      }
      const policy = policies[scope];
      const keyAttempts = current.keys.get(key) ?? 0;
      const activeForKey = current.activeKeys.get(key) ?? 0;
      if (current.attempts >= policy.total || keyAttempts >= policy.perKey) {
        return { retryAfter: Math.max(1, Math.ceil((WINDOW_MS - (clock - current.starts)) / 1000)) };
      }
      if (current.active >= policy.concurrent || activeForKey >= policy.concurrentPerKey) return { retryAfter: 3 };
      current.attempts++;
      current.keys.set(key, keyAttempts + 1);
      current.active++;
      current.activeKeys.set(key, activeForKey + 1);
      let released = false;
      return { release() {
        if (released) return;
        released = true;
        current.active--;
        const next = (current.activeKeys.get(key) ?? 1) - 1;
        if (next > 0) current.activeKeys.set(key, next);
        else current.activeKeys.delete(key);
      } };
    },
  };
}

export type WebResourceLimits = ReturnType<typeof createWebResourceLimits>;
export const webResourceLimits = createWebResourceLimits();
export const RATE_MESSAGE = "بلغت حد الطلبات مؤقتًا. انتظر قليلًا ثم أعد المحاولة.";

export function clientNetworkKey(req: Request, env = process.env) {
  // On the configured Railway public domain, the edge supplies X-Real-IP.
  // Elsewhere (including direct connections) do not trust forwarded headers.
  // This key is not an identity or the only resource limit.
  if (env.RAILWAY_ENVIRONMENT_ID && env.RAILWAY_PUBLIC_DOMAIN === req.hostname) {
    const edge = req.headers["x-real-ip"];
    if (typeof edge === "string" && isIP(edge)) return edge;
  }
  return req.socket?.remoteAddress ?? "peer-unknown";
}

export function writeRateLimit(res: Response, retryAfter: number) {
  res.setHeader("Retry-After", String(retryAfter));
  res.setHeader("Cache-Control", "no-store");
  res.status(429).json({ error: { code: "TOO_MANY_REQUESTS", message: RATE_MESSAGE } });
}

export async function withRpcPermit<T>(
  limits: WebResourceLimits, scope: Scope, key: string, res: Response, fn: () => Promise<T>,
) {
  const permit = limits.enter(scope, key);
  if ("retryAfter" in permit) {
    res.setHeader("Retry-After", String(permit.retryAfter));
    res.setHeader("Cache-Control", "no-store");
    throw new TRPCError({ code: "TOO_MANY_REQUESTS", message: RATE_MESSAGE });
  }
  try { return await fn(); }
  finally { permit.release(); }
}

/** Stop reading at the cap rather than buffering an entire upstream response first. */
export async function readBoundedBody(res: globalThis.Response, limit: number): Promise<Buffer> {
  if (Number(res.headers.get("content-length")) > limit) {
    await res.body?.cancel().catch(() => undefined);
    throw new Error("UPSTREAM_BODY_LIMIT");
  }
  if (!res.body) return Buffer.alloc(0);
  const reader = res.body.getReader();
  const chunks: Uint8Array[] = [];
  let size = 0;
  try {
    for (;;) {
      const next = await reader.read();
      if (next.done) break;
      size += next.value.byteLength;
      if (size > limit) {
        await reader.cancel().catch(() => undefined);
        throw new Error("UPSTREAM_BODY_LIMIT");
      }
      chunks.push(next.value);
    }
    return Buffer.concat(chunks, size);
  } finally {
    reader.releaseLock();
  }
}
