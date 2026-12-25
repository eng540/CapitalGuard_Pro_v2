import type { Request, RequestHandler } from "express";

// Stage 4.3 security quick wins for the Web (Telegram Mini App) origin.
//
// Framing: the Mini App is framed by Telegram Web, so X-Frame-Options
// DENY/SAMEORIGIN would break it. Framing is restricted with CSP
// frame-ancestors to self + Telegram origins instead. Routes with a
// stricter policy (public evidence, privacy, ledger: frame-ancestors
// 'none') set their own Content-Security-Policy after this middleware
// and override the default below.
export const TELEGRAM_FRAME_ANCESTORS =
  "'self' https://web.telegram.org https://*.telegram.org";

export const WEB_CONTENT_SECURITY_POLICY = [
  "default-src 'self'",
  // Vite bundle + the official Telegram bridge script; no inline script.
  "script-src 'self' https://telegram.org",
  // React style attributes / chart <style> need unsafe-inline for styles only.
  "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
  "font-src 'self' https://fonts.gstatic.com data:",
  "img-src 'self' data: blob:",
  "connect-src 'self'",
  "worker-src 'self' blob:",
  "manifest-src 'self'",
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self'",
  `frame-ancestors ${TELEGRAM_FRAME_ANCESTORS}`,
].join("; ");

export const PERMISSIONS_POLICY =
  "camera=(), microphone=(), geolocation=(), payment=(), usb=(), interest-cohort=()";

function isHttps(req: Request): boolean {
  if (req.protocol === "https") return true;
  const forwarded = req.headers["x-forwarded-proto"];
  const values = Array.isArray(forwarded) ? forwarded : forwarded?.split(",");
  return values?.some(value => value.trim().toLowerCase() === "https") ?? false;
}

/** Default protective headers for every Web response. Later, stricter
 * route handlers may override Content-Security-Policy / Cache-Control. */
export const securityHeaders: RequestHandler = (req, res, next) => {
  res.setHeader("Content-Security-Policy", WEB_CONTENT_SECURITY_POLICY);
  res.setHeader("X-Content-Type-Options", "nosniff");
  res.setHeader("Referrer-Policy", "no-referrer");
  res.setHeader("Permissions-Policy", PERMISSIONS_POLICY);
  // No X-Frame-Options: it cannot express the Telegram ancestor allowlist.
  if (isHttps(req)) {
    res.setHeader(
      "Strict-Transport-Security",
      "max-age=31536000; includeSubDomains",
    );
  }
  next();
};

const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);

function hostOf(value: string | undefined): string | null {
  if (!value) return null;
  try {
    return new URL(value).host.toLowerCase();
  } catch {
    return null;
  }
}

/**
 * CSRF defense for cookie-authenticated mutations (session cookie is
 * SameSite=None so the Mini App frame keeps it; see cookies.ts).
 *
 * Browsers always send Origin on POST/PUT/PATCH/DELETE fetch and form
 * requests and cannot suppress it cross-site, so a present-but-foreign
 * Origin (or Referer when Origin is absent) is rejected, as is
 * Sec-Fetch-Site: cross-site. Requests with no Origin/Referer are not
 * ambient-cookie browser requests (tests, server clients) and pass;
 * they still need the session cookie / signed initData to do anything.
 */
export const csrfProtection: RequestHandler = (req, res, next) => {
  if (SAFE_METHODS.has(req.method)) {
    next();
    return;
  }
  const fetchSite = req.headers["sec-fetch-site"];
  const host = req.headers.host?.toLowerCase();
  const originHost = hostOf(req.headers.origin);
  const refererHost = hostOf(req.headers.referer);
  const claimedHost = originHost ?? refererHost;
  const foreignOrigin = claimedHost !== null && host !== undefined && claimedHost !== host;
  const unparsableOrigin =
    (req.headers.origin !== undefined && originHost === null) ||
    (req.headers.origin === undefined &&
      req.headers.referer !== undefined &&
      refererHost === null);
  if (fetchSite === "cross-site" || foreignOrigin || unparsableOrigin) {
    res.setHeader("Cache-Control", "no-store");
    res.status(403).json({
      error: { code: "CSRF_REJECTED", message: "رُفض الطلب: مصدره لا يطابق هذا الموقع." },
    });
    return;
  }
  next();
};

// Exact client routes from client/src/App.tsx (+ workspace-access paths and
// aliases). Keep in sync when a route is added there; anything else is a
// real 404 that still renders the SPA NotFound page.
const SPA_EXACT_ROUTES = new Set([
  "/",
  "/app",
  "/studio",
  "/radar",
  "/smart",
  "/portfolio",
  "/recommendations",
  "/analyst/workspace",
  "/historical",
  "/signal-discovery",
  "/analysts",
  "/risk-studio",
  "/admin",
  "/404",
]);
const SPA_PARAM_ROUTES = [
  /^\/analysts\/[^/]+$/,
  /^\/analysts\/[^/]+\/proof\/[^/]+$/,
  /^\/record\/[^/]+$/,
];

export function isKnownSpaRoute(pathname: string): boolean {
  const path = pathname.length > 1 ? pathname.replace(/\/+$/, "") : pathname;
  return SPA_EXACT_ROUTES.has(path) || SPA_PARAM_ROUTES.some(route => route.test(path));
}

/** Cache policy for built static files: Vite content-hashed assets are
 * immutable for a year; index.html must revalidate so a deploy is seen;
 * other unhashed files get a short shared cache. */
export function staticCacheControl(filePath: string): string {
  const normalized = filePath.replace(/\\/g, "/");
  if (normalized.endsWith("/index.html") || normalized === "index.html") {
    return "no-cache";
  }
  if (normalized.includes("/assets/")) {
    return "public, max-age=31536000, immutable";
  }
  return "public, max-age=86400";
}
