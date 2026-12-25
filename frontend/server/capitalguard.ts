import { closedResultMissing } from "../shared/closed-results";
import { closedResultEvidenceInput, coreGetClosedResultEvidence } from "./core-adapter";
import { ANALYST_PROOF_NOT_ACCESSIBLE } from "../shared/analyst-proof";
import { tradeCommandOutcomeInput } from "../shared/trade-command-outcome";
import { historicalIntakeItemReason } from "@shared/web-intake";
import type { CoreHistoricalIntakeBatch, CoreHistoricalIntakeResponse } from "./core-adapter";
import { calculatePositionRisk } from "../shared/position-risk";
import { TELEGRAM_LAUNCH_REQUIRED } from "../shared/telegram-launch";
import { makeChannelAuditRouter } from "./channel-audit";
import { chartAsset, chartMarket } from "../shared/recommendation-chart";
import { coreGetRecommendationChartMarket, coreGetPersonalAlerts, coreMarkPersonalAlertRead, coreGetRecommendationRecord, coreGetAnalystWorkspace, recordLayers, coreGetClosedResultsArchive, type CoreCommandError } from "./core-adapter";
import { CoreAnalystConfirmRejected } from "./analyst-confirm-rejection";
import { CoreAnalystPreviewRejected } from "./analyst-preview-rejection";
import { z } from "zod";
import { TRPCError } from "@trpc/server";
import { webResourceLimits, withRpcPermit } from "./_core/resource-limits";
import { randomUUID } from "node:crypto";
import { getWebUserCount } from "./db";
import { adminProcedure, analystProcedure, ownUserTradeProcedure, protectedProcedure, router, traderProcedure } from "./_core/trpc";
import {   coreCancelPendingUserTrade, coreCloseUserTrade, coreConfirmAnalystRecommendation, coreCreateHistoricalIntake, coreReadHistoricalIntakeOutcome, coreReadUserTradeCommandOutcome, coreCorrectHistoricalItem, coreGetAnalystAssets, coreGetAnalystDashboard, coreGetApprovedSignalDiscovery, coreGetSignalDiscovery, coreListHistoricalIntake, coreGetHistoricalIntakeReport, coreGetAnalystPublicationChannels, coreGetAnalystRecommendationPublication, coreGetAnalysts, coreGetHistoricalIntake, coreGetHistoricalTrustQuality, coreGetHistoricalTrustReadiness, coreGetOperationsFeed, coreGetPrice, coreGetR5Readiness, coreGetSignal, coreGetTraderHistorical, coreGetTraderReadModel, coreGetTraderRecommendationDetail, coreGetTraderRecommendationPaperProof, coreGetTraderRecommendations, coreIngestHistoricalEvidence, coreListOwnerReviewBatches, coreMoveUserTradeStopToBreakeven, corePartialCloseUserTrade, corePreviewAnalystRecommendation, corePreviewHistoricalBatchReview, coreReplayHistoricalSignalFromBinance, coreReplayReviewedBatchFromBinance, coreRetryHistoricalReplay, coreReviewHistoricalBatch, coreUpdatePendingUserTradeEntry, probeCoreHealth } from "./core-adapter";
import { coreReadPrivateLedgerSummary, coreReadChannelFollowing, coreSetChannelFollowing, coreAssignAnalyst, coreReadRecommendationAttempt, coreReadWorkspaceRole, HISTORICAL_INTAKE_KEY_REQUIRED } from "./core-adapter";
import { coreGetAnalystDossier, coreCompareAnalysts, coreGetAnalystProof, comparisonExplanation } from "./core-adapter";
import { coreListOwnerControls, coreSetOwnerControl, ownerDecisionMessage, ownerPolicyReadFailureMessage, ownerRestrictionMessage } from "./core-adapter";
import { OwnerDecisionRefusal } from "./owner-decision-refusal";

const riskInput = z.object({
  capital: z.number().positive(),
  riskPercent: z.number().positive().max(10).default(1),
  riskAmount: z.number().positive().optional(),
  entry: z.number().positive(),
  stop: z.number().positive(),
  side: z.enum(["long", "short"]),
  leverage: z.number().finite().positive().max(125).default(1),
});

/** Stored share precision on the literal decimal representation, never a
 * float tolerance: 50.000000000000001 refuses instead of collapsing to 50. */
function shareLiteralIsStorable(text: string): boolean {
  const match = /^[+]?(\d+)(?:\.(\d+))?$/.exec(text.trim());
  if (!match) return false;
  return (match[2] ?? "").replace(/0+$/, "").length <= 2;
}

/** Share arrives as a literal string and is validated before any numeric
 * conversion: JSON number parsing would collapse 99.950000000000001 to
 * 99.95 before a z.number() check could ever see the written precision. */
const shareLiteral = (min: number) => z.string().trim()
  .refine(v => shareLiteralIsStorable(v), "حصص الأهداف تُحفظ بدقة 0.01% (خانتان عشريتان كحد أقصى)")
  .transform(v => Number(v))
  .refine(v => Number.isFinite(v) && v >= min && v <= 100, "حصص الأهداف تُحفظ بدقة 0.01% (خانتان عشريتان كحد أقصى)");

const historicalCorrectionInput = z.object({
  note: z.string().trim().max(240).optional(),
  batchId: z.number().int().positive(),
  idempotencyKey: z.uuid(),
  itemId: z.number().int().positive(),
  asset: z.string().trim().min(1).max(24).optional(),
  side: z.enum(["LONG", "SHORT"]).optional(),
  market: z.string().trim().min(2).max(32).optional(),
  entry: z.number().finite().positive().optional(),
  stopLoss: z.number().finite().positive().optional(),
  targets: z.array(z.object({ price: z.number().finite().positive(), percentage: shareLiteral(0).optional() })).max(20).optional(),
});

const analystRecommendationInput = z.object({
  asset: z.string().trim().min(3).max(24).regex(/^[A-Z0-9]+$/),
  side: z.enum(["LONG", "SHORT"]),
  market: z.string().trim().min(2).max(32),
  orderType: z.enum(["LIMIT", "MARKET", "STOP_MARKET"]),
  entry: z.number().nonnegative(),
  reviewedMarketEntry: z.string().regex(/^[0-9]{1,24}(?:\.[0-9]{1,24})?$/).optional(),
  marketSlippagePct: z.string().regex(/^[0-9]{1,2}(?:\.[0-9]{1,6})?$/).optional(),
  stopLoss: z.number().positive(),
  stopLossExact: z.string().regex(/^[0-9]{1,24}(?:\.[0-9]{1,24})?$/).optional(),
  targetsRaw: z.string().trim().min(1).max(1_000),
  notes: z.string().max(2_000).optional(),
  leverage: z.string().trim().max(16).optional(),
  validUntil: z.string().trim().max(64).optional(),
  channelIds: z.array(z.number().int()).max(20),
  entryPlan: z.union([
    z.strictObject({ mode: z.literal("zone"),
      price: z.string().regex(/^[0-9]{1,24}(?:\.[0-9]{1,24})?$/),
      priceTo: z.string().regex(/^[0-9]{1,24}(?:\.[0-9]{1,24})?$/) }),
    z.strictObject({ mode: z.literal("weighted"),
      rows: z.array(z.strictObject({
        price: z.string().regex(/^[0-9]{1,24}(?:\.[0-9]{1,24})?$/),
        share: z.string().regex(/^[0-9]{1,3}(?:\.[0-9]{1,2})?$/).nullable(),
      })).min(2).max(12) }),
  ]).optional(),
}).superRefine((value, ctx) => {
  if (value.entryPlan && value.orderType !== "LIMIT") {
    ctx.addIssue({ code: "custom", path: ["entryPlan"], message: "منطقة الدخول والدخول الموزون لأوامر LIMIT فقط" });
  }
  if (value.entryPlan?.mode === "weighted") {
    const stated = value.entryPlan.rows.map(row => row.share).filter((share): share is string => share !== null);
    const hundredths = stated.reduce((sum, share) => sum + Math.round(Number(share) * 100), 0);
    if (hundredths > 10000) {
      ctx.addIssue({ code: "custom", path: ["entryPlan"], message: "مجموع حصص الدخول لا يتجاوز 100% والباقي معلن غير ممول" });
    }
  }
  if (value.orderType === "MARKET" && value.validUntil) {
    ctx.addIssue({ code: "custom", path: ["validUntil"], message: "Pending validity applies only to Limit or Stop Market" });
  }
  if (value.orderType !== "MARKET" && value.entry <= 0) {
    ctx.addIssue({ code: "custom", path: ["entry"], message: "Entry price must be greater than zero for Limit or Stop Market" });
  }
});

export function calculateRiskPlan(input: z.infer<typeof riskInput>) {
  const plan = calculatePositionRisk({ capital:input.capital,riskPercent:input.riskPercent ?? 1,entry:input.entry,
    stop:input.stop,side:input.side,directRiskAmount:input.riskAmount });
  if (!plan.ok) return { valid: false, reason: "STOP_DIRECTION_INVALID", riskAmount: 0, quantity: 0, notional: 0 };
  const {riskAmount,quantity}=plan;
  const leverage = input.leverage ?? 1;
  const notional = quantity * input.entry;
  const marginRequired = notional / leverage;
  return {
    valid: true,
    reason: "RISK_PLAN_READY",
    riskAmount: Number(riskAmount.toFixed(2)),
    quantity: Number(quantity.toFixed(6)),
    notional: Number(notional.toFixed(2)),
    leverage,
    marginRequired: Number(marginRequired.toFixed(2)),
    liquidationBufferNote: leverage > 10 ? "HIGH_LEVERAGE_REVIEW_REQUIRED" : "MANUAL_REVIEW_REQUIRED",
  };
}

const analystCode = z.string().trim().toUpperCase().regex(/^[A-Z0-9-]{1,40}$/);
const analystMarket = z.enum(["Spot", "Futures"]);
const analystAccountId = z.number().int().positive();
const analystDays = z.union([z.literal(7), z.literal(30), z.literal(90), z.literal(365)]);
const analystComparisonInput = z.strictObject({
  codes: z.array(analystCode).min(2).max(3), market: analystMarket, days: analystDays, accountId: analystAccountId,
  explanation: comparisonExplanation.optional(),
}).refine(value => new Set(value.codes).size === value.codes.length, { path: ["codes"], message: "Analyst codes must be unique" });

/**
 * These procedures deliberately return no local financial records. Core API is the
 * only source of truth for financial data and will progressively supply read models.
 */
function coreOwnedSnapshot() {
  return { connection: "core_api_required", portfolio: null, trades: [], recommendations: [], analyst: null, historical: [] };
}

async function adminOverview() {
  let connection: "ready" | "degraded" = "degraded";
  try {
    await probeCoreHealth();
    connection = "ready";
  } catch (error) {
    console.warn("[CapitalGuard Admin] Core health unavailable", error instanceof Error ? error.message : "unknown");
  }
  return { connection, users: await getWebUserCount(), channels: 0, pendingReviews: 0 };
}

export function telegramIdFromWebSession(openId: string): number {
  const match = /^telegram:(\d+)$/.exec(openId);
  const telegramId = match ? Number(match[1]) : Number.NaN;
  if (!Number.isSafeInteger(telegramId) || telegramId <= 0) throw new Error("CAPITALGUARD_TMA_SESSION_REQUIRED");
  return telegramId;
}

// Browser-facing copy only. Core's stored reason and receipt facts stay unchanged.
function displayHistoricalReceiptReason<T extends { rejection_reason: string | null }>(item: T) {
  return item && typeof item === "object" && "rejection_reason" in item
    ? { ...item, rejection_reason: historicalIntakeItemReason(item.rejection_reason) } : item;
}

function displayIntakeBatch(batch: CoreHistoricalIntakeBatch): CoreHistoricalIntakeBatch {
  if (!Array.isArray(batch?.items)) return batch;
  return { ...batch, items: batch.items.map(displayHistoricalReceiptReason) };
}

function displayIntakeResponse(result: CoreHistoricalIntakeResponse): CoreHistoricalIntakeResponse {
  return { ...result, batch: displayIntakeBatch(result.batch) };
}

// An owner restriction must reach the user with its declared Arabic
// reason on every surface, never as a generic Core failure.
async function withOwnerReason<T>(read: Promise<T>): Promise<T> {
  try {
    return await read;
  } catch (error) {
    const restricted = ownerRestrictionMessage(error);
    if (restricted) throw new TRPCError({ code: "FORBIDDEN", message: restricted });
    throw error;
  }
}

export const capitalguardRouter = router({
  workspace: protectedProcedure.query(() => coreOwnedSnapshot()),
  privateLedgerSummary: protectedProcedure.query(({ ctx }) =>
    withOwnerReason(coreReadPrivateLedgerSummary(telegramIdFromWebSession(ctx.user.openId)))),
  channelFollowing: protectedProcedure.input(z.object({ afterId: z.number().int().nonnegative().default(0) })).query(({ ctx, input }) =>
    withOwnerReason(coreReadChannelFollowing(telegramIdFromWebSession(ctx.user.openId), input.afterId))),
  setChannelFollowing: protectedProcedure.input(z.object({ watchId: z.number().int().positive(), following: z.boolean(), expectedVersion: z.string().min(1).max(64) })).mutation(({ ctx, input }) =>
    coreSetChannelFollowing(telegramIdFromWebSession(ctx.user.openId), input)),
  recommendations: protectedProcedure.query(({ ctx }) => withOwnerReason(coreGetTraderRecommendations(telegramIdFromWebSession(ctx.user.openId)))),
  myAlerts: protectedProcedure.input(z.void()).query(async ({ ctx }) => {
    let actor: number;
    try { actor = telegramIdFromWebSession(ctx.user.openId); }
    catch { throw new TRPCError({ code: "FORBIDDEN", message: TELEGRAM_LAUNCH_REQUIRED }); }
    try {
      return { state: "ready" as const, read: await coreGetPersonalAlerts(actor) };
    } catch (error) {
      const refusal = error as CoreCommandError;
      if (refusal.code === "ALERT_ACTOR_REQUIRED") {
        throw new TRPCError({ code: "FORBIDDEN", message: TELEGRAM_LAUNCH_REQUIRED });
      }
      const restricted = ownerRestrictionMessage(error);
      if (restricted) return { state: "unavailable" as const, reason: restricted };
      if (refusal.status === 404) {
        return { state: "unavailable" as const };
      }
      throw new TRPCError({ code: "INTERNAL_SERVER_ERROR", message: "تعذر تحميل تنبيهاتك الآن. أعد المحاولة." });
    }
  }),
  // Outputs E layered record, authorized like the working bot
  // destination: matched Telegram identity for every layer, and Core
  // additionally verifies membership of an actual publication channel
  // for the follower layer. Unknown, unpublished and unauthorized share
  // one neutral NOT_FOUND — existence is never distinguished.
  recommendationRecord: protectedProcedure
    .input(z.strictObject({ ref: z.string().trim().min(1).max(40),
      layer: z.enum(recordLayers).default("follower") }))
    .query(async ({ ctx, input }) => {
      ctx.res.setHeader("Cache-Control", "private, no-store");
      const neutral = new TRPCError({ code: "NOT_FOUND",
        message: "هذا السجل غير متاح لهذا الحساب أو رابطه غير صحيح. افتحه من حسابك الموثق في تيليجرام، أو من زر «سجل التوصية» في قناته إن كنت عضواً فيها." });
      let actor: number;
      try { actor = telegramIdFromWebSession(ctx.user.openId); }
      catch { throw neutral; }
      try {
        return await coreGetRecommendationRecord(input.ref, input.layer, actor);
      } catch (error) {
        const restricted = ownerRestrictionMessage(error);
        if (restricted) throw new TRPCError({ code: "FORBIDDEN", message: restricted });
        const refusal = error as CoreCommandError;
        if (refusal.status === 403 || refusal.status === 404) throw neutral;
        throw new TRPCError({ code: "SERVICE_UNAVAILABLE", message: "تعذرت قراءة سجل التوصية الآن. أعد المحاولة بعد قليل." });
      }
    }),
  markAlertRead: protectedProcedure.input(z.strictObject({ alertId: z.int().positive() }))
    .mutation(async ({ ctx, input }) => {
      let actor: number;
      try { actor = telegramIdFromWebSession(ctx.user.openId); }
      catch { throw new TRPCError({ code: "FORBIDDEN", message: TELEGRAM_LAUNCH_REQUIRED }); }
      try {
        return await coreMarkPersonalAlertRead(actor, input.alertId);
      } catch (error) {
        const restricted = ownerRestrictionMessage(error);
        if (restricted) throw new TRPCError({ code: "FORBIDDEN", message: restricted });
        const refusal = error as CoreCommandError;
        if (refusal.status === 404) throw new TRPCError({ code: "NOT_FOUND", message: "هذا التنبيه غير موجود في حسابك." });
        throw new TRPCError({ code: "SERVICE_UNAVAILABLE", message: "تعذر تسجيل الاطلاع الآن. أعد المحاولة." });
      }
    }),
  analystWorkspace: protectedProcedure.query(async ({ ctx }) => {
    ctx.res.setHeader("Cache-Control", "private, no-store");
    let actor: number;
    try { actor = telegramIdFromWebSession(ctx.user.openId); }
    catch { throw new TRPCError({ code: "FORBIDDEN", message: TELEGRAM_LAUNCH_REQUIRED }); }
    try {
      return await coreGetAnalystWorkspace(actor);
    } catch (error) {
      const restricted = ownerRestrictionMessage(error);
      if (restricted) throw new TRPCError({ code: "FORBIDDEN", message: restricted });
      const refusal = error as CoreCommandError;
      if (refusal.code === "ANALYST_ROLE_REQUIRED")
        throw new TRPCError({ code: "FORBIDDEN",
          message: refusal.detailMessage || "مسودات ومنشورات المحلل للمحللين المفعّلين." });
      throw new TRPCError({ code: "SERVICE_UNAVAILABLE", message: "تعذرت قراءة مسوداتك ومنشوراتك الآن. أعد المحاولة." });
    }
  }),
  closedResultsArchive: protectedProcedure.input(z.strictObject({accountId:z.int().positive()}).optional()).query(async ({ input, ctx }) => {
    ctx.res.setHeader("Cache-Control", "private, no-store");
    if (input && input.accountId !== ctx.user.id) throw new TRPCError({ code: "FORBIDDEN", message: TELEGRAM_LAUNCH_REQUIRED });
    let actor: number;
    try { actor = telegramIdFromWebSession(ctx.user.openId); }
    catch { throw new TRPCError({ code: "FORBIDDEN", message: TELEGRAM_LAUNCH_REQUIRED }); }
    try {
      const read = await coreGetClosedResultsArchive(actor);
      return { state: "ready" as const, read, ...(input ? { accountId: ctx.user.id } : {}) };
    } catch (error) {
      const refusal = error as CoreCommandError;
      if (refusal.code === "CLOSED_RESULTS_ACTOR_REQUIRED") {
        throw new TRPCError({ code: "FORBIDDEN", message: TELEGRAM_LAUNCH_REQUIRED });
      }
      const restricted = ownerRestrictionMessage(error);
      if (restricted) return { state: "unavailable" as const, reason: restricted };
      if (refusal.status === 404) return { state: "unavailable" as const };
      throw new TRPCError({ code: "INTERNAL_SERVER_ERROR", message: "تعذر تحميل أرشيف النتائج الآن. أعد المحاولة." });
    }
  }),
  closedResultEvidence: protectedProcedure.input(closedResultEvidenceInput).query(async ({ input, ctx }) => {
    ctx.res.setHeader("Cache-Control", "private, no-store");
    if (input.accountId !== ctx.user.id) throw new TRPCError({ code: "FORBIDDEN", message: TELEGRAM_LAUNCH_REQUIRED });
    let actor: number;
    try { actor = telegramIdFromWebSession(ctx.user.openId); }
    catch { throw new TRPCError({ code: "FORBIDDEN", message: TELEGRAM_LAUNCH_REQUIRED }); }
    try {
      const read = await coreGetClosedResultEvidence(actor, input.scope, input.ref);
      return { read, authorization: input };
    } catch (error) {
      const restricted = ownerRestrictionMessage(error);
      if (restricted) throw new TRPCError({ code: "FORBIDDEN", message: restricted });
      const refusal = error as CoreCommandError;
      if (refusal.status === 403 || refusal.status === 404) throw new TRPCError({ code: "NOT_FOUND", message: closedResultMissing });
      throw new TRPCError({ code: "SERVICE_UNAVAILABLE", message: "تعذرت قراءة دليل النتيجة الآن. أعد المحاولة." });
    }
  }),
  recommendationChartMarket: protectedProcedure.input(z.strictObject({ asset: chartAsset, market: chartMarket }))
    .query(({ input, ctx }) => {
      const actor = telegramIdFromWebSession(ctx.user.openId);
      ctx.res.setHeader("Cache-Control", "private, no-store");
      return withRpcPermit(ctx.limits ?? webResourceLimits, "recommendationChart", String(actor), ctx.res,
        () => coreGetRecommendationChartMarket(input.asset, input.market));
    }),
  recommendationDetail: protectedProcedure
    .input(z.strictObject({ publicRef: z.string().trim().min(1).max(80), paper_proof: z.boolean().optional() })
      .refine(input => !input.paper_proof || /^REC-[0-9A-F]{26}$/.test(input.publicRef), {
        path: ["publicRef"], message: "CAPITALGUARD_PAPER_PUBLIC_REF_REQUIRED",
      }))
    .query(async ({ ctx, input }) => {
      const telegramId = telegramIdFromWebSession(ctx.user.openId);
      if (input.paper_proof) {
        ctx.res.setHeader("Cache-Control", "no-store");
        return coreGetTraderRecommendationPaperProof(telegramId, input.publicRef);
      }
      return coreGetTraderRecommendationDetail(telegramId, input.publicRef);
    }),
  discoverAnalysts: protectedProcedure.query(({ ctx }) => {
    ctx.res.setHeader("Cache-Control", "private, no-store");
    return coreGetAnalysts(telegramIdFromWebSession(ctx.user.openId));
  }),
  analystDossier: protectedProcedure.input(z.strictObject({ code: analystCode, market: analystMarket, days: analystDays, accountId: analystAccountId })).query(async ({ input, ctx }) => {
    if (input.accountId !== ctx.user.id) throw new TRPCError({ code: "FORBIDDEN", message: TELEGRAM_LAUNCH_REQUIRED });
    ctx.res.setHeader("Cache-Control", "private, no-store");
    const result = await coreGetAnalystDossier(telegramIdFromWebSession(ctx.user.openId), input.code, input.market, input.days);
    return { ...result, authorization: input };
  }),
  analystProof: protectedProcedure.input(z.strictObject({ code: analystCode, market: analystMarket, ref: z.string().regex(/^REC-[A-Z0-9-]{1,36}$/), accountId: analystAccountId })).query(async ({ input, ctx }) => {
    if (input.accountId !== ctx.user.id) throw new TRPCError({ code: "FORBIDDEN", message: TELEGRAM_LAUNCH_REQUIRED });
    ctx.res.setHeader("Cache-Control", "private, no-store");
    const actor = telegramIdFromWebSession(ctx.user.openId);
    try {
      const result = await coreGetAnalystProof(actor, input.code, input.market, input.ref);
      return { ...result, authorization: input };
    } catch (error) {
      const restricted = ownerRestrictionMessage(error);
      if (restricted) throw new TRPCError({ code: "FORBIDDEN", message: restricted });
      const { status } = (error ?? {}) as CoreCommandError;
      if (status === 403 || status === 404) throw new TRPCError({ code: "NOT_FOUND", message: ANALYST_PROOF_NOT_ACCESSIBLE });
      throw new TRPCError({ code: "SERVICE_UNAVAILABLE", message: "تعذر التحقق من صلاحية عرض الإثبات الآن." });
    }
  }),
  signalDiscovery: protectedProcedure.input(z.object({ asset: z.string().trim().max(24).optional(), windowDays: z.number().int().min(1).max(3650).default(30), approvedScopeOnly: z.literal(true).optional() })).query(async ({ input, ctx }): Promise<Awaited<ReturnType<typeof coreGetApprovedSignalDiscovery>>> => {
    if (!input.approvedScopeOnly) return coreGetSignalDiscovery(input);
    ctx.res.setHeader("Cache-Control", "private, no-store");
    return coreGetApprovedSignalDiscovery(input);
  }),
  compareAnalysts: protectedProcedure.input(analystComparisonInput).query(async ({ input, ctx }) => {
    if (input.accountId !== ctx.user.id) throw new TRPCError({ code: "FORBIDDEN", message: TELEGRAM_LAUNCH_REQUIRED });
    ctx.res.setHeader("Cache-Control", "private, no-store");
    if (input.explanation && !input.codes.includes(input.explanation.code)) {
      throw new TRPCError({ code:"NOT_FOUND", message:ANALYST_PROOF_NOT_ACCESSIBLE });
    }
    const actor = telegramIdFromWebSession(ctx.user.openId);
    try {
      const result = await coreCompareAnalysts(actor, input.codes, input.market, input.days, undefined, undefined, input.explanation);
      return { ...result, authorization: input };
    } catch (error) {
      const restricted = ownerRestrictionMessage(error);
      if (restricted) throw new TRPCError({ code: "FORBIDDEN", message: restricted });
      if (!input.explanation) throw error;
      const {status, code} = (error ?? {}) as CoreCommandError;
      if (status === 409 && code === "COMPARISON_FRAME_CHANGED") throw new TRPCError({ code:"CONFLICT", message:"تغيّرت القراءة المأذونة. لم نعرض دليلاً من إطار المقارنة السابق." });
      if (status === 403 || status === 404) throw new TRPCError({ code:"NOT_FOUND", message:ANALYST_PROOF_NOT_ACCESSIBLE });
      throw new TRPCError({ code:"SERVICE_UNAVAILABLE", message:"تعذرت إعادة التحقق من دليل المقارنة." });
    }
  }),
  historicalBatches: protectedProcedure.query(({ ctx }) => withOwnerReason(coreGetTraderHistorical(telegramIdFromWebSession(ctx.user.openId)))),
  historicalWallet: protectedProcedure.query(({ ctx }) => withOwnerReason(coreGetTraderHistorical(telegramIdFromWebSession(ctx.user.openId)))),
  historicalCorrectItem: protectedProcedure.input(historicalCorrectionInput).mutation(({ ctx, input }) => coreCorrectHistoricalItem({
    actorTelegramId: telegramIdFromWebSession(ctx.user.openId),
    batchId: input.batchId,
    itemId: input.itemId,
    fields: {
      asset: input.asset,
      side: input.side,
      market: input.market,
      entry: input.entry,
      stop_loss: input.stopLoss,
      targets: input.targets,
    },
    idempotencyKey: input.idempotencyKey,
    note: input.note,
  }).then(displayIntakeResponse).catch((error: unknown) => {
    const restricted = ownerRestrictionMessage(error);
    if (restricted) throw new TRPCError({ code: "FORBIDDEN", message: restricted });
    throw error;
  })),
  channelAudit: makeChannelAuditRouter(telegramIdFromWebSession),
  historicalIntake: protectedProcedure.input(z.object({
    idempotencyKey: z.uuid({ error: HISTORICAL_INTAKE_KEY_REQUIRED }),
    sourceKind: z.enum(["TELEGRAM_EXPORT", "MANUAL_ADMIN_IMPORT"]),
    inputMode: z.enum(["PASTE", "UPLOAD", "TELEGRAM_EXPORT"]),
    items: z.array(z.object({
      itemKey: z.string().trim().max(120).optional(),
      rawText: z.string().max(50_000).nullable().optional(),
      sourceChatId: z.number().int().optional(),
      sourceMessageId: z.number().int().optional(),
      sourceMessageRevision: z.number().int().min(0).max(1000).optional(),
      sourceMessageTimestamp: z.string().datetime().optional(),
      sourceReplyToMessageId: z.number().int().optional(),
      sourceUri: z.string().trim().max(500).optional(),
      sourceOriginType: z.string().trim().max(40).optional(),
      relatedItemKey: z.string().trim().max(120).optional(),
      media: z.record(z.string(), z.unknown()).optional(),
    })).min(1).max(5000),
    isPartial: z.boolean().default(false),
    batchLabel: z.string().trim().max(255).optional(),
  })).mutation(({ ctx, input }) => {
    const actorTelegramId = telegramIdFromWebSession(ctx.user.openId);
    return withOwnerReason(withRpcPermit(ctx.limits ?? webResourceLimits, "intake", ctx.user.openId, ctx.res,
      () => coreCreateHistoricalIntake({ actorTelegramId, ...input })).then(displayIntakeResponse));
  }),
  historicalIntakeOutcome: protectedProcedure.input(z.object({ operationKey: z.uuid() })).mutation(({ ctx, input }) =>
    withOwnerReason(withRpcPermit(ctx.limits ?? webResourceLimits, "intakeOutcome", ctx.user.openId, ctx.res,
      () => coreReadHistoricalIntakeOutcome(telegramIdFromWebSession(ctx.user.openId), input.operationKey)))),
  historicalIntakeList: protectedProcedure.query(async ({ ctx }) => {
    const result = await withOwnerReason(coreListHistoricalIntake(telegramIdFromWebSession(ctx.user.openId)));
    return { ...result, batches: result.batches.map(displayIntakeBatch) };
  }),
  historicalIntakeReport: protectedProcedure.input(z.object({ batchId: z.number().int().positive() })).query(({ ctx, input }) => withOwnerReason(coreGetHistoricalIntakeReport(input.batchId, telegramIdFromWebSession(ctx.user.openId)))),
  historicalIntakeDetail: protectedProcedure.input(z.object({ batchId: z.number().int().positive() })).query(({ ctx, input }) => withOwnerReason(coreGetHistoricalIntake(input.batchId, telegramIdFromWebSession(ctx.user.openId)).then(displayIntakeResponse))),
    retryHistoricalReplay: adminProcedure.input(z.object({ receiptId: z.number().int().positive() })).mutation(({ ctx, input }) => coreRetryHistoricalReplay({ actorTelegramId: telegramIdFromWebSession(ctx.user.openId), receiptId: input.receiptId, idempotencyKey: randomUUID() })),
  core: router({
    health: protectedProcedure.query(() => probeCoreHealth()),
    price: protectedProcedure.input(z.object({ symbol: z.string().trim().min(3).max(24).regex(/^[A-Z0-9]+$/), market: z.enum(["Spot", "Futures"]).optional() })).query(({ input }) => coreGetPrice(input.symbol, undefined, undefined, input.market)),
    signal: protectedProcedure.input(z.object({ recId: z.number().int().positive() })).query(({ ctx, input }) => coreGetSignal(input.recId, telegramIdFromWebSession(ctx.user.openId))),
    traderSnapshot: protectedProcedure.input(z.strictObject({accountId:z.number().int().positive()}).optional()).query(async ({ctx,input}) => {
      if (input && input.accountId !== ctx.user.id) throw new TRPCError({code:"FORBIDDEN",message:TELEGRAM_LAUNCH_REQUIRED});
      const actor = telegramIdFromWebSession(ctx.user.openId);
      ctx.res.setHeader("Cache-Control", "private, no-store");
      try {
        const read = await coreGetTraderReadModel(actor);
        if (!input) return read as Awaited<ReturnType<typeof coreGetTraderReadModel>> & {authorization?:{accountId:number}};
        if (read.user?.telegram_id !== actor) throw new Error("CAPITALGUARD_POSITION_SCOPE_MISMATCH");
        return {...read,authorization:{accountId:ctx.user.id}};
      } catch (error) {
        // An owner restriction decision reaches the trader with Core's
        // declared Arabic reason verbatim, marked as a decision. A
        // policy-read failure is a read failure, never a restriction.
        // Everything else stays the generic failure it was.
        const decision = ownerDecisionMessage(error, "web_personal_reads");
        if (decision) throw new TRPCError({code:"FORBIDDEN",message:decision,cause:new OwnerDecisionRefusal(decision)});
        const policyFailure = ownerPolicyReadFailureMessage(error, "web_personal_reads");
        if (policyFailure) throw new TRPCError({code:"SERVICE_UNAVAILABLE",message:policyFailure});
        const {status} = (error ?? {}) as CoreCommandError;
        if (status === 403 || status === 404) throw new TRPCError({code:"FORBIDDEN",message:"قراءة المراكز غير متاحة لهذا الحساب."});
        throw new TRPCError({code:"SERVICE_UNAVAILABLE",message:"تعذّر التحقق من قراءة المراكز لهذا الحساب."});
      }
    }),
  }),
  riskPlan: protectedProcedure.input(riskInput).mutation(({ input }) => calculateRiskPlan(input)),
  trader: router({
    portfolio: traderProcedure.query(() => coreOwnedSnapshot()),
    // POST keeps attempt keys out of request URLs; this procedure can only read the command journal.
    userTradeCommandOutcome: ownUserTradeProcedure.input(tradeCommandOutcomeInput.extend({ accountId: z.number().int().positive() })
      .refine(input => (input.action === "partial" || input.action === "entry") === (input.reviewValue !== undefined)))
      .mutation(async ({ ctx, input: { accountId, ...input } }) => {
        ctx.res.setHeader("Cache-Control", "private, no-store");
        if (accountId !== ctx.user.id) throw new TRPCError({ code: "FORBIDDEN", message: TELEGRAM_LAUNCH_REQUIRED });
        try {
          return await coreReadUserTradeCommandOutcome({ actorTelegramId: telegramIdFromWebSession(ctx.user.openId), ...input });
        } catch {
          throw new TRPCError({ code: "INTERNAL_SERVER_ERROR", message: "تعذرت قراءة إيصال الأمر من Core." });
        }
      }),
    closeUserTrade: ownUserTradeProcedure.input(z.object({ publicRef: z.string().trim().min(1).max(80), idempotencyKey: z.string().trim().min(16).max(128) })).mutation(({ ctx, input }) => coreCloseUserTrade({
      actorTelegramId: telegramIdFromWebSession(ctx.user.openId),
      publicRef: input.publicRef,
      idempotencyKey: input.idempotencyKey,
    })),
    partialCloseUserTrade: ownUserTradeProcedure.input(z.object({ publicRef: z.string().trim().min(1).max(80), closePercent: shareLiteral(0).refine(v => v > 0), idempotencyKey: z.string().trim().min(16).max(128) })).mutation(({ ctx, input }) => corePartialCloseUserTrade({
      actorTelegramId: telegramIdFromWebSession(ctx.user.openId),
      publicRef: input.publicRef,
      closePercent: input.closePercent,
      idempotencyKey: input.idempotencyKey,
    })),
    moveUserTradeStopToBreakeven: ownUserTradeProcedure.input(z.object({ publicRef: z.string().trim().min(1).max(80), idempotencyKey: z.string().trim().min(16).max(128) })).mutation(({ ctx, input }) => coreMoveUserTradeStopToBreakeven({
      actorTelegramId: telegramIdFromWebSession(ctx.user.openId),
      publicRef: input.publicRef,
      idempotencyKey: input.idempotencyKey,
    })),
    updatePendingUserTradeEntry: ownUserTradeProcedure.input(z.object({ publicRef: z.string().trim().min(1).max(80), entry: z.number().finite().positive(), idempotencyKey: z.string().trim().min(16).max(128) })).mutation(({ ctx, input }) => coreUpdatePendingUserTradeEntry({
      actorTelegramId: telegramIdFromWebSession(ctx.user.openId), publicRef: input.publicRef, entry: input.entry, idempotencyKey: input.idempotencyKey,
    })),
    cancelPendingUserTrade: ownUserTradeProcedure.input(z.object({ publicRef: z.string().trim().min(1).max(80), idempotencyKey: z.string().trim().min(16).max(128) })).mutation(({ ctx, input }) => coreCancelPendingUserTrade({
      actorTelegramId: telegramIdFromWebSession(ctx.user.openId),
      publicRef: input.publicRef,
      idempotencyKey: input.idempotencyKey,
    })),
  }),
  analyst: router({
    dashboard: analystProcedure.query(({ ctx }) => coreGetAnalystDashboard(telegramIdFromWebSession(ctx.user.openId))),
    assets: analystProcedure.input(z.object({ market: z.enum(["Spot", "Futures"]) })).query(({ input }) => coreGetAnalystAssets(input.market)),
    publicationChannels: analystProcedure.query(({ ctx }) => coreGetAnalystPublicationChannels(telegramIdFromWebSession(ctx.user.openId))),
    recommendationPublication: analystProcedure.input(z.object({ publicRef: z.string().trim().min(1).max(80), includeLinkEvidence: z.boolean().optional(), includePostAudit: z.boolean().optional() })).query(({ ctx, input }) => coreGetAnalystRecommendationPublication(telegramIdFromWebSession(ctx.user.openId), input.publicRef, undefined, undefined, input.includeLinkEvidence, input.includePostAudit)),
    previewRecommendation: analystProcedure.input(analystRecommendationInput).mutation(async ({ ctx, input }) => {
      try {
        return await corePreviewAnalystRecommendation({ ...input, actorTelegramId: telegramIdFromWebSession(ctx.user.openId) });
      } catch (error) {
        if (error instanceof CoreAnalystPreviewRejected) throw new TRPCError({ code: "BAD_REQUEST", message: error.message, cause: error });
        throw error;
      }
    }),
    recommendationAttempt: analystProcedure.input(z.object({ attemptRef: z.string().regex(/^preview-v1-[a-f0-9]{64}$/) })).query(({ ctx, input }) => coreReadRecommendationAttempt(telegramIdFromWebSession(ctx.user.openId), input.attemptRef)),
    confirmRecommendation: analystProcedure.input(analystRecommendationInput.safeExtend({ previewToken: z.string().min(1).max(1024) })).mutation(async ({ ctx, input }) => {
      try {
        return await coreConfirmAnalystRecommendation({ ...input, actorTelegramId: telegramIdFromWebSession(ctx.user.openId) });
      } catch (error) {
        if (error instanceof CoreAnalystConfirmRejected) throw new TRPCError({ code: "BAD_REQUEST", message: error.message, cause: error });
        throw error;
      }
    }),
  }),
  admin: router({
    ownerControls: adminProcedure.query(({ ctx }) => coreListOwnerControls(telegramIdFromWebSession(ctx.user.openId))),
    setOwnerControl: adminProcedure.input(z.object({
      surface: z.string().trim().min(1).max(64),
      state: z.enum(["open", "restricted", "paused"]),
      reason: z.string().trim().max(500).default(""),
    }).strict()).mutation(({ ctx, input }) => coreSetOwnerControl({
      ...input, actorTelegramId: telegramIdFromWebSession(ctx.user.openId),
    })),
    assignAnalyst: adminProcedure.input(z.object({
      targetTelegramId: z.number().int().positive(),
      idempotencyKey: z.uuid(),
    }).strict()).mutation(({ ctx, input }) => coreAssignAnalyst({
      ...input, actorTelegramId: telegramIdFromWebSession(ctx.user.openId),
    })),
    overview: adminProcedure.query(async ({ ctx }) => {
      const { role } = await coreReadWorkspaceRole(telegramIdFromWebSession(ctx.user.openId));
      if (role !== "admin") throw new TRPCError({ code: "FORBIDDEN", message: "Current Core operations authority required." });
      return adminOverview();
    }),
    historicalReviewBatches: adminProcedure.query(async ({ ctx }) => {
      try {
        return await coreListOwnerReviewBatches(telegramIdFromWebSession(ctx.user.openId));
      } catch (error) {
        console.warn("[CapitalGuard Admin] Owner review queue unavailable", error instanceof Error ? error.message : "unknown");
        throw new Error("CAPITALGUARD_OWNER_REVIEW_QUEUE_UNAVAILABLE");
      }
    }),
    operationsFeed: adminProcedure.query(async ({ ctx }) => {
      try {
        return await coreGetOperationsFeed(telegramIdFromWebSession(ctx.user.openId));
      } catch (error) {
        console.warn("[CapitalGuard Admin] Operations feed unavailable", error instanceof Error ? error.message : "unknown");
        throw new Error("CAPITALGUARD_OPERATIONS_FEED_UNAVAILABLE");
      }
    }),
    r5Readiness: adminProcedure.query(async ({ ctx }) => {
      try {
        return await coreGetR5Readiness(telegramIdFromWebSession(ctx.user.openId));
      } catch (error) {
        console.warn("[CapitalGuard Admin] R5 readiness unavailable", error instanceof Error ? error.message : "unknown");
        throw new Error("CAPITALGUARD_R5_READINESS_UNAVAILABLE");
      }
    }),
    historicalTrustQuality: adminProcedure.query(async ({ ctx }) => {
      try {
        return await coreGetHistoricalTrustQuality(telegramIdFromWebSession(ctx.user.openId));
      } catch (error) {
        console.warn("[CapitalGuard Admin] Historical trust quality unavailable", error instanceof Error ? error.message : "unknown");
        throw new Error("CAPITALGUARD_HISTORICAL_TRUST_QUALITY_UNAVAILABLE");
      }
    }),
    historicalTrustReadiness: adminProcedure.query(async ({ ctx }) => {
      try {
        return await coreGetHistoricalTrustReadiness(telegramIdFromWebSession(ctx.user.openId));
      } catch (error) {
        console.warn("[CapitalGuard Admin] Historical trust readiness unavailable", error instanceof Error ? error.message : "unknown");
        throw new Error("CAPITALGUARD_HISTORICAL_TRUST_READINESS_UNAVAILABLE");
      }
    }),
    previewHistoricalBatchReview: adminProcedure.input(z.object({ batchId: z.number().int().positive(), page: z.number().int().nonnegative().default(0) })).query(async ({ ctx, input }) => {
      const batch = await corePreviewHistoricalBatchReview(telegramIdFromWebSession(ctx.user.openId), input.batchId, input.page);
      return { ...batch, contents: batch.contents.map(displayHistoricalReceiptReason) };
    }),
    reviewHistoricalBatch: adminProcedure.input(z.object({ batchId: z.number().int().positive(), approved: z.boolean(), note: z.string().trim().max(1_000).optional(), reviewedSnapshot: z.string().regex(/^[a-f0-9]{64}$/).optional() })).mutation(({ ctx, input }) => coreReviewHistoricalBatch({
      actorTelegramId: telegramIdFromWebSession(ctx.user.openId),
      batchId: input.batchId,
      approved: input.approved,
      reviewedSnapshot: input.reviewedSnapshot,
      note: input.note,
      idempotencyKey: randomUUID(),
    })),
    ingestHistoricalEvidence: adminProcedure.input(z.object({ batchId: z.number().int().positive() })).mutation(({ ctx, input }) => coreIngestHistoricalEvidence({
      actorTelegramId: telegramIdFromWebSession(ctx.user.openId),
      batchId: input.batchId,
      idempotencyKey: randomUUID(),
    })),
    replayHistoricalSignalFromBinance: adminProcedure.input(z.object({ signalId: z.number().int().positive(), start: z.string().datetime(), end: z.string().datetime(), interval: z.enum(["1m", "5m", "15m", "1h"]).default("1m"), limit: z.number().int().min(1).max(1500).default(1500) })).mutation(({ ctx, input }) => coreReplayHistoricalSignalFromBinance({ ...input, actorTelegramId: telegramIdFromWebSession(ctx.user.openId), idempotencyKey: randomUUID() })),
    replayReviewedBatchFromBinance: adminProcedure.input(z.object({ batchId: z.number().int().positive() })).mutation(({ ctx, input }) => coreReplayReviewedBatchFromBinance({ actorTelegramId: telegramIdFromWebSession(ctx.user.openId), batchId: input.batchId, idempotencyKey: randomUUID() })),
  }),
});
