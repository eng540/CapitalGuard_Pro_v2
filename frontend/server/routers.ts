import { COOKIE_NAME } from "@shared/const";
import { TELEGRAM_LAUNCH_MAX_LENGTH } from "../shared/telegram-launch";
import { z } from "zod";
import { getSessionCookieOptions } from "./_core/cookies";
import { sdk, SESSION_TTL_MS } from "./_core/sdk";
import { clientNetworkKey, webResourceLimits, withRpcPermit } from "./_core/resource-limits";
import { systemRouter } from "./_core/systemRouter";
import { publicProcedure, router } from "./_core/trpc";
import { coreReadWorkspaceRole } from "./core-adapter";
import { capitalguardRouter } from "./capitalguard";
import * as db from "./db";
import { authenticateTelegramInitData, telegramAuthRejection, telegramAuthServiceError } from "./telegram-auth";

export const appRouter = router({
    // if you need to use socket.io, read and register route in server/_core/index.ts, all api should start with '/api/' so that the gateway can route correctly
  system: systemRouter,
  auth: router({
    me: publicProcedure.query(async ({ ctx }) => {
      ctx.res.setHeader?.("Cache-Control", "private, no-store");
      if (!ctx.user) return null;
      const match = /^telegram:(\d+)$/.exec(ctx.user.openId);
      if (!match) return { ...ctx.user, role: "user" as const, canCreateRecommendation: false };
      const access = await coreReadWorkspaceRole(Number(match[1]));
      if (access.role !== ctx.user.role) await db.upsertUser({ openId: ctx.user.openId, role: access.role });
      return { ...ctx.user, ...access };
    }),
    telegram: publicProcedure
      .input(z.object({ initData: z.string().trim().min(20).max(TELEGRAM_LAUNCH_MAX_LENGTH) }))
      .mutation(({ ctx, input }) => withRpcPermit(ctx.limits ?? webResourceLimits, "login", clientNetworkKey(ctx.req), ctx.res, async () => {
        ctx.res.setHeader?.("Cache-Control", "private, no-store");
        // Only verification and local initData validation can reject the user:
        // the typed rejection raised inside this block maps to HTTP 403.
        let identity;
        try {
          identity = await authenticateTelegramInitData(input.initData);
        } catch (error) {
          throw telegramAuthRejection(error) ?? telegramAuthServiceError(error);
        }
        // Downstream persistence/session work is always a server error on
        // failure - fixed public copy, bounded private classification - even
        // if its error text happens to match a known verifier deny code.
        try {
          await db.upsertUser({
            openId: identity.openId,
            name: identity.name,
            loginMethod: identity.loginMethod,
            role: identity.role,
            lastSignedIn: new Date(),
          });
          const user = await db.getUserByOpenId(identity.openId);
          if (!user) throw new Error("TELEGRAM_WEB_USER_NOT_PERSISTED");

          await sdk.revokeRequestSession(ctx.req);
          const sessionToken = await sdk.createSessionToken(user.openId, input.initData);
          ctx.res.cookie(COOKIE_NAME, sessionToken, {
            ...getSessionCookieOptions(ctx.req),
            maxAge: SESSION_TTL_MS,
          });
          return user;
        } catch (error) {
          throw telegramAuthServiceError(error);
        }
      })),
    logout: publicProcedure.mutation(async ({ ctx }) => {
      await sdk.revokeRequestSession(ctx.req);
      const cookieOptions = getSessionCookieOptions(ctx.req);
      ctx.res.clearCookie(COOKIE_NAME, cookieOptions);
      return {
        success: true,
      } as const;
    }),
  }),
  capitalguard: capitalguardRouter,

  // TODO: add feature routers here, e.g.
  // todo: router({
  //   list: protectedProcedure.query(({ ctx }) =>
  //     db.getUserTodos(ctx.user.id)
  //   ),
  // }),
});

export type AppRouter = typeof appRouter;
