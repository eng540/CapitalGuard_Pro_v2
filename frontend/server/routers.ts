import { COOKIE_NAME } from "@shared/const";
import { z } from "zod";
import { getSessionCookieOptions } from "./_core/cookies";
import { sdk, SESSION_TTL_MS } from "./_core/sdk";
import { clientNetworkKey, webResourceLimits, withRpcPermit } from "./_core/resource-limits";
import { systemRouter } from "./_core/systemRouter";
import { publicProcedure, router } from "./_core/trpc";
import { capitalguardRouter } from "./capitalguard";
import * as db from "./db";
import { authenticateTelegramInitData, telegramAuthRejection } from "./telegram-auth";

export const appRouter = router({
    // if you need to use socket.io, read and register route in server/_core/index.ts, all api should start with '/api/' so that the gateway can route correctly
  system: systemRouter,
  auth: router({
    me: publicProcedure.query(opts => opts.ctx.user),
    telegram: publicProcedure
      .input(z.object({ initData: z.string().trim().min(20).max(10_000) }))
      .mutation(({ ctx, input }) => withRpcPermit(ctx.limits ?? webResourceLimits, "login", clientNetworkKey(ctx.req), ctx.res, async () => {
        try {
          const identity = await authenticateTelegramInitData(input.initData);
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
          const sessionToken = await sdk.createSessionToken(user.openId);
          ctx.res.cookie(COOKIE_NAME, sessionToken, {
            ...getSessionCookieOptions(ctx.req),
            maxAge: SESSION_TTL_MS,
          });
          return user;
        } catch (error) {
          // A proven Telegram auth rejection reaches the user as HTTP 403
          // (FORBIDDEN), never as a server error; every other failure is
          // rethrown unchanged.
          throw telegramAuthRejection(error) ?? error;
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
