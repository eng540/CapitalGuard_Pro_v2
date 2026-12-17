import type { Express, Request, Response } from "express";
import { miniAppJson } from "./request-boundary";
import {
  clientNetworkKey, MINIAPP_RESPONSE_BYTES, ORDINARY_JSON_BYTES, readBoundedBody,
  type WebResourceLimits, webResourceLimits, writeRateLimit,
} from "./resource-limits";

// The standalone Web origin serves the existing Core-only form assets and their
// fixed API routes. Core remains the sole implementation and authenticates the
// unchanged Telegram request. The Web portfolio already has its own signed route.
const routes = {
  "/new": { methods: ["GET"], query: [] },
  "/preview/values": { methods: ["GET"], query: ["draft"] },
  "/static/paper_breakout.js": { methods: ["GET"], query: [] },
  "/static/preview-values.js": { methods: ["GET"], query: [] },
  "/static/preview-values.css": { methods: ["GET"], query: [] },
  "/ready": { methods: ["GET"], query: [] },
  "/api/webapp/channels": { methods: ["GET"], query: ["initData"] },
  "/api/webapp/price": { methods: ["GET"], query: ["symbol", "market", "quote_scope"] },
  "/api/webapp/create": { methods: ["POST"], query: [] },
  "/api/webapp/recommendations/preview": { methods: ["POST"], query: [] },
  "/api/webapp/recommendations/attempt": { methods: ["POST"], query: [] },
  "/api/webapp/recommendations/confirm": { methods: ["POST"], query: [] },
  "/api/webapp/preview-values": { methods: ["POST", "PUT"], query: [] },
} satisfies Record<string, { methods: string[]; query: string[] }>;
const preservedHeaders = ["content-type", "content-security-policy", "referrer-policy"] as const;

export function registerTelegramMiniAppForwarding(app: Express, env = process.env, send: typeof fetch = fetch, limits: WebResourceLimits = webResourceLimits) {
  for (const [path, route] of Object.entries(routes)) {
    app.all(path, (req: Request, res: Response, next) => {
      res.set({ "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer" });
      if (!route.methods.includes(req.method) || req.path !== path) {
        res.set("Allow", route.methods.join(", ")).sendStatus(405);
        return;
      }
      if (path !== "/ready" && !path.startsWith("/static/")) {
        const permit = limits.enter(req.method === "GET" ? "miniRead" : "miniWrite", clientNetworkKey(req));
        if ("retryAfter" in permit) { writeRateLimit(res, permit.retryAfter); return; }
        res.once("finish", permit.release);
        res.once("close", permit.release);
      }
      if (req.method === "GET") next();
      else miniAppJson(req, res, next);
    }, async (req: Request, res: Response) => {
      const source = new URLSearchParams(req.originalUrl.split("?").slice(1).join("?"));
      let target: URL;
      try {
        target = new URL(env.CAPITALGUARD_CORE_BASE_URL ?? "");
        if (target.protocol !== "https:" || target.username || target.password || target.search || target.hash
          || target.pathname !== "/" || target.hostname === req.hostname) throw new Error("invalid origin");
        target.pathname = path;
      } catch {
        res.sendStatus(503);
        return;
      }
      for (const key of route.query) {
        const values = source.getAll(key);
        if (values.length > 1 || (values[0]?.length ?? 0) > 10_000) {
          res.sendStatus(400);
          return;
        }
        if (values.length === 1) target.searchParams.set(key, values[0]);
      }
      const disconnected = new AbortController();
      const opts: RequestInit = {
        method: req.method, redirect: "error", cache: "no-store",
        signal: AbortSignal.any([AbortSignal.timeout(10_000), disconnected.signal]),
      };
      if (req.method !== "GET") {
        if (!req.is("application/json") || !req.body || Array.isArray(req.body) || typeof req.body !== "object") {
          res.sendStatus(415);
          return;
        }
        opts.body = JSON.stringify(req.body);
        if (Buffer.byteLength(opts.body) > ORDINARY_JSON_BYTES) {
          res.sendStatus(413);
          return;
        }
        opts.headers = { "Content-Type": "application/json" };
      }
      const onClose = () => disconnected.abort();
      res.once("close", onClose);
      try {
        // No cookie, bearer, client-supplied headers, open redirects or retries.
        const upstream = await send(target, opts);
        const data = await readBoundedBody(upstream, MINIAPP_RESPONSE_BYTES);
        for (const header of preservedHeaders) {
          const value = upstream.headers.get(header);
          if (value) res.set(header, value);
        }
        res.status(upstream.status).send(data);
      } catch {
        if (!res.destroyed) res.sendStatus(502);
      } finally {
        res.off("close", onClose);
      }
    });
  }
}
