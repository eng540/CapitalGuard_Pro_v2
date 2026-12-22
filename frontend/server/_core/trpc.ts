import { historicalIntakeCopy } from "@shared/arabic-user-copy.generated";
import { HISTORICAL_INTAKE_PROCEDURE, historicalIntakeSubmitMessage } from "@shared/web-intake";
import { ZodError } from "zod";
import { TELEGRAM_LAUNCH_REQUIRED } from "../../shared/telegram-launch";
import { NOT_ADMIN_ERR_MSG } from '@shared/const';
import { initTRPC, TRPCError } from "@trpc/server";
import superjson from "superjson";
import { CoreAnalystConfirmRejected } from "../analyst-confirm-rejection";
import { OwnerDecisionRefusal } from "../owner-decision-refusal";
import { CoreAnalystPreviewRejected } from "../analyst-preview-rejection";
import type { TrpcContext } from "./context";

const t = initTRPC.context<TrpcContext>().create({
  transformer: superjson,
  errorFormatter({ shape, error, path }) {
    if (path === HISTORICAL_INTAKE_PROCEDURE) {
      const issues = error.cause instanceof ZodError ? error.cause.issues : [];
      const message = issues.some(issue => issue.path[0] === "idempotencyKey") ? historicalIntakeCopy.submit.key
        : issues.some(issue => issue.path[0] === "items" && issue.path.length === 1 && (issue.code === "too_small" || issue.code === "too_big")) ? historicalIntakeCopy.submit.itemCount
        : issues.some(issue => issue.path[0] === "items" && issue.path[2] === "rawText" && issue.code === "too_big") ? historicalIntakeCopy.submit.itemLength
        : historicalIntakeSubmitMessage(shape.message, error.code);
      // Keep the original cause server-side, including when development stacks are enabled.
      const { stack: _internalStack, ...data } = shape.data;
      return { ...shape, message, data };
    }
    if (error.cause instanceof CoreAnalystPreviewRejected) {
      return { ...shape, data: { ...shape.data, analystPreviewReason: error.cause.reason } };
    }
    if (error.cause instanceof CoreAnalystConfirmRejected) {
      return { ...shape, data: { ...shape.data, analystConfirmReason: error.cause.reason } };
    }
    if (error.cause instanceof OwnerDecisionRefusal) {
      return { ...shape, data: { ...shape.data, ownerDecision: true } };
    }
    return shape;
  },
});

export const router = t.router;
export const publicProcedure = t.procedure;

const requireUser = t.middleware(async opts => {
  const { ctx, next } = opts;

  ctx.res.setHeader?.("Cache-Control", "private, no-store");
  if (!ctx.user || ctx.user.role === "user") {
    throw new TRPCError({ code: "UNAUTHORIZED", message: TELEGRAM_LAUNCH_REQUIRED });
  }

  return next({
    ctx: {
      ...ctx,
      user: ctx.user,
    },
  });
});

export const protectedProcedure = t.procedure.use(requireUser);

export function canAccessCapitalGuardRole(userRole: string, allowed: Array<"trader" | "analyst" | "admin">) {
  return userRole === "admin" || allowed.includes(userRole as "trader" | "analyst" | "admin");
}

function roleProcedure(roles: Array<"trader" | "analyst" | "admin">) {
  return protectedProcedure.use(
    t.middleware(async opts => {
      const user = opts.ctx.user;
      if (!user) {
        throw new TRPCError({ code: "UNAUTHORIZED", message: TELEGRAM_LAUNCH_REQUIRED });
      }
      if (!canAccessCapitalGuardRole(user.role, roles)) {
        throw new TRPCError({ code: "FORBIDDEN", message: "Your role cannot access this CapitalGuard workspace." });
      }
      return opts.next({ ctx: { ...opts.ctx, user } });
    })
  );
}

export const traderProcedure = roleProcedure(["trader"]);
// Use only for personal UserTrade commands; Core scopes the row to the session actor.
export const ownUserTradeProcedure = roleProcedure(["trader", "analyst"]);
export const analystProcedure = roleProcedure(["analyst"]);

export const adminProcedure = t.procedure.use(
  t.middleware(async opts => {
    const { ctx, next } = opts;

    ctx.res.setHeader?.("Cache-Control", "private, no-store");
  if (!ctx.user || ctx.user.role !== 'admin') {
      throw new TRPCError({ code: "FORBIDDEN", message: ctx.user ? NOT_ADMIN_ERR_MSG : TELEGRAM_LAUNCH_REQUIRED });
    }

    return next({
      ctx: {
        ...ctx,
        user: ctx.user,
      },
    });
  }),
);
