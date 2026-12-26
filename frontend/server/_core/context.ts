import type { CreateExpressContextOptions } from "@trpc/server/adapters/express";
import type { User } from "../../drizzle/schema";
import { sdk } from "./sdk";
import { type WebResourceLimits, webResourceLimits } from "./resource-limits";

/** Platform-neutral request surface the router actually reads. Express
 * requests satisfy it structurally; the Cloudflare Pages fetch handler
 * builds the same shape from a Fetch Request, so one router serves both. */
export type WebRequestLike = {
  headers: Record<string, string | string[] | undefined>;
  protocol?: string;
  socket?: { remoteAddress?: string };
};

export type WebCookieOptions = {
  domain?: string;
  httpOnly?: boolean;
  path?: string;
  sameSite?: boolean | "lax" | "strict" | "none";
  secure?: boolean;
  maxAge?: number;
};

/** Platform-neutral response surface the router actually writes. */
export type WebResponseLike = {
  setHeader(name: string, value: string): void;
  cookie(name: string, value: string, options?: WebCookieOptions): void;
  clearCookie(name: string, options?: WebCookieOptions): void;
};

export type TrpcContext = {
  req: WebRequestLike;
  res: WebResponseLike;
  user: User | null;
  limits?: WebResourceLimits;
};

export async function createContext(
  opts: CreateExpressContextOptions, limits = webResourceLimits,
): Promise<TrpcContext> {
  let user: User | null = null;

  try {
    user = await sdk.authenticateRequest(opts.req);
  } catch (error) {
    // Authentication is optional for public procedures.
    user = null;
  }

  return {
    req: opts.req,
    res: opts.res,
    user,
    limits,
  };
}

/** Same identity resolution as createContext, for Fetch-API hosts
 * (Cloudflare Pages Functions / Workers). No silent fallback: a session
 * that does not prove the bound Telegram launch resolves to no user, and
 * protected procedures refuse in Arabic exactly as on Express. */
export async function createFetchContext(
  req: WebRequestLike, res: WebResponseLike, limits = webResourceLimits,
): Promise<TrpcContext> {
  let user: User | null = null;
  try {
    user = await sdk.authenticateRequest(req);
  } catch {
    user = null;
  }
  return { req, res, user, limits };
}
