import { fetchRequestHandler } from "@trpc/server/adapters/fetch";
import { HISTORICAL_INTAKE_PROCEDURE, MAX_WEB_RPC_BATCH } from "@shared/web-intake";
import { appRouter } from "../routers";
import { createFetchContext, type WebCookieOptions, type WebRequestLike, type WebResponseLike } from "./context";
import { refreshEnvFromProcess, requireWebSigningKey } from "./env";
import {
  clientNetworkKey, INTAKE_JSON_BYTES, LEGACY_PUBLIC_PATH_BYTES,
  LEGACY_PUBLIC_QUERY_BYTES, LEGACY_PUBLIC_RESPONSE_BYTES, MINIAPP_RESPONSE_BYTES,
  ORDINARY_JSON_BYTES, RATE_MESSAGE, readBoundedBody, type WebResourceLimits,
  webResourceLimits,
} from "./resource-limits";
import { isKnownSpaRoute, PERMISSIONS_POLICY, staticCacheControl, WEB_CONTENT_SECURITY_POLICY } from "./security-headers";
import { METHODOLOGY_CSP, methodologyPageHtml } from "./methodology-page";

/**
 * Cloudflare Pages (Workers fetch API) host for the same Web application
 * the Express server runs: same tRPC router, same Telegram identity and
 * session rules, same Core adapter. Only the transport host differs, so
 * no procedure, identity check, or isolation rule is reimplemented here.
 * The Express host remains deployable unchanged as the fallback.
 */
export type PagesEnv = {
  ASSETS?: { fetch(request: Request): Promise<Response> };
  [name: string]: unknown;
};

const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);

/** Pages bindings arrive per-request; the shared server code reads
 * process.env (populated by nodejs_compat when enabled). Copy string
 * bindings across so behaviour does not depend on that population. */
export function applyPagesEnv(env: PagesEnv) {
  for (const [name, value] of Object.entries(env)) {
    if (typeof value === "string") process.env[name] = value;
  }
  refreshEnvFromProcess();
}

function securityHeadersFor(request: Request): Record<string, string> {
  const headers: Record<string, string> = {
    "Content-Security-Policy": WEB_CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": PERMISSIONS_POLICY,
  };
  if (new URL(request.url).protocol === "https:") {
    headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains";
  }
  return headers;
}

function withHeaders(response: Response, extra: Record<string, string>): Response {
  const headers = new Headers(response.headers);
  for (const [name, value] of Object.entries(extra)) {
    if (!headers.has(name)) headers.set(name, value);
  }
  return new Response(response.body, { status: response.status, statusText: response.statusText, headers });
}

function hostOf(value: string | null): string | null {
  if (!value) return null;
  try { return new URL(value).host.toLowerCase(); } catch { return null; }
}

/** Mirror of the Express csrfProtection for cookie-authenticated mutations. */
export function csrfRejected(request: Request): boolean {
  if (SAFE_METHODS.has(request.method)) return false;
  const host = new URL(request.url).host.toLowerCase();
  const origin = request.headers.get("origin");
  const referer = request.headers.get("referer");
  const originHost = hostOf(origin);
  const refererHost = hostOf(referer);
  const claimedHost = originHost ?? refererHost;
  const foreignOrigin = claimedHost !== null && claimedHost !== host;
  const unparsableOrigin =
    (origin !== null && originHost === null) ||
    (origin === null && referer !== null && refererHost === null);
  return request.headers.get("sec-fetch-site") === "cross-site" || foreignOrigin || unparsableOrigin;
}

function serializeCookie(name: string, value: string, options: WebCookieOptions = {}): string {
  const parts = [`${name}=${encodeURIComponent(value)}`];
  if (options.maxAge !== undefined) parts.push(`Max-Age=${Math.floor(options.maxAge / 1000)}`);
  if (options.domain) parts.push(`Domain=${options.domain}`);
  parts.push(`Path=${options.path ?? "/"}`);
  if (options.httpOnly) parts.push("HttpOnly");
  if (options.secure) parts.push("Secure");
  if (options.sameSite) {
    const sameSite = options.sameSite === true ? "Strict" : options.sameSite;
    parts.push(`SameSite=${sameSite[0].toUpperCase()}${sameSite.slice(1)}`);
  }
  return parts.join("; ");
}

/** Collects the router's setHeader/cookie writes for the Fetch response. */
export class FetchResponseShim implements WebResponseLike {
  readonly headers = new Map<string, string>();
  readonly cookies: string[] = [];
  setHeader(name: string, value: string) { this.headers.set(name.toLowerCase(), value); }
  cookie(name: string, value: string, options?: WebCookieOptions) {
    this.cookies.push(serializeCookie(name, value, options));
  }
  clearCookie(name: string, options?: WebCookieOptions) {
    this.cookies.push(serializeCookie(name, "", { ...options, maxAge: 0 }));
  }
  apply(response: Response): Response {
    const headers = new Headers(response.headers);
    this.headers.forEach((value, name) => headers.set(name, value));
    for (const cookie of this.cookies) headers.append("set-cookie", cookie);
    return new Response(response.body, { status: response.status, statusText: response.statusText, headers });
  }
}

export function toWebRequest(request: Request): WebRequestLike {
  const headers: Record<string, string | undefined> = {};
  request.headers.forEach((value, name) => { headers[name.toLowerCase()] = value; });
  return { headers, protocol: new URL(request.url).protocol.replace(":", "") };
}

function rpcBoundaryError(httpStatus: number, numeric: number, code: string, message: string, retryAfter?: number) {
  return Response.json(
    { error: { json: { message, code: numeric, data: { code, httpStatus } } } },
    { status: httpStatus, headers: { "Cache-Control": "no-store", ...(retryAfter ? { "Retry-After": String(retryAfter) } : {}) } },
  );
}

async function handleTrpc(request: Request, limits: WebResourceLimits): Promise<Response> {
  const url = new URL(request.url);
  let calls: string[];
  try { calls = decodeURIComponent(url.pathname.replace(/^\/api\/trpc\/?/, "")).split(","); }
  catch { return new Response(null, { status: 400 }); }
  if (calls.length > MAX_WEB_RPC_BATCH || new TextEncoder().encode(request.url).length > 24 * 1024) {
    return rpcBoundaryError(413, -32013, "PAYLOAD_TOO_LARGE", "حجم الطلب أكبر من الحد المسموح. أرسل دفعة أصغر.");
  }
  let release: (() => void) | undefined;
  let forwarded = request;
  if (request.method === "POST") {
    const mediaType = request.headers.get("content-type")?.split(";", 1)[0]?.trim().toLowerCase();
    if (mediaType !== "application/json") {
      return rpcBoundaryError(415, -32015, "UNSUPPORTED_MEDIA_TYPE", "صيغة الطلب غير مدعومة. استخدم JSON.");
    }
    const isIntake = calls.length === 1 && calls[0] === HISTORICAL_INTAKE_PROCEDURE;
    const permit = limits.enter(isIntake ? "rpcIntake" : "rpcMutation", clientNetworkKey(toWebRequest(request)));
    if ("retryAfter" in permit) {
      return rpcBoundaryError(429, -32029, "TOO_MANY_REQUESTS", RATE_MESSAGE, permit.retryAfter);
    }
    release = permit.release;
    const cap = isIntake ? INTAKE_JSON_BYTES : ORDINARY_JSON_BYTES;
    const body = await readBoundedBody(request.clone(), cap).catch(() => null);
    if (body === null) {
      release();
      return rpcBoundaryError(413, -32013, "PAYLOAD_TOO_LARGE", "حجم الطلب أكبر من الحد المسموح. أرسل دفعة أصغر.");
    }
    forwarded = new Request(request.url, { method: "POST", headers: request.headers, body: body as BodyInit });
  }
  const shim = new FetchResponseShim();
  try {
    const response = await fetchRequestHandler({
      endpoint: "/api/trpc",
      req: forwarded,
      router: appRouter,
      createContext: () => createFetchContext(toWebRequest(request), shim, limits),
    });
    return shim.apply(response);
  } finally {
    release?.();
  }
}

// Same fixed Core forwarding table as the Express telegram-mini-app host:
// Core remains the sole implementation and authenticates the unchanged
// Telegram request; no cookie or client header is forwarded.
const MINI_APP_ROUTES = {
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

async function handleMiniApp(
  request: Request, path: string, limits: WebResourceLimits, send: typeof fetch,
): Promise<Response> {
  const route = MINI_APP_ROUTES[path as keyof typeof MINI_APP_ROUTES];
  const baseHeaders = { "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer" };
  if (!route.methods.includes(request.method)) {
    return new Response(null, { status: 405, headers: { ...baseHeaders, Allow: route.methods.join(", ") } });
  }
  let release: (() => void) | undefined;
  if (path !== "/ready" && !path.startsWith("/static/")) {
    const permit = limits.enter(request.method === "GET" ? "miniRead" : "miniWrite", clientNetworkKey(toWebRequest(request)));
    if ("retryAfter" in permit) {
      return Response.json({ error: { code: "TOO_MANY_REQUESTS", message: RATE_MESSAGE } },
        { status: 429, headers: { ...baseHeaders, "Retry-After": String(permit.retryAfter) } });
    }
    release = permit.release;
  }
  try {
    const url = new URL(request.url);
    let target: URL;
    try {
      target = new URL(process.env.CAPITALGUARD_CORE_BASE_URL ?? "");
      if (target.protocol !== "https:" || target.username || target.password || target.search || target.hash
        || target.pathname !== "/" || target.hostname === url.hostname) throw new Error("invalid origin");
      target.pathname = path;
    } catch {
      return new Response(null, { status: 503, headers: baseHeaders });
    }
    for (const key of route.query) {
      const values = url.searchParams.getAll(key);
      if (values.length > 1 || (values[0]?.length ?? 0) > 10_000) {
        return new Response(null, { status: 400, headers: baseHeaders });
      }
      if (values.length === 1) target.searchParams.set(key, values[0]);
    }
    const opts: RequestInit = {
      method: request.method, redirect: "error", cache: "no-store",
      signal: AbortSignal.timeout(10_000),
    };
    if (request.method !== "GET") {
      const mediaType = request.headers.get("content-type")?.split(";", 1)[0]?.trim().toLowerCase();
      if (mediaType !== "application/json") return new Response(null, { status: 415, headers: baseHeaders });
      const raw = await readBoundedBody(request.clone(), ORDINARY_JSON_BYTES).catch(() => null);
      if (raw === null) return new Response(null, { status: 413, headers: baseHeaders });
      let parsed: unknown;
      try { parsed = JSON.parse(raw.toString("utf8")); } catch { parsed = null; }
      if (!parsed || Array.isArray(parsed) || typeof parsed !== "object") {
        return new Response(null, { status: 415, headers: baseHeaders });
      }
      opts.body = JSON.stringify(parsed);
      opts.headers = { "Content-Type": "application/json" };
    }
    try {
      const upstream = await send(target, opts);
      const data = await readBoundedBody(upstream, MINIAPP_RESPONSE_BYTES);
      const headers = new Headers(baseHeaders);
      for (const header of ["content-type", "content-security-policy", "referrer-policy"] as const) {
        const value = upstream.headers.get(header);
        if (value) headers.set(header, value);
      }
      return new Response(data as BodyInit, { status: upstream.status, headers });
    } catch {
      return new Response(null, { status: 502, headers: baseHeaders });
    }
  } finally {
    release?.();
  }
}

const LEGACY_PUBLIC_PATHS = [/^\/privacy$/, /^\/archive(\/.*)?$/, /^\/evidence\/.*$/];

/** The methodology page renders natively on Pages from the same source
 * the Express host uses, without the deferred archive surface: no
 * archive link, reference, or navigation entry is served here. */
function handleMethodology(request: Request): Response {
  const headers = {
    "Content-Type": "text/html; charset=utf-8",
    "Cache-Control": "public, max-age=300, s-maxage=3600",
    "Content-Security-Policy": METHODOLOGY_CSP,
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
  };
  if (request.method !== "GET" && request.method !== "HEAD") {
    return new Response(null, { status: 405, headers: { ...headers, Allow: "GET, HEAD", "Cache-Control": "no-store" } });
  }
  const html = methodologyPageHtml({ archive: false });
  return new Response(request.method === "HEAD" ? null : html, { status: 200, headers });
}

/** The remaining public-record pages render from Web-host files/flags on
 * the Express host. Until those renderers are ported, Pages forwards
 * them unchanged to the still-running legacy Web origin when one is
 * configured, so no working page is lost in the move; without it they
 * answer the same neutral 404 the flag-off Express host gives. */
async function handleLegacyPublic(
  request: Request, limits: WebResourceLimits, send: typeof fetch,
): Promise<Response> {
  const origin = process.env.CAPITALGUARD_WEB_LEGACY_ORIGIN?.trim();
  const url = new URL(request.url);
  const plain = (status: number) => new Response(status === 414 ? "URI Too Long" : "Not Found", {
    status, headers: { "Cache-Control": "no-store", "X-Robots-Tag": "noindex" },
  });
  if (!origin || request.method !== "GET") return plain(404);
  // Same declared resource budgets as every other proxied surface: bounded
  // request target, per-client rate/concurrency permit, bounded response.
  const encoder = new TextEncoder();
  if (encoder.encode(url.pathname).length > LEGACY_PUBLIC_PATH_BYTES
    || encoder.encode(url.search).length > LEGACY_PUBLIC_QUERY_BYTES) {
    return plain(414);
  }
  const permit = limits.enter("legacyPublic", clientNetworkKey(toWebRequest(request)));
  if ("retryAfter" in permit) {
    return Response.json(
      { error: { code: "TOO_MANY_REQUESTS", message: RATE_MESSAGE } },
      { status: 429, headers: {
        "Cache-Control": "no-store", "X-Robots-Tag": "noindex",
        "Retry-After": String(permit.retryAfter),
      } },
    );
  }
  try {
    let target: URL;
    try {
      target = new URL(origin);
      if (target.protocol !== "https:" || target.hostname === url.hostname) throw new Error("invalid origin");
    } catch {
      return plain(404);
    }
    target.pathname = url.pathname;
    target.search = url.search;
    try {
      const upstream = await send(target, { method: "GET", redirect: "error", cache: "no-store", signal: AbortSignal.timeout(20_000) });
      const data = await readBoundedBody(upstream, LEGACY_PUBLIC_RESPONSE_BYTES);
      const headers = new Headers(upstream.headers);
      headers.delete("set-cookie");
      // Body is re-buffered (and fetch may have decoded it): framing and
      // encoding headers from upstream no longer describe these bytes.
      headers.delete("content-length");
      headers.delete("content-encoding");
      headers.delete("transfer-encoding");
      return new Response(data as BodyInit, { status: upstream.status, headers });
    } catch {
      return plain(502);
    }
  } finally {
    permit.release();
  }
}

async function handleStatic(request: Request, env: PagesEnv): Promise<Response> {
  const url = new URL(request.url);
  const pathname = url.pathname;
  if (!env.ASSETS) return new Response("Not Found", { status: 404, headers: { "Cache-Control": "no-store" } });
  if (request.method === "GET" || request.method === "HEAD") {
    const asset = await env.ASSETS.fetch(request);
    if (asset.status !== 404) {
      return withHeaders(asset, { "Cache-Control": staticCacheControl(pathname) });
    }
  }
  if (pathname.startsWith("/api/")) {
    return Response.json({ error: { code: "NOT_FOUND", message: "المسار غير موجود." } },
      { status: 404, headers: { "Cache-Control": "no-store" } });
  }
  if (request.method !== "GET" && request.method !== "HEAD") {
    return new Response("Not Found", { status: 404, headers: { "Cache-Control": "no-store" } });
  }
  if (/\.[a-z0-9]+$/i.test(pathname)) {
    return new Response("Not Found", { status: 404, headers: { "Cache-Control": "no-store" } });
  }
  const index = await env.ASSETS.fetch(new Request(new URL("/index.html", url), { method: request.method }));
  const headers = new Headers(index.headers);
  headers.set("Cache-Control", "no-cache");
  return new Response(index.body, { status: isKnownSpaRoute(pathname) ? 200 : 404, headers });
}

export function createPagesHandler(
  limits: WebResourceLimits = webResourceLimits, send: typeof fetch = fetch,
) {
  return async (request: Request, env: PagesEnv): Promise<Response> => {
    applyPagesEnv(env);
    requireWebSigningKey();
    const url = new URL(request.url);
    const pathname = url.pathname;
    let response: Response;
    if (pathname === "/health") {
      const raw = process.env.RAILWAY_GIT_COMMIT_SHA;
      const value = raw?.trim().toLowerCase();
      const identity = !raw
        ? { build_commit: null, build_commit_state: "missing" }
        : /^[0-9a-f]{40}$/.test(value ?? "")
          ? { build_commit: value, build_commit_state: "declared" }
          : { build_commit: null, build_commit_state: "invalid" };
      response = Response.json({ status: "ok", service: "capitalguard-web", ...identity });
    } else if (pathname === "/manus-storage" || pathname.startsWith("/manus-storage/") || pathname === "/api/oauth/callback") {
      response = new Response(null, { status: 404 });
    } else if (pathname.startsWith("/api/") && csrfRejected(request)) {
      response = Response.json(
        { error: { code: "CSRF_REJECTED", message: "رُفض الطلب: مصدره لا يطابق هذا الموقع." } },
        { status: 403, headers: { "Cache-Control": "no-store" } },
      );
    } else if (pathname === "/api/trpc" || pathname.startsWith("/api/trpc/")) {
      response = await handleTrpc(request, limits);
    } else if (pathname in MINI_APP_ROUTES) {
      response = await handleMiniApp(request, pathname, limits, send);
    } else if (pathname === "/methodology") {
      response = handleMethodology(request);
    } else if (LEGACY_PUBLIC_PATHS.some(pattern => pattern.test(pathname))) {
      response = await handleLegacyPublic(request, limits, send);
    } else {
      response = await handleStatic(request, env);
    }
    return withHeaders(response, securityHeadersFor(request));
  };
}
