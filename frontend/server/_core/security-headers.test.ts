import { describe, expect, it, vi } from "vitest";
import {
  csrfProtection,
  isKnownSpaRoute,
  securityHeaders,
  staticCacheControl,
  WEB_CONTENT_SECURITY_POLICY,
} from "./security-headers";

function mockReqRes(headers: Record<string, string> = {}, method = "GET") {
  const req: any = { method, protocol: "https", headers, path: "/api/trpc/auth.me" };
  const res: any = {
    headers: {} as Record<string, string>,
    statusCode: 200,
    body: undefined as unknown,
    setHeader(name: string, value: string) { this.headers[name.toLowerCase()] = value; },
    status(code: number) { this.statusCode = code; return this; },
    json(body: unknown) { this.body = body; return this; },
  };
  return { req, res, next: vi.fn() };
}

describe("stage 4.3 security headers", () => {
  it("allows Telegram framing and never sends X-Frame-Options", () => {
    const { req, res, next } = mockReqRes();
    securityHeaders(req, res, next);
    expect(next).toHaveBeenCalledOnce();
    expect(res.headers["content-security-policy"]).toContain(
      "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org",
    );
    expect(res.headers["x-frame-options"]).toBeUndefined();
    expect(res.headers["x-content-type-options"]).toBe("nosniff");
    expect(res.headers["referrer-policy"]).toBe("no-referrer");
    expect(res.headers["permissions-policy"]).toContain("camera=()");
    expect(res.headers["strict-transport-security"]).toContain("max-age=31536000");
    expect(WEB_CONTENT_SECURITY_POLICY).toContain("script-src 'self' https://telegram.org");
    expect(WEB_CONTENT_SECURITY_POLICY).not.toContain("script-src 'self' 'unsafe-inline'");
    expect(WEB_CONTENT_SECURITY_POLICY).toContain("object-src 'none'");
  });

  it("omits HSTS on plain http", () => {
    const { req, res, next } = mockReqRes();
    req.protocol = "http";
    securityHeaders(req, res, next);
    expect(res.headers["strict-transport-security"]).toBeUndefined();
  });
});

describe("stage 4.3 CSRF origin check", () => {
  const host = { host: "capitalguard-web.example" };

  it("accepts same-origin mutation", () => {
    const { req, res, next } = mockReqRes(
      { ...host, origin: "https://capitalguard-web.example", "sec-fetch-site": "same-origin" },
      "POST",
    );
    csrfProtection(req, res, next);
    expect(next).toHaveBeenCalledOnce();
    expect(res.statusCode).toBe(200);
  });

  it("rejects cross-origin mutation", () => {
    const { req, res, next } = mockReqRes(
      { ...host, origin: "https://evil.example", "sec-fetch-site": "cross-site" },
      "POST",
    );
    csrfProtection(req, res, next);
    expect(next).not.toHaveBeenCalled();
    expect(res.statusCode).toBe(403);
    expect(res.body).toMatchObject({ error: { code: "CSRF_REJECTED" } });
  });

  it("rejects cross-site fetch metadata even without Origin", () => {
    const { req, res, next } = mockReqRes({ ...host, "sec-fetch-site": "cross-site" }, "POST");
    csrfProtection(req, res, next);
    expect(res.statusCode).toBe(403);
    expect(next).not.toHaveBeenCalled();
  });

  it("rejects foreign Referer when Origin is absent", () => {
    const { req, res, next } = mockReqRes(
      { ...host, referer: "https://evil.example/form" },
      "POST",
    );
    csrfProtection(req, res, next);
    expect(res.statusCode).toBe(403);
  });

  it("allows non-browser mutation without Origin/Referer and safe methods cross-origin", () => {
    const a = mockReqRes({ ...host }, "POST");
    csrfProtection(a.req, a.res, a.next);
    expect(a.next).toHaveBeenCalledOnce();
    const b = mockReqRes({ ...host, origin: "https://evil.example" }, "GET");
    csrfProtection(b.req, b.res, b.next);
    expect(b.next).toHaveBeenCalledOnce();
  });
});

describe("stage 4.3 SPA routes and static cache", () => {
  it("knows exact and parameterised client routes only", () => {
    for (const path of ["/", "/portfolio", "/analyst/workspace", "/historical",
      "/analysts", "/analysts/ABC-1", "/analysts/ABC-1/proof/REC-1", "/admin", "/404",
      "/record/REC-1"]) {
      expect(isKnownSpaRoute(path), path).toBe(true);
    }
    for (const path of ["/no-such-route", "/analysts/ABC-1/extra", "/api/trpc/x", "/assets/x.js",
      "/record", "/record/REC-1/extra"]) {
      expect(isKnownSpaRoute(path), path).toBe(false);
    }
  });

  it("caches hashed assets immutably and revalidates index.html", () => {
    expect(staticCacheControl("/srv/public/assets/index-abc123.js"))
      .toBe("public, max-age=31536000, immutable");
    expect(staticCacheControl("/srv/public/index.html")).toBe("no-cache");
    expect(staticCacheControl("/srv/public/licenses/recharts.txt"))
      .toBe("public, max-age=86400");
  });
});
