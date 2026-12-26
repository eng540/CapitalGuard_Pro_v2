import { COOKIE_NAME } from "@shared/const";
import { ForbiddenError } from "@shared/_core/errors";
import { parse as parseCookieHeader } from "cookie";
import type { WebRequestLike } from "./context";
import { createHash, randomUUID, timingSafeEqual } from "node:crypto";
import { TELEGRAM_LAUNCH_HEADER, TELEGRAM_LAUNCH_MAX_LENGTH } from "../../shared/telegram-launch";
import { SignJWT, jwtVerify } from "jose";
import type { User } from "../../drizzle/schema";
import * as db from "../db";
import { ENV, requireWebSigningKey } from "./env";
export const SESSION_TTL_MS = 8 * 60 * 60 * 1000;
const SESSION_TTL_SECONDS = SESSION_TTL_MS / 1000;
const SESSION_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

type SessionClaims = { openId: string; appId: string; id: string; launchBinding?: string };
const BINDING = /^[0-9a-f]{64}$/;

function launchDigest(value: string | readonly string[] | undefined) {
  if (typeof value !== "string" || !value.trim() || value.length > TELEGRAM_LAUNCH_MAX_LENGTH) return null;
  return createHash("sha256").update(value.trim(), "utf8").digest("hex");
}


class SDKServer {
  private parseCookies(cookieHeader: string | undefined) {
    if (!cookieHeader) {
      return new Map<string, string>();
    }

    const parsed = parseCookieHeader(cookieHeader);
    return new Map(Object.entries(parsed));
  }

  async createSessionToken(openId: string, verifiedLaunch: string): Promise<string> {
    const binding = launchDigest(verifiedLaunch);
    if (!binding) throw new Error("TELEGRAM_LAUNCH_BINDING_REQUIRED");
    const key = requireWebSigningKey();
    const issuedAt = Math.floor(Date.now() / 1000);
    const expiresAt = issuedAt + SESSION_TTL_SECONDS;
    const id = randomUUID();
    const token = await new SignJWT({ tg_launch: binding })
      .setProtectedHeader({ alg: "HS256", typ: "JWT" })
      .setSubject(openId)
      .setIssuer(ENV.appId)
      .setAudience(ENV.appId)
      .setJti(id)
      .setIssuedAt(issuedAt)
      .setExpirationTime(expiresAt)
      .sign(key);
    await db.insertSession({ id, openId, appId: ENV.appId, expiresAt: new Date(expiresAt * 1000) });
    return token;
  }

  private async verifySessionClaims(token: string | undefined): Promise<SessionClaims | null> {
    if (!token) return null;
    try {
      const { payload } = await jwtVerify(token, requireWebSigningKey(), {
        algorithms: ["HS256"], typ: "JWT", issuer: ENV.appId, audience: ENV.appId,
        requiredClaims: ["sub", "jti", "iat", "exp"], maxTokenAge: SESSION_TTL_SECONDS,
      });
      const { sub, jti, iat, exp, tg_launch: launch } = payload;
      if (!sub || sub.length > 128 || !jti || !SESSION_ID.test(jti)
          || typeof iat !== "number" || typeof exp !== "number"
          || exp <= iat || exp - iat > SESSION_TTL_SECONDS) return null;
      if (launch !== undefined && (typeof launch !== "string" || !BINDING.test(launch))) return null;
      // Older cookies may still be identified for logout, but never authorize work.
      return { openId: sub, appId: ENV.appId, id: jti, launchBinding: launch };
    } catch {
      return null;
    }
  }

  private requestToken(req: WebRequestLike) {
    const cookieHeader = req.headers.cookie;
    const cookie = this.parseCookies(typeof cookieHeader === "string" ? cookieHeader : undefined).get(COOKIE_NAME);
    const authorization = req.headers.authorization;
    return cookie || (typeof authorization === "string" && authorization.startsWith("Bearer ") ? authorization.slice(7) : undefined);
  }

  private async boundRequestSession(req: WebRequestLike): Promise<SessionClaims | null> {
    const session = await this.verifySessionClaims(this.requestToken(req));
    const currentLaunchHeader = req.headers[TELEGRAM_LAUNCH_HEADER];
    const currentLaunch = typeof currentLaunchHeader === "string" ? currentLaunchHeader : undefined;
    if (!session?.launchBinding || typeof currentLaunch !== "string" || !BINDING.test(currentLaunch) ||
        !timingSafeEqual(Buffer.from(currentLaunch, "hex"), Buffer.from(session.launchBinding, "hex"))) return null;
    return session;
  }

  async revokeRequestSession(req: WebRequestLike) {
    // Logout or re-login with an unrelated launch must not delete another session.
    const session = await this.boundRequestSession(req);
    if (session) await db.deleteSession(session.id, session.appId, session.openId);
  }

  async authenticateRequest(req: WebRequestLike): Promise<User> {
    const session = await this.boundRequestSession(req);
    if (!session || !await db.hasActiveSession(session.id, session.appId, session.openId)) {
      throw ForbiddenError("Invalid session");
    }
    const user = await db.getUserByOpenId(session.openId);
    if (!user) throw ForbiddenError("User not found");
    await db.upsertUser({ openId: user.openId, lastSignedIn: new Date() });
    return user;
  }
}

export const sdk = new SDKServer();
