import { PUBLIC_AUDIT_PROFILE_URL } from "../shared/public-audit-link";
import { z } from "zod";
import { TRPCError } from "@trpc/server";
import { protectedProcedure, router } from "./_core/trpc";
import { webResourceLimits, withRpcPermit } from "./_core/resource-limits";
import { coreReadOnlyFetch, ownerRestrictionMessage } from "./core-adapter";

const path = "/api/webapp/historical/channel-audit";
const count = z.number().int().nonnegative();
const id = z.number().int().positive();
const coverage = z.object({ numerator: count, denominator: count });
const auditPhase = z.enum(["QUEUED", "READING", "PROCESSING", "FINISHED", "SOURCE_INCOMPLETE", "INTERRUPTED"]);
const priceSource = z.object({ name: z.string().min(1).nullable(), status: z.string().min(1), as_of: z.string().nullable() });
// Why each non-auditable post could not be audited, split by the stage that
// stopped it. Optional so receipts from an older Core (no stage detail) still
// read. A breakdown that is malformed, internally inconsistent, or whose
// total does not equal the report's non_auditable is dropped alone (the
// report transform below) and the display falls back to the original
// non_auditable_reasons list; it never rejects the whole receipt.
const failureStage = z.enum(["READER", "SOURCE_OR_TERMS", "REPLAY", "BUDGET", "OTHER_OR_UNKNOWN"]);
const budgetEvidence = z.enum(["NO_SEND_PROVEN", "SAVED_RESPONSE", "SENT_NO_SAVED_RESPONSE", "EVIDENCE_INSUFFICIENT"]);
const stageBreakdown = z.object({ count, reasons: z.record(z.string(), count) });
const failureBreakdown = z.object({
  total: count,
  stages: z.object({
    READER: stageBreakdown, SOURCE_OR_TERMS: stageBreakdown, REPLAY: stageBreakdown,
    BUDGET: stageBreakdown.extend({ budget_evidence: z.object({
      NO_SEND_PROVEN: count, SAVED_RESPONSE: count,
      SENT_NO_SAVED_RESPONSE: count, EVIDENCE_INSUFFICIENT: count }) }),
    OTHER_OR_UNKNOWN: stageBreakdown,
  }),
}).refine(b => {
  const stages = Object.values(b.stages);
  return stages.reduce((sum, stage) => sum + stage.count, 0) === b.total
    && stages.every(stage => Object.values(stage.reasons).reduce((sum, n) => sum + n, 0) === stage.count)
    && Object.values(b.stages.BUDGET.budget_evidence).reduce((sum, n) => sum + n, 0) === b.stages.BUDGET.count;
});
const report = z.object({
  observed: count, denominator: count, coverage_denominator: count.optional(), calculated: count.optional(),
  excluded: count, non_auditable: count, fully_replayed: count, pending: count,
  coverage,
  exclusion_reasons: z.record(z.string(), count), non_auditable_reasons: z.record(z.string(), count),
  failure_breakdown: failureBreakdown.optional().catch(undefined),
  sample_outcomes: z.record(z.string(), count).nullable(),
}).transform(r => r.failure_breakdown !== undefined && r.failure_breakdown.total !== r.non_auditable
  ? { ...r, failure_breakdown: undefined } : r)
  .refine(r => r.excluded + r.denominator === r.observed && r.non_auditable + r.fully_replayed + r.pending === r.denominator
  && r.coverage.numerator === r.fully_replayed && r.coverage.denominator === r.denominator
  && (r.coverage_denominator === undefined || r.coverage_denominator === r.denominator)
  && (r.calculated === undefined || r.calculated === r.fully_replayed));
// These optional fields already exist in Core's public audit item. If a saved
// value cannot be read, keep the status/counts and omit that piece of evidence.
const writtenLevel = z.string().regex(/^[0-9]+(?:\.[0-9]+)?$/);
const entryZone = z.object({ first: writtenLevel, middle: writtenLevel, last: writtenLevel });
const marketCoverage = z.object({
  status: z.string().nullable().optional().catch(undefined),
  ratio: z.number().finite().min(0).max(1).nullable().optional().catch(undefined),
  start: z.string().nullable().optional().catch(undefined),
  end: z.string().nullable().optional().catch(undefined),
});
const auditItem = z.object({
  message_id: z.string(), state: z.string(), reason: z.string(),
  classification: z.string().optional(), risk: z.string().optional(),
  audit_detail: z.enum([
    "PUBLIC_TEXT_MISSING", "PUBLISH_TIME_MISSING", "PUBLIC_TEXT_AND_TIME_MISSING", "SOURCE_RECORD_UNUSABLE",
    "READER_NOT_AVAILABLE", "READ_SKIPPED_UNAVAILABLE", "READER_REQUEST_LIMIT", "READ_SKIPPED_REQUEST_LIMIT",
    "READER_OUTPUT_UNUSABLE", "READER_TIMED_OUT", "READER_NOT_COMPLETED", "READER_ATTEMPTS_EXHAUSTED", "READER_NO_STANDALONE_PLAN", "READER_TERMS_NOT_VERIFIED",
    "RESUME_SEND_LIMIT", "OWNER_PAUSED",
  ]).optional().catch(undefined),
  published_at: z.string().nullable().optional(), source_uri: z.string().optional(),
  linked_message_id: z.string().optional(), claim_vs_replay: z.string().optional(),
  claim_unresolved_reason: z.enum(["CLAIM_POST_NOT_USABLE", "ORIGINAL_REPLY_NOT_OBSERVED", "ORIGINAL_NOT_IN_SAMPLE",
    "ORIGINAL_CHRONOLOGY_NOT_PROVEN", "ORIGINAL_LINK_CONFLICT", "ORIGINAL_TERMS_NOT_PROVEN",
    "ORIGINAL_REPLAY_NOT_VERIFIED", "ORIGINAL_REPLAY_OUTSIDE_CLAIM_WINDOW",
    "ORIGINAL_REPLAY_INTRACANDLE_ORDER_NOT_PROVEN", "CLAIM_DUPLICATE_TEXT", "CLAIM_PROFIT_BASIS_NOT_PROVEN"]).optional().catch(undefined),
  claimed_target_index: count.optional(), claim_target_hit_at: z.string().optional(),
  target_count: count.optional(), window_minutes: id.optional(),
  replay_target_hits: z.array(z.object({ index: count, at: z.string() })).optional(),
  replay_activated_at: z.string().optional(),
  price_source: priceSource.nullable().optional(),
  asset: z.string().regex(/^[A-Z0-9]{2,24}$/).optional().catch(undefined),
  side: z.enum(["LONG", "SHORT"]).optional().catch(undefined),
  entry_zone: entryZone.optional().catch(undefined),
  market_coverage: marketCoverage.optional().catch(undefined),
  // Stage that stopped this post; only non-auditable items carry it, and
  // budget evidence only accompanies the BUDGET stage. Absent on older Core.
  failure_stage: failureStage.optional().catch(undefined),
  budget_evidence: budgetEvidence.optional().catch(undefined),
}).refine(item => (item.failure_stage === undefined || item.state === "NON_AUDITABLE")
  && (item.budget_evidence === undefined || item.failure_stage === "BUDGET"));
const publicAudit = z.object({
  id, link: z.string().regex(PUBLIC_AUDIT_PROFILE_URL), kind: z.literal("PUBLIC_CHANNEL_PREVIEW"),
  phase: auditPhase,
  age_seconds: count.optional(), age_warning: z.boolean().optional(),
  failure: z.string().nullable().optional(), pages: count,
  // Limits recorded on the receipt at creation; null = unknown for receipts
  // that predate recording, never substituted with current limits.
  max_pages: id.nullable(), max_posts: id.nullable(),
  read_budget_seconds: id.nullable().optional(),
  // Where the executed limits came from; legacy sources announce the cap.
  scope_limits_source: z.enum(["CONFIRMED", "LEGACY_LINK_ONLY", "LEGACY_UNRECORDED_RESERVATION"])
    .nullable().optional(), observed: count,
  observed_at: z.string().nullable(), scope_start: z.string().nullable(), scope_end: z.string().nullable(),
  limit_reached: z.boolean(), scope_complete: z.boolean(), window_hours: id,
  relative_window_minutes: id.optional(), min_sample: id,
  min_coverage_percent: count.max(100), report, price_sources: z.array(priceSource),
  items: z.array(auditItem).optional(),
  // Measured AI-reading cost from Core; null on receipts that predate the
  // per-post send stamp (unknown, never a fabricated zero).
  ai_cost: z.object({
    posts_sent_to_reader: count, reader_sends: count, measured_posts: count,
    // Core requests to the reader, kept separate from actual provider
    // calls: provider_calls is measured only, null = unknown (one Core
    // request may fan out into several provider attempts).
    core_requests: count.optional(),
    provider_calls: count.nullable().optional(),
    denominator: count, observed: count, max_reader_sends_per_post: id,
  }).nullable().optional(),
}).refine(a => a.report.sample_outcomes === null || (a.scope_complete && a.phase === "FINISHED" && a.report.pending === 0 &&
  a.report.fully_replayed >= a.min_sample && a.report.fully_replayed * 100 >= a.min_coverage_percent * a.report.denominator));
const historyCursor = id.max(2_147_483_647);
const publicHistory = z.object({
  limit: id.max(20), next_before_id: historyCursor.nullable(),
  audits: z.array(z.object({
    id: historyCursor, link: z.string().regex(PUBLIC_AUDIT_PROFILE_URL), phase: auditPhase,
    observed_at: z.string().nullable(), coverage_denominator: count.nullable(), coverage: coverage.nullable(),
    // Null = no report yet; absent on an older Core. Internal consistency
    // only here: a history row carries no non_auditable count to match. A
    // malformed summary drops alone, never the whole history page.
    failure_breakdown: failureBreakdown.nullable().optional().catch(undefined),
  }).refine(a => a.coverage === null ? a.coverage_denominator === null
    : a.coverage.denominator === a.coverage_denominator && a.coverage.numerator <= a.coverage.denominator)).max(20),
});
const forwardAudit = z.object({ kind: z.literal("PROVEN_TELEGRAM_FORWARD"), published_at: z.string(),
  scope_start: z.string().nullable(), scope_end: z.string().nullable(), report, price_sources: z.array(priceSource),
}).refine(a => a.report.observed === 1 && a.report.sample_outcomes === null);
const forwards = z.object({ forwards: z.array(z.object({ id, published_at: z.string() })) });
const scopeKey = z.string().max(200);

export type PublicChannelAudit = z.infer<typeof publicAudit>;
export type AuditFailureBreakdown = z.infer<typeof failureBreakdown>;
export type ForwardChannelAudit = z.infer<typeof forwardAudit>;

export function makeChannelAuditRouter(actorFromSession: (openId: string) => number) {
  async function read(actor: number, address: string, params: Record<string, string> = {}) {
    const query = new URLSearchParams({ actor_telegram_id: String(actor), ...params });
    try {
      return await coreReadOnlyFetch(`${path}${address}?${query}`, { cache: "no-store" });
    } catch (error) {
      // Status, history and forwarded-audit reads declare the owner's
      // Arabic reason exactly like start does; never a generic error.
      const restricted = ownerRestrictionMessage(error);
      if (restricted) throw new TRPCError({ code: "FORBIDDEN", message: restricted });
      throw error;
    }
  }
  return router({
    start: protectedProcedure.input(z.strictObject({ link: z.string().trim().min(1).max(250),
      // The window shown to and confirmed by the user; absent only from an
      // older client, which Core caps at the legacy declared window.
      scopeLimits: z.strictObject({ maxPosts: id, maxPages: id, readBudgetSeconds: id }).optional(),
    })).mutation(({ ctx, input }) =>
      withRpcPermit(ctx.limits ?? webResourceLimits, "intake", ctx.user.openId, ctx.res, async () => {
        try {
          const data = await coreReadOnlyFetch(`${path}/public`, { method: "POST", cache: "no-store",
            headers: { "Content-Type": "application/json" }, body: JSON.stringify({
              actor_telegram_id: actorFromSession(ctx.user.openId), link: input.link,
              ...(input.scopeLimits ? { scope_limits: {
                max_posts: input.scopeLimits.maxPosts, max_pages: input.scopeLimits.maxPages,
                read_budget_seconds: input.scopeLimits.readBudgetSeconds } } : {}),
            }) });
          return z.object({ id }).parse(data);
        } catch (error) {
          const code = (error as { code?: string } | null)?.code;
          const restricted = ownerRestrictionMessage(error);
          if (restricted) throw new TRPCError({ code: "FORBIDDEN", message: restricted });
          const rateRefusals: Record<string, string> = {
            CHANNEL_AUDIT_ACTIVE_LIMIT: "لديك تدقيق جارٍ الآن، والحد المعلن تدقيق واحد جارٍ لكل حساب. انتظر اكتماله قبل بدء آخر؛ لم يُبدأ تدقيق جديد ولم تُستهلك قراءة ذكاء.",
            CHANNEL_AUDIT_CAPACITY_LIMIT: "بلغت التدقيقات الجارية حدّها المعلن الآن (تدقيقان معاً لكل الحسابات). حاول بعد اكتمال أحدها؛ لم يُبدأ تدقيق جديد ولم تُستهلك قراءة ذكاء.",
            CHANNEL_AUDIT_COOLDOWN: "بدأت تدقيقاً قبل أقل من 10 دقائق، وهي مهلة الانتظار المعلنة بين بدايتين. حاول بعد انقضائها؛ لم يُبدأ تدقيق جديد ولم تُستهلك قراءة ذكاء.",
            CHANNEL_AUDIT_DAILY_LIMIT: "بلغت حدّك اليومي المعلن: 6 تدقيقات لكل حساب خلال 24 ساعة. حاول بعد خروج أقدم تدقيق من النافذة؛ لم يُبدأ تدقيق جديد ولم تُستهلك قراءة ذكاء.",
            CHANNEL_AUDIT_BUSY: "هناك تدقيق جارٍ أو بدأ تدقيق مؤخراً. تحقق من آخر نتيجة قبل المحاولة مجدداً.",
          };
          if (code && rateRefusals[code]) {
            const wait = (error as { retryAfterSeconds?: number } | null)?.retryAfterSeconds;
            const waitText = wait ? ` الانتظار المثبت قبل محاولة جديدة: نحو ${wait >= 3600 ? `${Math.ceil(wait / 3600)} ساعة` : `${Math.ceil(wait / 60)} دقيقة`}.` : "";
            throw new TRPCError({ code: "TOO_MANY_REQUESTS", message: rateRefusals[code] + waitText });
          }
          if (code === "CHANNEL_AUDIT_SCOPE_NOT_CONFIRMED") throw new TRPCError({ code: "BAD_REQUEST", message: "تغيّر نطاق عينة التدقيق عمّا عُرض عليك. حدّث الصفحة وأكّد النطاق المعروض قبل البدء." });
          if (code === "CHANNEL_AUDIT_PUBLIC_LINK_REQUIRED") throw new TRPCError({ code: "BAD_REQUEST", message: "ألصق رابط صفحة قناة عامة على Telegram، وليس رابط منشور أو دعوة." });
          throw new TRPCError({ code: "SERVICE_UNAVAILABLE", message: "تعذر تأكيد بدء التدقيق. تحقق من آخر نتيجة محفوظة قبل الإرسال مجدداً." });
        }
      })),
    publicStatus: protectedProcedure.input(z.strictObject({ scopeKey, auditId:id.optional(), compareSaved:z.literal(true).optional(),
      comparisonEvidence:z.literal(true).optional() }).refine(input => (!input.compareSaved && !input.comparisonEvidence)
        || (input.auditId !== undefined && !(input.compareSaved && input.comparisonEvidence))))
      .query(async ({ctx,input}) => {
      const bound = input.compareSaved || input.comparisonEvidence;
      if (bound && input.scopeKey !== ctx.user.openId) throw new TRPCError({code:"FORBIDDEN",message:"تعذّر التحقق من الحساب الذي اختار الإيصالين."});
      if (bound) ctx.res.setHeader("Cache-Control","private, no-store");
      try {
        const data = z.object({ audit: publicAudit.nullable() }).parse(await read(actorFromSession(ctx.user.openId), "/public",
          input.auditId ? { audit_id: String(input.auditId) } : {}));
        if (!bound) return data as typeof data & {authorization?:{scopeKey:string;auditId:number}};
        if (!data.audit || data.audit.id !== input.auditId) {
          throw new TRPCError({code:"NOT_FOUND",message:"لم يُعثر على نتيجة التدقيق المطلوبة لهذا الحساب."});
        }
        const {items,...summary} = data.audit;
        return {audit:input.compareSaved ? summary : {...summary,items},authorization:{scopeKey:ctx.user.openId,auditId:data.audit.id}};
      } catch (error) {
        const restricted = ownerRestrictionMessage(error);
        if (restricted) throw new TRPCError({ code: "FORBIDDEN", message: restricted });
        const upstream = error as { status?: number; code?: string } | null;
        if (input.auditId && upstream?.status === 404 && upstream.code === "CHANNEL_AUDIT_NOT_FOUND") {
          throw new TRPCError({ code: "NOT_FOUND", message: "لم يُعثر على نتيجة التدقيق المطلوبة لهذا الحساب." });
        }
        if (bound && error instanceof TRPCError) throw error;
        if (bound) throw new TRPCError({code:"SERVICE_UNAVAILABLE",message:"تعذّرت إعادة قراءة التدقيقين المحفوظين."});
        throw error;
      }
    }),
    publicHistory: protectedProcedure.input(z.strictObject({ scopeKey, beforeId: historyCursor.optional() })).query(async ({ ctx, input }) =>
      publicHistory.parse(await read(actorFromSession(ctx.user.openId), "/public/history",
        input.beforeId ? { before_id: String(input.beforeId) } : {}))),
    forwardList: protectedProcedure.input(z.strictObject({ scopeKey })).query(async ({ctx}) =>
      forwards.parse(await read(actorFromSession(ctx.user.openId), "/forward"))),
    forwardStatus: protectedProcedure.input(z.strictObject({ scopeKey, receiptId: id })).query(async ({ctx, input}) =>
      z.object({ forward: forwardAudit }).parse(await read(actorFromSession(ctx.user.openId), "/forward", { receipt_id: String(input.receiptId) }))),
  });
}
