import { closedResultScopes, closedResultEvidenceVersion, personalClosedScope, type ClosedResultScope } from "../shared/closed-results";
import { historicalIntakeCopy as historicalCopy } from "@shared/arabic-user-copy.generated";
import { z } from "zod";
import { tradeCommandOutcomeSchema, type TradeCommandAction, type TradeCommandOutcome } from "../shared/trade-command-outcome";
import { recommendationChartMarketSchema, type RecommendationChartPlan } from "../shared/recommendation-chart";
import { CoreAnalystConfirmRejected } from "./analyst-confirm-rejection";
import { CoreAnalystPreviewRejected } from "./analyst-preview-rejection";
import type { HistoricalCorrectionEntry, HistoricalManualCard } from "@shared/web-intake";
import { INTAKE_JSON_BYTES } from "./_core/resource-limits";
const HEALTH_TIMEOUT_MS = 10_000;
const CORE_REQUEST_TIMEOUT_MS = 15_000;

type CoreConfig = { baseUrl: string; apiKey: string };
export type CoreHealth = { status: "ok"; baseUrl: string };
export type CoreTraderReadModel = {
  ok: true;
  schema_version: string;
  as_of: string;
  user: { telegram_id: number; role: string };
  portfolio: {
    open_position_count: number;
    positions: Array<{
      id: number;
      public_ref?: string | null;
      display_ref?: string | null;
      asset: string;
      side: string;
      market: string;
      entry: number;
      stop_loss: number;
      open_size_percent?: number;
      live_price: number | null;
      live_price_as_of?: string | null;
      live_price_source?: string | null;
      pnl_live_pct: number;
      status: string;
      source_type: string;
      targets: Array<{ price: number; percent: number; hit: boolean }>;
      protection?: { mode: string; active: boolean; trailing_value: number | null; break_even_after_profit_pct: number | null };
      created_at: string | null;
    }>;
  };
  performance: Record<string, unknown>;
  funnel: Record<string, unknown>;
};
export type CoreOwnerReviewBatch = {
  id: number;
  ref: string;
  status: string;
  source_kind: string;
  total_records: number;
  accepted_records: number;
  rejected_records: number;
  created_at: string | null;
  owner_review: { approved?: boolean; note?: string; reviewed_at?: string } | null;
  replay_ready: boolean;
  replay_signal_count: number;
  replay_block_reason: "HISTORICAL_REPLAY_NOT_READY" | null;
};
export type CoreOperationsEvent = { id: string; category: "PUBLICATION" | "LIFECYCLE" | "AUDIT"; code: string; severity: "info" | "warning" | "critical"; record_ref: string | null; occurred_at: string };
export type CoreOperationsFeed = { events: CoreOperationsEvent[]; summary: { critical: number; warning: number; total: number } };
export type CoreTraderRecommendation = {
  id: number;
  entity_type: "USER_TRADE";
  public_ref: string | null;
  display_ref: string | null;
  asset: string;
  side: string;
  market: string;
  entry: number;
  stop_loss: number;
  open_size_percent: number;
  targets: unknown[];
  status: string;
  source_type: string;
  source: { entity_type: "RECOMMENDATION"; public_ref: string | null; analyst_id: number | null } | null;
  created_at: string | null;
  activated_at: string | null;
  closed_at: string | null;
  timeline: Array<{ event_type: string; event_timestamp: string }>;
  chart?: RecommendationChartPlan;
  recorded_result?: CoreRecordedTradeResult;
  protection?: { mode: string; active: boolean; trailing_value: number | null; break_even_after_profit_pct: number | null };
};
export type CoreHistoricalRecord = { public_ref: string; asset: string | null; side: string | null; status: string; trust_tier: string; eligible_for_ranking: boolean; decision_timestamp: string | null };
export type AnalystMarket = "Spot" | "Futures";
export type AnalystIdentity = { code: string; name: string; bio: string | null };
export type AnalystScope = { market: AnalystMarket; days: number | null; created_from_utc: string; created_through_utc: string; audience: "AUTHORIZED_PUBLISHED" | "OWN_AUTHORIZED"; method: string; unit: "PRICE_RETURN_PCT"; outside_scope: string[] };
export type DossierRecommendation = { ref: string | null; proof_link: boolean; asset: string; side: string; state: string; lifecycle_bucket: string; created_at: string; closed_at: string | null; remaining_pct: string | null; result_pct: string | null; basis: string | null; unavailable_reason: string | null };
export type AnalystScopedReport = { analyst: AnalystIdentity; scope: AnalystScope; received: number; denominator: number; wins: number; losses: number; breakeven: number; win_rate_pct: number | null; basis_mix: Record<string, number>; denominator_exclusions: Record<string, number>; recommendations?: DossierRecommendation[] };
export type CoreR5Readiness = { status: "HOLD"; reasons: string[]; commercial_enabled: false; copy_trading_enabled: false; execution_controls: { auto_trade_enabled: boolean; trade_live_enabled: boolean }; observation: { started_at: string | null; required_hours: number; elapsed_hours: number; remaining_hours: number; complete: boolean }; snapshot: { outbox_backlog: number; owner_review_backlog: number; replay_backlog: number }; as_of: string };
export type CoreHistoricalTrustQuality = { status: "HOLD" | "EVIDENCE_READY"; quality: { analyst_id: number | null; channel_id: number | null; total_signals: number; verified_signals: number; rank_eligible_signals: number; excluded_signals: number; unfilled_signals: number; verified_replay_events: number; market_evidence_artifacts: number; replay_coverage_percent: number; reviewed_attributions: number; pending_attributions: number; confidence_weighted_sample: number }; commercial_enabled: false };
export type CoreHistoricalTrustReadiness = { status: "HOLD" | "READY_FOR_OWNER_RELEASE"; reasons: string[]; public_ranking_enabled: false; commercial_enabled: false; snapshot: { sample_size: number; replay_coverage_percent: number; reviewed_attributions: number; pending_attributions: number } };
export type CoreHistoricalBinanceReplayInput = { actorTelegramId: number; signalId: number; start: string; end: string; interval: "1m" | "5m" | "15m" | "1h"; limit: number; idempotencyKey: string };
export type CoreHistoricalBinanceReplayConfirmation = { ok: true; signal_id: number; event_count: number; replayed: boolean; commercial_enabled: false };
export type CoreHistoricalBatchBinanceReplayInput = { actorTelegramId: number; batchId: number; idempotencyKey: string };
export type CoreHistoricalBatchBinanceReplayConfirmation = { ok: true; batch_id: number; signal_ids: number[]; event_count: number; window: string; replayed: boolean; commercial_enabled: false };
export type CoreCommandError = Error & { code?: string; status?: number; detailMessage?: string; detailSurface?: string; retryAfterSeconds?: number };

// Owner-restriction refusals from Core carry a declared Arabic reason
// (detail.message). Every Web path that can hit one -- start, status,
// history, forwards, comparison, historical intake, personal reads --
// must surface that reason, never a generic failure. Returns the
// message to show, or null when the error is not an owner restriction.
export const OWNER_RESTRICTION_CODES = [
  "SURFACE_RESTRICTED_BY_OWNER", "WEB_PERSONAL_READS_PAUSED",
  "OWNER_CONTROL_UNAVAILABLE", "OWNER_CONTROL_SCHEMA_INCOMPATIBLE",
] as const;
export function ownerRestrictionMessage(error: unknown): string | null {
  const { code, detailMessage } = (error ?? {}) as CoreCommandError;
  if (!code || !(OWNER_RESTRICTION_CODES as readonly string[]).includes(code)) return null;
  return detailMessage?.trim() ? detailMessage : "هذا السطح مقيد حالياً بقرار المالك.";
}

// Only these two codes are an actual owner restriction decision for a
// surface. The OWNER_CONTROL_* codes mean the persisted policy could not
// be read at all: a read failure, never an owner decision, and showing
// them as a restriction would invent a decision Core never made.
export const OWNER_DECISION_CODES = [
  "SURFACE_RESTRICTED_BY_OWNER", "WEB_PERSONAL_READS_PAUSED",
] as const;
export const OWNER_POLICY_READ_FAILURE_CODES = [
  "OWNER_CONTROL_UNAVAILABLE", "OWNER_CONTROL_SCHEMA_INCOMPATIBLE",
] as const;

// The declared Arabic reason when Core refused this surface by an owner
// decision, else null. A restriction envelope for a different surface is
// not this read's restriction and its reason is never shown here.
export function ownerDecisionMessage(error: unknown, surface: string): string | null {
  const { code, detailMessage, detailSurface } = (error ?? {}) as CoreCommandError;
  if (!code || !(OWNER_DECISION_CODES as readonly string[]).includes(code)) return null;
  if (detailSurface && detailSurface !== surface) return null;
  // SURFACE_RESTRICTED_BY_OWNER is surface-generic: without the surface
  // it cannot be proven to be this read's restriction, so fail closed.
  // WEB_PERSONAL_READS_PAUSED names its surface in the code itself.
  if (code === "SURFACE_RESTRICTED_BY_OWNER" && !detailSurface) return null;
  return detailMessage?.trim() ? detailMessage : "هذا السطح مقيد حالياً بقرار المالك.";
}

// The declared Arabic reason when the owner policy itself could not be
// read for this surface, else null. Callers must present this as a read
// failure, not as an owner restriction decision.
export function ownerPolicyReadFailureMessage(error: unknown, surface: string): string | null {
  const { code, detailMessage, detailSurface } = (error ?? {}) as CoreCommandError;
  if (!code || !(OWNER_POLICY_READ_FAILURE_CODES as readonly string[]).includes(code)) return null;
  if (detailSurface && detailSurface !== surface) return null;
  return detailMessage?.trim() ? detailMessage
    : "تعذرت قراءة سياسة قيود المالك الآن؛ لم يُفترض فتح أو تقييد. أعد المحاولة.";
}
export type CoreHistoricalIntakeItem = {
  itemKey?: string;
  rawText?: string | null;
  sourceChatId?: number;
  sourceMessageId?: number;
  sourceMessageRevision?: number;
  sourceMessageTimestamp?: string;
  sourceReplyToMessageId?: number;
  sourceUri?: string;
  sourceOriginType?: string;
  relatedItemKey?: string;
  media?: Record<string, unknown>;
};
export type CoreHistoricalIntakeBatch = {
  id: number;
  ref: string;
  status: string;
  source_kind: string;
  total_records: number;
  accepted_records: number;
  rejected_records: number;
  processed_count: number;
  changed_count: number;
  result_status: "CHANGED" | "PARTIAL_CHANGE" | "NO_CHANGE" | string;
  created_at: string | null;
  metadata: Record<string, unknown>;
  items: Array<{
    id: number;
    order: number | null;
    item_key: string | null;
    status: string;
    semantic_status: string;
    parse_status: string | null;
    source_verification: string;
    source_chat_id: number | null;
    source_message_id: number | null;
    source_timestamp: string | null;
    raw_text: string | null;
    content_hash: string;
    missing_fields: string[];
    conflicting_fields: string[];
    canonical: Record<string, unknown>;
    manual_card?: HistoricalManualCard | null;
    correction_history?: HistoricalCorrectionEntry[];
    correction_history_partial?: boolean;
    rejection_reason: string | null;
    metadata: Record<string, unknown>;
  }>;
};
export type CoreHistoricalIntakeResponse = { ok: true; batch: CoreHistoricalIntakeBatch };
export type CoreHistoricalIntakeListResponse = { ok: true; batches: CoreHistoricalIntakeBatch[] };
export type CoreHistoricalCorrectionFields = { asset?: string; side?: "LONG" | "SHORT"; market?: string; order_type?: string; entry?: string | number; stop_loss?: string | number; targets?: Array<{ price: string | number; percentage?: string | number }> };
export type CoreHistoricalIntakeReportResponse = { ok: true; report: { batch_id: number; batch_ref: string; status: string; source_kind: string; counts: Record<string, number | string>; readiness: Record<string, boolean>; signals: Array<Record<string, unknown>>; next_action: string } };
export type CoreEntryPlanInput = { mode: "zone"; price: string; priceTo: string } | { mode: "weighted"; rows: Array<{ price: string; share: string | null }> };
export type CoreAnalystRecommendationInput = { entryPlan?: CoreEntryPlanInput; actorTelegramId: number; asset: string; side: "LONG" | "SHORT"; market: string; orderType: "LIMIT" | "MARKET" | "STOP_MARKET"; entry: number; stopLoss: number; stopLossExact?: string; targetsRaw: string; notes?: string; leverage?: string; validUntil?: string; channelIds: number[]; reviewedMarketEntry?: string; marketSlippagePct?: string };
export type CoreAnalystRecommendationPreview = { chart?: RecommendationChartPlan; schema_version: number; mode: "PREVIEW"; preview_expires_at?: string; initial_lifecycle_status?: "PENDING" | "ACTIVE"; market_entry_band?: { min: string; max: string }; market_review_expires_at?: string; market_slippage_pct?: string; market_review_observed_at?: string; worst_case_reward_risk_ratio?: string; preview_token: string; attempt_ref: string; asset: string; side: "LONG" | "SHORT"; market: string; order_type: "LIMIT" | "MARKET" | "STOP_MARKET"; entry: string; entry_plan_terms?: { legs: Array<{ price: string; price_to: string | null; weight: string | null }> } | null; stop_loss: string; targets: Array<{ price: string; close_percent: number }>; live_price: string | null; leverage_x: number | null; valid_until?: string | null; notes: string; publication: { state: "NOT_QUEUED"; eligible_channel_count: number; channels: Array<{ id: number; title: string }> } };
export type CoreAnalystRecommendationConfirmation = { ok: true; entity_type: "RECOMMENDATION"; public_ref: string; publication: { state: "SAVED" | "QUEUED"; queued_delivery_count: number }; market_confirmation?: {reviewed_entry: string; venue_price: string; delta_from_reviewed_entry: string; venue_observed_at: string}; replayed: boolean };
export type CoreAnalystPublicationChannel = { id: number; title: string; username: string | null };
export type CoreAnalystPublicationStatus = {
  schema_version: string;
  public_ref: string;
  publication: {
    state: "SAVED" | "QUEUED" | "PUBLISHING" | "DELIVERED" | "RETRYING" | "FAILED";
    delivery_count: number;
    delivered_count: number;
    retrying_count: number;
    failed_count: number;
    link_evidence?: {
      matched: Array<{ channel_id: string; message_id: string }>;
      conflicting_channel_ids: string[];
      post_audit?: { edited: Array<{ channel_id: string; message_id: string }>; complete: boolean };
    };
    channels: Array<{ channel_id: number; channel_title: string; state: "QUEUED" | "PUBLISHING" | "DELIVERED" | "RETRYING" | "FAILED"; attempts: number; next_attempt_at: string | null; sent_at: string | null; failure_code: "RETRY_SCHEDULED" | "DELIVERY_FAILED" | null }>;
  };
};
export type CoreAnalystAsset = { symbol: string; venue: string; provider_symbol: string; market: string };
export type CoreUserTradeCloseInput = { actorTelegramId: number; publicRef: string; idempotencyKey: string };
export type CoreUserTradeCloseConfirmation = { ok: true; entity_type: "USER_TRADE"; public_ref: string; status: string; close_price: number; replayed: boolean };
export type CoreUserTradeCancelConfirmation = { ok: true; entity_type: "USER_TRADE"; public_ref: string; status: "CANCELLED"; close_price: null; pnl_percentage: null; replayed: boolean };
export type CoreUserTradePartialCloseInput = CoreUserTradeCloseInput & { closePercent: number };
export type CoreUserTradePartialCloseConfirmation = { ok: true; entity_type: "USER_TRADE"; public_ref: string; status: "ACTIVATED"; closed_percent: number; remaining_open_size_percent: number; partial_close_price: number; replayed: boolean };
export type CoreUserTradeBreakevenConfirmation = { ok: true; entity_type: "USER_TRADE"; public_ref: string; status: "ACTIVATED"; stop_loss: number; replayed: boolean };
export type CorePendingUserTradeEntryInput = CoreUserTradeCloseInput & { entry: number };
export type CorePendingUserTradeEntryConfirmation = { ok: true; entity_type: "USER_TRADE"; public_ref: string; status: "WATCHLIST" | "PENDING_ACTIVATION"; entry: number; replayed: boolean };

export function getCoreConfig(env = process.env): CoreConfig {
  const rawUrl = env.CAPITALGUARD_CORE_BASE_URL?.trim();
  const apiKey = env.CAPITALGUARD_CORE_API_KEY?.trim();
  if (!rawUrl || !apiKey) throw new Error("CAPITALGUARD_CORE_NOT_CONFIGURED");
  const url = new URL(rawUrl);
  if (url.protocol !== "https:") throw new Error("CAPITALGUARD_CORE_URL_MUST_USE_HTTPS");
  return { baseUrl: url.toString().replace(/\/$/, ""), apiKey };
}

function getRequestTimeoutMs(env = process.env): number {
  const configured = Number(env.CAPITALGUARD_CORE_TIMEOUT_MS);
  return Number.isFinite(configured) && configured >= 100 && configured <= 30_000 ? configured : CORE_REQUEST_TIMEOUT_MS;
}

export async function probeCoreHealth(fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreHealth> {
  const config = getCoreConfig(env);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), HEALTH_TIMEOUT_MS);
  try {
    const response = await fetchImpl(`${config.baseUrl}/health`, {
      headers: { Authorization: `Bearer ${config.apiKey}`, Accept: "application/json" },
      signal: controller.signal,
    });
    if (!response.ok) throw new Error(`CAPITALGUARD_CORE_HEALTH_${response.status}`);
    const payload = await response.json() as { status?: string };
    if (payload.status !== "ok") throw new Error("CAPITALGUARD_CORE_UNHEALTHY");
    return { status: "ok", baseUrl: config.baseUrl };
  } catch (error) {
    if (controller.signal.aborted) throw new Error("CAPITALGUARD_CORE_HEALTH_TIMEOUT");
    if (error instanceof Error && error.message.startsWith("CAPITALGUARD_CORE_")) throw error;
    throw new Error("CAPITALGUARD_CORE_HEALTH_UNAVAILABLE");
  } finally {
    clearTimeout(timer);
  }
}

export async function coreReadOnlyFetch(path: string, init: RequestInit = {}, fetchImpl: typeof fetch = fetch, env = process.env) {
  const config = getCoreConfig(env);
  if (!path.startsWith("/api/")) throw new Error("CAPITALGUARD_CORE_READ_PATH_REQUIRED");
  const controller = new AbortController();
  const callerSignal = init.signal;
  let callerRequestedAbort = Boolean(callerSignal?.aborted);
  const forwardCallerAbort = () => {
    callerRequestedAbort = true;
    controller.abort();
  };
  if (callerSignal?.aborted) controller.abort();
  else callerSignal?.addEventListener("abort", forwardCallerAbort, { once: true });
  const timer = setTimeout(() => controller.abort(), getRequestTimeoutMs(env));
  try {
    const response = await fetchImpl(`${config.baseUrl}${path}`, {
      ...init,
      signal: controller.signal,
      headers: { ...init.headers, Authorization: `Bearer ${config.apiKey}`, Accept: "application/json" },
    });
    if (!response.ok) {
      let errorCode: string | undefined;
      let detailMessage: string | undefined;
      let detailSurface: string | undefined;
      try {
        const errorPayload = await response.clone().json() as { detail?: unknown; code?: unknown };
        const detail = errorPayload.detail;
        if (detail && typeof detail === "object" && typeof (detail as { code?: unknown }).code === "string") {
          errorCode = (detail as { code: string }).code;
          // Declared Arabic reason (e.g. an owner restriction) travels
          // with the code so the UI shows it instead of a generic error.
          const message = (detail as { message?: unknown }).message;
          if (typeof message === "string" && message.trim() && message.length <= 600) detailMessage = message;
          // The surface the refusal belongs to, so a restriction decided
          // for another surface is never shown as this read's restriction.
          const surface = (detail as { surface?: unknown }).surface;
          if (typeof surface === "string" && surface.trim() && surface.length <= 80) detailSurface = surface;
        } else if (typeof errorPayload.code === "string") {
          errorCode = errorPayload.code;
        } else if (typeof detail === "string") {
          errorCode = detail;
        }
      } catch {
        // Preserve the stable HTTP error when Core has no JSON detail.
      }
      const error = new Error(`CAPITALGUARD_CORE_API_${response.status}${errorCode ? `:${errorCode}` : ""}`) as CoreCommandError;
      error.code = errorCode;
      error.status = response.status;
      error.detailMessage = detailMessage;
      error.detailSurface = detailSurface;
      const retryAfter = Number(response.headers.get("Retry-After"));
      if (Number.isFinite(retryAfter) && retryAfter > 0) error.retryAfterSeconds = Math.ceil(retryAfter);
      throw error;
    }
    return await response.json() as unknown; // Keep the deadline active through the body read.
  } catch (error) {
    if (controller.signal.aborted) {
      if (callerRequestedAbort) throw new Error("CAPITALGUARD_CORE_CANCELLED");
      throw new Error("CAPITALGUARD_CORE_TIMEOUT");
    }
    if (error instanceof Error && error.message.startsWith("CAPITALGUARD_CORE_API_")) throw error;
    throw new Error("CAPITALGUARD_CORE_UNAVAILABLE");
  } finally {
    clearTimeout(timer);
    callerSignal?.removeEventListener("abort", forwardCallerAbort);
  }
}

function query(path: string, params: Record<string, string>) {
  const search = new URLSearchParams(params);
  return `${path}?${search.toString()}`;
}

export async function coreGetPrice(symbol: string, fetchImpl: typeof fetch = fetch, env = process.env, market?: "Spot" | "Futures") {
  return coreReadOnlyFetch(query("/api/webapp/price", market ? { symbol, market, quote_scope: "venue" } : { symbol }), {}, fetchImpl, env);
}

export async function coreGetSignal(recId: number, actorTelegramId: number, fetchImpl: typeof fetch = fetch, env = process.env) {
  if (!Number.isSafeInteger(actorTelegramId) || actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  return coreReadOnlyFetch(query(`/api/webapp/signal/${recId}`, { actor_telegram_id: String(actorTelegramId) }), { cache: "no-store" }, fetchImpl, env);
}

export async function coreGetTraderReadModel(telegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreTraderReadModel> {
  if (!Number.isSafeInteger(telegramId) || telegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const payload = await coreReadOnlyFetch(`/api/webapp/read-models/trader/${telegramId}`, {cache:"no-store"}, fetchImpl, env);
  if (!payload || typeof payload !== "object" || (payload as { ok?: unknown }).ok !== true) {
    throw new Error("CAPITALGUARD_CORE_READ_MODEL_INVALID");
  }
  return payload as CoreTraderReadModel;
}

async function coreCommandResponse(path: string, payload: Record<string, unknown>, fetchImpl: typeof fetch = fetch, env = process.env, maxBodyBytes?: number) {
  const body = JSON.stringify(payload);
  if (maxBodyBytes !== undefined && Buffer.byteLength(body) > maxBodyBytes) {
    throw new Error(historicalCopy.submit.size);
  }
  return coreReadOnlyFetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body,
  }, fetchImpl, env);
}

function requireCoreCommandSuccess(result: unknown) {
  const code = result && typeof result === "object" ? (result as { error?: { code?: string } }).error?.code : undefined;
  if (code === "MARKET_REVIEW_CHANGED" || code === "MARKET_PREVIEW_ALREADY_USED") throw new Error(code);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true) throw new Error("CAPITALGUARD_CORE_COMMAND_INVALID");
  return result as Record<string, unknown>;
}

async function coreCommand(path: string, payload: Record<string, unknown>, fetchImpl: typeof fetch = fetch, env = process.env, maxBodyBytes?: number) {
  return requireCoreCommandSuccess(await coreCommandResponse(path, payload, fetchImpl, env, maxBodyBytes));
}

function previewRejection(result: unknown): CoreAnalystPreviewRejected["reason"] | undefined {
  if (!result || typeof result !== "object") return;
  const envelope = result as { ok?: unknown; error?: { code?: unknown; message?: unknown } };
  if (envelope.ok !== false) return;
  if (envelope.error?.code === "INVALID_TARGETS") return "INVALID_TARGETS";
  if (envelope.error?.code === "UNSUPPORTED_VENUE_SYMBOL" || envelope.error?.code === "VENUE_SYMBOL_CATALOG_UNAVAILABLE") return envelope.error.code;
  if (envelope.error?.code !== "VALIDATION_ERROR") return;
  // Core's preview route only returns a public validation envelope here. Translate
  // known static reasons; never expose free-form upstream text to the client.
  // The wrong-side LIMIT text embeds the live price, so it can never exact-match
  // the table below; match its fixed prefix, as the Telegram bot does, and name
  // the violated rule instead of collapsing to the generic validation refusal.
  if (typeof envelope.error.message === "string" &&
      envelope.error.message.startsWith("سعر الدخول لأمر LIMIT في الجهة الخاطئة من السعر الحالي")) {
    return "LIMIT_ENTRY_WRONG_SIDE";
  }
  switch (envelope.error.message) {
    case "سعر الدخول لأمر STOP_MARKET في الجهة الخاطئة من السعر الحالي، وسيُفعَّل فوراً. استخدم MARKET.":
      return "STOP_ENTRY_ALREADY_REACHED";
    case "Signed entry must be strictly inside the approved MARKET band.":
      return "MARKET_PREVIEW_OUTSIDE_BAND";
    case "A fresh venue-timed price is required. Refresh the form price.":
    case "لا يوجد سعر سوق موثّق وحديث. حدّث السعر ثم اطلب معاينة.":
      return "MARKET_PREVIEW_QUOTE_STALE";
    case "An approved MARKET entry band is required.":
    case "invalid MARKET entry band":
    case "The MARKET entry band must be strictly between the stop and first target.":
    case "نطاق الانزلاق يتجاوز الوقف أو أقرب هدف. عدّل الانزلاق أو مستويات الأسعار.":
      return "MARKET_PREVIEW_INVALID_BAND";
    default:
      return "VALIDATION_ERROR";
  }
}

function analystRecommendationPayload(input: CoreAnalystRecommendationInput) {
  if (!Number.isSafeInteger(input.actorTelegramId) || input.actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  return { actor_telegram_id: input.actorTelegramId, asset: input.asset, side: input.side, market: input.market, order_type: input.orderType, entry: input.entry, stop_loss: input.stopLossExact ?? input.stopLoss, targets_raw: input.targetsRaw, notes: input.notes, ...(input.leverage ? { leverage: input.leverage } : {}), ...(input.validUntil ? { valid_until: input.validUntil } : {}), channel_ids: input.channelIds, ...(input.marketSlippagePct !== undefined ? { market_slippage_pct: input.marketSlippagePct } : {}), ...(input.reviewedMarketEntry ? { reviewed_market_entry: input.reviewedMarketEntry } : {}), ...(input.entryPlan ? { entry_plan: input.entryPlan.mode === "zone" ? { mode: "zone", price: input.entryPlan.price, price_to: input.entryPlan.priceTo } : { mode: "weighted", rows: input.entryPlan.rows } } : {}) };
}

export async function corePreviewAnalystRecommendation(input: CoreAnalystRecommendationInput, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreAnalystRecommendationPreview> {
  const envelope = await coreCommandResponse("/api/webapp/recommendations/preview", analystRecommendationPayload(input), fetchImpl, env);
  const rejection = previewRejection(envelope);
  if (rejection) throw new CoreAnalystPreviewRejected(rejection);
  const result = requireCoreCommandSuccess(envelope);
  const preview = result.preview;
  if (!preview || typeof preview !== "object" || (preview as { mode?: unknown }).mode !== "PREVIEW") throw new Error("CAPITALGUARD_CORE_ANALYST_PREVIEW_INVALID");
  if (typeof result.preview_token !== "string" || !result.preview_token) throw new Error("CAPITALGUARD_CORE_ANALYST_PREVIEW_INVALID");
  if (typeof result.attempt_ref !== "string" || !/^preview-v1-[a-f0-9]{64}$/.test(result.attempt_ref)) throw new Error("CAPITALGUARD_CORE_ANALYST_PREVIEW_INVALID");
  return { ...preview, preview_token: result.preview_token, attempt_ref: result.attempt_ref } as CoreAnalystRecommendationPreview;
}

export async function coreGetAnalystPublicationChannels(actorTelegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreAnalystPublicationChannel[]> {
  if (!Number.isSafeInteger(actorTelegramId) || actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const result = await coreReadOnlyFetch(query("/api/webapp/recommendations/channels", { actor_telegram_id: String(actorTelegramId) }), {}, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || !Array.isArray((result as { items?: unknown }).items)) throw new Error("CAPITALGUARD_CORE_ANALYST_CHANNELS_INVALID");
  return (result as { items: CoreAnalystPublicationChannel[] }).items;
}

export async function coreGetAnalystRecommendationPublication(actorTelegramId: number, publicRef: string, fetchImpl: typeof fetch = fetch, env = process.env, includeLinkEvidence = false, includePostAudit = false): Promise<CoreAnalystPublicationStatus> {
  if (!Number.isSafeInteger(actorTelegramId) || actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const normalizedRef = publicRef.trim();
  if (!normalizedRef || normalizedRef.length > 80) throw new Error("CAPITALGUARD_PUBLIC_REF_REQUIRED");
  const result = await coreReadOnlyFetch(query(`/api/webapp/recommendations/${encodeURIComponent(normalizedRef)}/publication`, { actor_telegram_id: String(actorTelegramId), ...(includeLinkEvidence ? {include_link_evidence:"true"} : {}), ...(includePostAudit ? {include_post_audit:"true"} : {}) }), {}, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || (result as { public_ref?: unknown }).public_ref !== normalizedRef || !(result as { publication?: unknown }).publication) {
    throw new Error("CAPITALGUARD_CORE_ANALYST_PUBLICATION_INVALID");
  }
  return result as CoreAnalystPublicationStatus;
}

export async function coreGetAnalystAssets(market: "Spot" | "Futures", fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreAnalystAsset[]> {
  const result = await coreReadOnlyFetch(query("/api/webapp/recommendations/assets", { market }), {}, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || !Array.isArray((result as { items?: unknown }).items)) throw new Error("CAPITALGUARD_CORE_ANALYST_ASSETS_INVALID");
  return (result as { items: CoreAnalystAsset[] }).items;
}

export type CoreRecommendationAttempt = { state: "IN_PROGRESS" | "NOT_RECORDED" } | { state: "SAVED"; confirmation: CoreAnalystRecommendationConfirmation };
export async function coreReadRecommendationAttempt(actorTelegramId: number, attemptRef: string, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreRecommendationAttempt> {
  const result = await coreCommand("/api/webapp/recommendations/attempt", { actor_telegram_id: actorTelegramId, attempt_ref: attemptRef }, fetchImpl, env);
  if (result.state !== "IN_PROGRESS" && result.state !== "NOT_RECORDED" && !(result.state === "SAVED" && result.confirmation)) throw new Error("CAPITALGUARD_CORE_ATTEMPT_UNAVAILABLE");
  return result as CoreRecommendationAttempt;
}

export async function coreConfirmAnalystRecommendation(input: CoreAnalystRecommendationInput & { previewToken: string }, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreAnalystRecommendationConfirmation> {
  const envelope = await coreCommandResponse("/api/webapp/recommendations/confirm", { ...analystRecommendationPayload(input), preview_token: input.previewToken }, fetchImpl, env);
  // An in-progress attempt or an unrecognized failure is not a definitive refusal.
  const rejection = CoreAnalystConfirmRejected.fromResponse(envelope);
  if (rejection) throw rejection;
  const result = requireCoreCommandSuccess(envelope);
  if (result.entity_type !== "RECOMMENDATION" || typeof result.public_ref !== "string" || !result.publication) throw new Error("CAPITALGUARD_CORE_ANALYST_CONFIRM_INVALID");
  return result as unknown as CoreAnalystRecommendationConfirmation;
}

export async function coreListOwnerReviewBatches(actorTelegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreOwnerReviewBatch[]> {
  if (!Number.isSafeInteger(actorTelegramId) || actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const result = await coreReadOnlyFetch(query("/api/webapp/owner/review-batches", { actor_telegram_id: String(actorTelegramId) }), {}, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || !Array.isArray((result as { batches?: unknown }).batches)) {
    throw new Error("CAPITALGUARD_CORE_OWNER_BATCHES_INVALID");
  }
  return (result as { batches: CoreOwnerReviewBatch[] }).batches;
}

export type CoreOwnerControl = { key: string; label: string; state: "open" | "restricted" | "paused";
  toggleable: boolean; restricted_roles: string[]; reason: string };
const ownerControlShape = (v: unknown): v is CoreOwnerControl => !!v && typeof v === "object"
  && typeof (v as CoreOwnerControl).key === "string" && typeof (v as CoreOwnerControl).label === "string"
  && ["open", "restricted", "paused"].includes((v as CoreOwnerControl).state)
  && typeof (v as CoreOwnerControl).toggleable === "boolean" && typeof (v as CoreOwnerControl).reason === "string";
export async function coreListOwnerControls(actorTelegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreOwnerControl[]> {
  const result = await coreReadOnlyFetch(query("/api/webapp/admin/owner-controls", { actor_telegram_id: String(actorTelegramId) }), {}, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true
    || !Array.isArray((result as { controls?: unknown }).controls)
    || !(result as { controls: unknown[] }).controls.every(ownerControlShape)) throw new Error("CAPITALGUARD_CORE_OWNER_CONTROLS_INVALID");
  return (result as { controls: CoreOwnerControl[] }).controls;
}
export async function coreSetOwnerControl(input: { actorTelegramId: number; surface: string; state: "open" | "restricted" | "paused"; reason: string }, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreOwnerControl> {
  const result = await coreReadOnlyFetch("/api/webapp/admin/owner-controls", { method: "POST", cache: "no-store",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify({
      actor_telegram_id: input.actorTelegramId, surface: input.surface, state: input.state, reason: input.reason }) }, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true
    || !ownerControlShape((result as { control?: unknown }).control)) throw new Error("CAPITALGUARD_CORE_OWNER_CONTROL_INVALID");
  return (result as { control: CoreOwnerControl }).control;
}

export async function coreGetOperationsFeed(actorTelegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreOperationsFeed> {
  if (!Number.isSafeInteger(actorTelegramId) || actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const result = await coreReadOnlyFetch(query("/api/webapp/owner/operations-feed", { actor_telegram_id: String(actorTelegramId) }), {}, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || !Array.isArray((result as { events?: unknown }).events)) throw new Error("CAPITALGUARD_CORE_OPERATIONS_FEED_INVALID");
  return result as CoreOperationsFeed;
}

export async function coreGetTraderRecommendations(telegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<{ schema_version: string; as_of: string; items: CoreTraderRecommendation[] }> {
  if (!Number.isSafeInteger(telegramId) || telegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const result = await coreReadOnlyFetch(`/api/webapp/read-models/trader/${telegramId}/recommendations`, {}, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || typeof (result as { schema_version?: unknown }).schema_version !== "string" || !Array.isArray((result as { items?: unknown }).items)) throw new Error("CAPITALGUARD_CORE_RECOMMENDATIONS_INVALID");
  return result as { schema_version: string; as_of: string; items: CoreTraderRecommendation[] };
}

const alertPublicRef = z.string().min(1).max(40).refine(ref => ref.trim() === ref && !/[\u0000-\u001f\u007f]/.test(ref))
  .refine(ref => { try { encodeURIComponent(ref); return true; } catch { return false; } });
const alertInstant = z.iso.datetime({ offset: true });
const personalAlertsSchema = z.object({
  ok: z.literal(true), schema_version: z.literal("personal-alerts.2"), as_of: alertInstant,
  timezone: z.literal("Asia/Aden"), timezone_label_ar: z.string().min(1).max(160),
  coverage: z.object({ scope: z.literal("ACCOUNT_PRIVATE_NOTICES"), limit: z.literal(100),
    order: z.literal("CREATED_DESC_STABLE"), read_receipt_available: z.literal(true) }),
  items: z.array(z.object({
    alert_id: z.int().positive(),
    recommendation_ref: alertPublicRef.nullable(), detail_ref: alertPublicRef.nullable(),
    record_layer: z.enum(["follower", "trader", "analyst"]).nullable(),
    asset: z.string().max(80).nullable(), side: z.enum(["LONG", "SHORT"]).nullable(),
    kind: z.enum(["target", "final_target", "stop", "trailing_stop", "close", "activation",
      "cancellation", "partial", "edit", "analyst_edit", "publish_receipt", "delivery_alarm",
      "post_edit", "post_absence", "reminder", "notice"]),
    alert_type: z.string().min(1).max(120), title: z.string().min(1).max(500),
    detail: z.string().max(2000).nullable(),
    share: z.string().max(24).nullable(), remaining: z.string().max(24).nullable(),
    result_pct: z.string().max(24).nullable(),
    delivery_state: z.enum(["PENDING", "PROCESSING", "SENT", "RETRY", "FAILED"]).nullable(),
    delivery_state_label: z.string().min(1).max(120).nullable(),
    failed: z.boolean(), failure_step_ar: z.string().max(500).nullable(),
    created_at: alertInstant.nullable(), sent_at: alertInstant.nullable(),
    read_at: alertInstant.nullable(),
  }).refine(item => (item.delivery_state === null) === (item.delivery_state_label === null)
    && item.failed === (item.delivery_state === "FAILED")
    && (item.recommendation_ref !== null || (item.detail_ref === null && item.record_layer === null))
    && (item.recommendation_ref === null || item.record_layer !== null))).max(100),
});
export type CorePersonalAlerts = z.infer<typeof personalAlertsSchema>;

export async function coreGetPersonalAlerts(telegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CorePersonalAlerts> {
  if (!Number.isSafeInteger(telegramId) || telegramId <= 0) throw new Error("CAPITALGUARD_TMA_SESSION_REQUIRED");
  const actor = String(telegramId);
  const result = await coreReadOnlyFetch(`/api/webapp/read-models/trader/${actor}/alerts`, {
    headers: { "X-CapitalGuard-Alert-Actor": actor },
  }, fetchImpl, env);
  return personalAlertsSchema.parse(result);
}

export async function coreMarkPersonalAlertRead(telegramId: number, alertId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<{ alert_id: number; read_at: string }> {
  if (!Number.isSafeInteger(telegramId) || telegramId <= 0 || !Number.isSafeInteger(alertId) || alertId <= 0)
    throw new Error("CAPITALGUARD_TMA_SESSION_REQUIRED");
  const actor = String(telegramId);
  const result = await coreReadOnlyFetch(`/api/webapp/read-models/trader/${actor}/alerts/${alertId}/read`, {
    method: "POST", cache: "no-store", headers: { "X-CapitalGuard-Alert-Actor": actor },
  }, fetchImpl, env) as { ok?: unknown; alert_id?: unknown; read_at?: unknown };
  if (!result || result.ok !== true || result.alert_id !== alertId || typeof result.read_at !== "string")
    throw new Error("CAPITALGUARD_CORE_ALERT_READ_INVALID");
  return { alert_id: alertId, read_at: result.read_at };
}

// Outputs E layered recommendation record. The layer is checked in this
// read response (the returned layer must be the requested one and must be
// listed available) and again in the Web UI — never a hidden button alone.
export const recordLayers = ["follower", "trader", "analyst", "admin"] as const;
export type RecordLayer = typeof recordLayers[number];
const recordTarget = z.object({ n: z.int().positive(), label: z.string().max(12),
  price: z.string().max(40).nullable(), share: z.string().max(24).nullable() });
const recordResult = z.object({ value_pct: z.string().max(24).nullable(),
  basis_ar: z.string().min(1).max(300), remaining: z.string().max(24).nullable(),
  costs_label_ar: z.string().min(1).max(200) }).nullable();
const recommendationRecordSchema = z.object({
  ok: z.literal(true), schema_version: z.literal("recommendation-record.1"),
  timezone: z.literal("Asia/Aden"), timezone_label_ar: z.string().min(1).max(160),
  layer: z.enum(recordLayers), layer_label_ar: z.string().min(1).max(120),
  layers_available: z.array(z.object({ id: z.enum(recordLayers),
    label_ar: z.string().min(1).max(120) })).min(1).max(4),
  record: z.record(z.string(), z.unknown()),
  as_of: alertInstant,
});
export type CoreRecommendationRecord = z.infer<typeof recommendationRecordSchema> & {
  record: Record<string, unknown> & {
    asset?: string; side?: string; market?: string; leverage?: string | null;
    status_label?: string; order_type?: string; entry?: string | null;
    // D36: the whole written entry plan (weighted legs with shares and
    // the completion average, or both zone edges); null for a single
    // entry, whose scalar entry above is the complete face.
    entry_plan?: { kind: "weighted" | "zone" | "unavailable"; label_ar: string;
      legs: Array<{ n: number; label: string; price: string | null;
        price_to: string | null; share: string | null }>;
      average_entry: string | null; planned_share: string | null;
      unfunded_share: string | null } | null;
    stop_loss?: string | null; targets?: z.infer<typeof recordTarget>[];
    final_target_note_ar?: string | null;
    remaining?: string | null; result?: z.infer<typeof recordResult>;
    margin_risk?: { label: string; value_pct: string | null } | null;
    analyst_name?: string | null; channel_title?: string | null;
    channel_username?: string | null; published_at?: string | null;
    activated_at?: string | null; closed_at?: string | null; exit_price?: string | null;
    events?: Array<{ label_ar: string; at: string | null; price: string | null;
      share: string | null; return_pct: string | null; is_edit: boolean;
      mode_label_ar?: string | null; recorded_at?: string | null;
      event_at?: string | null; event_time_basis_ar?: string | null;
      before_after?: Array<{ field_ar: string; before: unknown; after: unknown }> }>;
    deleted_channel_notices?: Array<{ text: string; at: string | null }>;
    channels?: Array<{ channel_title: string; delivery_label_ar: string;
      sent_at: string | null; failed: boolean }>;
    alarms?: Array<{ text: string; at: string | null }>;
    notes?: string | null;
    correction_tools_ar?: string;
    management_tools_ar?: string;
    deliveries?: Array<{ operation_label_ar: string; delivery_label_ar: string;
      attempts: number; created_at: string | null; sent_at: string | null; text: string | null }>;
    costs_label_ar?: string;
  };
};

export async function coreGetRecommendationRecord(ref: string, layer: RecordLayer,
    actorTelegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreRecommendationRecord> {
  if (!alertPublicRef.safeParse(ref).success) throw new Error("CAPITALGUARD_RECORD_REF_INVALID");
  // No anonymous record read: the matched identity always travels, and
  // Core verifies publication-channel membership for the follower layer.
  if (!Number.isSafeInteger(actorTelegramId) || actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_SESSION_REQUIRED");
  const params: Record<string, string> = { layer, actor_telegram_id: String(actorTelegramId) };
  const result = recommendationRecordSchema.parse(await coreReadOnlyFetch(
    query(`/api/webapp/record/${encodeURIComponent(ref)}`, params), { cache: "no-store" }, fetchImpl, env));
  if (result.layer !== layer || !result.layers_available.some(item => item.id === layer))
    throw new Error("CAPITALGUARD_CORE_RECORD_LAYER_MISMATCH");
  return result as CoreRecommendationRecord;
}

const analystWorkspaceSchema = z.object({
  ok: z.literal(true), schema_version: z.literal("analyst-workspace.1"),
  timezone: z.literal("Asia/Aden"), timezone_label_ar: z.string().min(1).max(160),
  as_of: alertInstant,
  drafts: z.array(z.object({
    draft_id: z.int().positive(), state_label_ar: z.string().min(1).max(300),
    asset: z.string().max(80).nullable(), side: z.string().max(16).nullable(),
    market: z.string().max(64).nullable(), entry: z.string().max(40).nullable(),
    stop_loss: z.string().max(40).nullable(), targets: z.array(recordTarget).max(20),
    created_at: alertInstant.nullable(),
  })).max(10),
  publications: z.array(z.object({
    public_ref: alertPublicRef.nullable(), asset: z.string().min(1).max(80),
    side: z.string().max(16), market: z.string().max(64), leverage: z.string().max(16).nullable(),
    status_label: z.string().min(1).max(120), entry: z.string().max(40).nullable(),
    stop_loss: z.string().max(40).nullable(), targets: z.array(recordTarget).max(20),
    remaining: z.string().max(24).nullable(), published_at: alertInstant.nullable(),
    latest_events: z.array(z.object({ label_ar: z.string().min(1).max(200),
      at: alertInstant.nullable(), recorded_at: alertInstant.nullable().optional(),
      event_at: alertInstant.nullable().optional(),
      event_time_basis_ar: z.string().max(120).nullable().optional() })).max(5),
    costs_label_ar: z.string().min(1).max(200),
  })).max(50),
});
export type CoreAnalystWorkspace = z.infer<typeof analystWorkspaceSchema>;

export async function coreGetAnalystWorkspace(telegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreAnalystWorkspace> {
  if (!Number.isSafeInteger(telegramId) || telegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const result = await coreReadOnlyFetch(`/api/webapp/read-models/analyst/${telegramId}/workspace`,
    { cache: "no-store" }, fetchImpl, env);
  return analystWorkspaceSchema.parse(result);
}

const recordedReturnValue = z.string().max(80).regex(/^-?\d+(?:\.\d+)?$/);
const storedResultFields = z.object({
  value: recordedReturnValue.nullable(), basis: z.string().max(80).nullable(),
  coverage: z.enum(["NO_RESULT", "WEIGHTED_COMPLETE", "EXITS_INCOMPLETE", "LAST_EXIT_ONLY", "UNCONFIRMED"]),
  reason: z.string().max(80).nullable(),
});
const archiveRowSchema = storedResultFields.extend({
  public_ref: alertPublicRef.nullable(), detail_ref: alertPublicRef.nullable(),
  asset: z.string().min(1).max(80), market: z.string().max(64).nullable(), closed_at: alertInstant.nullable(),
}).refine(row => (row.value === null) === (row.coverage === "NO_RESULT") && (row.detail_ref === null || row.detail_ref === row.public_ref));
const exactExitShare = recordedReturnValue.refine(value => Number(value) > 0 && Number(value) < 100);
const recordedTradeResultSchema = z.object({
  closed: storedResultFields.refine(row => (row.value === null) === (row.coverage === "NO_RESULT") &&
    (row.coverage !== "WEIGHTED_COMPLETE" || row.basis === "WEIGHTED_EXITS")).nullable().catch(null),
  partial_exit: z.object({share_pct: exactExitShare, value: recordedReturnValue, time: alertInstant}).nullable().catch(null),
  target_exits: z.array(z.object({target_number: z.int().min(1).max(99), share_pct: exactExitShare, time: alertInstant})).max(99)
    .refine(rows => new Set(rows.map(row => row.target_number)).size === rows.length).catch([]),
});
export type CoreRecordedTradeResult = z.infer<typeof recordedTradeResultSchema>;
const archiveScopeSchema = z.object({
  scope: z.enum(closedResultScopes), unit: z.literal("PRICE_RETURN_PCT"),
  closed_count: z.int().min(0).max(40), has_more: z.boolean(), denominator: z.int().min(0).max(40),
  basis_mix: z.record(z.string().max(80), z.int().min(0).max(40)), items: z.array(archiveRowSchema).max(40),
}).refine(report => report.closed_count === report.items.length && report.denominator <= report.closed_count &&
  (report.scope === "PERSONAL_CLOSED_TRADES" || report.items.every(row => row.detail_ref === null)));
const closedArchiveSchema = z.object({
  ok: z.literal(true), schema_version: z.literal("closed-results-archive.1"), as_of: alertInstant,
  evidence_version: z.literal(closedResultEvidenceVersion).optional(),
  coverage: z.object({ order: z.literal("CLOSED_DESC_UNTIMED_LAST"), limit_per_scope: z.literal(40) }),
  reports: z.array(archiveScopeSchema).min(1).max(2),
}).refine(read => read.reports[0]?.scope === "PERSONAL_CLOSED_TRADES" &&
  (read.reports.length === 1 || read.reports[1]?.scope === "OWN_ANALYST_CLOSED_RECOMMENDATIONS"));
export type CoreClosedResults = z.infer<typeof closedArchiveSchema>;

export async function coreGetClosedResultsArchive(telegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreClosedResults> {
  if (!Number.isSafeInteger(telegramId) || telegramId <= 0) throw new Error("CAPITALGUARD_TMA_SESSION_REQUIRED");
  const actor = String(telegramId);
  const result = await coreReadOnlyFetch(`/api/webapp/read-models/trader/${actor}/closed-results`, {
    headers: { "X-CapitalGuard-Archive-Actor": actor }, cache: "no-store",
  }, fetchImpl, env);
  return closedArchiveSchema.parse(result);
}

export const closedResultEvidenceInput = z.strictObject({
  accountId: z.int().positive(), scope: z.enum(closedResultScopes), ref: alertPublicRef,
});
const closedResultEvidenceSchema = z.strictObject({
  ok: z.literal(true), schema_version: z.literal(closedResultEvidenceVersion), as_of: alertInstant,
  scope: z.enum(closedResultScopes), row: archiveRowSchema, has_more_events: z.boolean(),
  events: z.array(z.strictObject({event_type: z.string().max(40).regex(/^[A-Z0-9_]+$/), event_timestamp: alertInstant.nullable()})).max(40),
});
export type CoreClosedResultEvidence = z.infer<typeof closedResultEvidenceSchema>;

export async function coreGetClosedResultEvidence(telegramId: number, scope: ClosedResultScope, ref: string,
  fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreClosedResultEvidence> {
  if (!Number.isSafeInteger(telegramId) || telegramId <= 0) throw new Error("CAPITALGUARD_TMA_SESSION_REQUIRED");
  const actor = String(telegramId);
  const result = closedResultEvidenceSchema.parse(await coreReadOnlyFetch(
    query(`/api/webapp/read-models/trader/${actor}/closed-results`, {scope, ref}), {
      headers: { "X-CapitalGuard-Archive-Actor": actor }, cache: "no-store",
    }, fetchImpl, env));
  if (result.scope !== scope || result.row.public_ref !== ref || result.row.detail_ref !== (scope === personalClosedScope ? ref : null)) {
    throw new Error("CAPITALGUARD_CLOSED_RESULT_EVIDENCE_MISMATCH");
  }
  return result;
}

function recommendationDetailPath(telegramId: number, publicRef: string) {
  if (!Number.isSafeInteger(telegramId) || telegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const normalizedRef = publicRef.trim();
  if (!normalizedRef || normalizedRef.length > 80) throw new Error("CAPITALGUARD_PUBLIC_REF_REQUIRED");
  return `/api/webapp/read-models/trader/${telegramId}/recommendations/${encodeURIComponent(normalizedRef)}`;
}

export async function coreGetRecommendationChartMarket(asset: string, market: "Spot" | "Futures", fetchImpl: typeof fetch = fetch, env = process.env) {
  const path = query("/api/webapp/recommendation-chart/market", { asset, market });
  const result = recommendationChartMarketSchema.safeParse(await coreReadOnlyFetch(path, { cache: "no-store", redirect: "error" }, fetchImpl, env));
  if (!result.success || result.data.asset !== asset || result.data.market !== market) {
    throw new Error("CAPITALGUARD_CORE_RECOMMENDATION_CHART_INVALID");
  }
  return result.data;
}

export async function coreGetTraderRecommendationDetail(telegramId: number, publicRef: string, fetchImpl: typeof fetch = fetch, env = process.env): Promise<{ schema_version: string; as_of: string; item: CoreTraderRecommendation }> {
  const result = await coreReadOnlyFetch(recommendationDetailPath(telegramId, publicRef), {}, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || typeof (result as { schema_version?: unknown }).schema_version !== "string" || !(result as { item?: unknown }).item) throw new Error("CAPITALGUARD_CORE_RECOMMENDATION_DETAIL_INVALID");
  const detail = result as { schema_version: string; as_of: string; item: CoreTraderRecommendation };
  const {recorded_result, ...item} = detail.item;
  const outcome = recordedTradeResultSchema.safeParse(recorded_result);
  return {...detail, item: outcome.success && item.entity_type === "USER_TRADE" && item.public_ref === publicRef.trim()
    ? {...item, recorded_result: outcome.data} : item};
}

export async function coreGetTraderRecommendationPaperProof(telegramId: number, publicRef: string, fetchImpl: typeof fetch = fetch, env = process.env) {
  const ref = publicRef.trim();
  if (!/^REC-[0-9A-F]{26}$/.test(ref)) throw new Error("CAPITALGUARD_PAPER_PUBLIC_REF_REQUIRED");
  const result = await coreReadOnlyFetch(query(recommendationDetailPath(telegramId, ref), { paper_proof: "true" }), { cache: "no-store", redirect: "error" }, fetchImpl, env);
  if (!result || typeof result !== "object") throw new Error("CAPITALGUARD_CORE_PAPER_PROOF_INVALID");
  const { ok, schema_version, public_ref, status, open_size_percent, paper_proof, events, committed_lifecycle } = result as Record<string, unknown>;
  if (ok !== true || schema_version !== "paper-event-proof.1" || public_ref !== ref || typeof status !== "string"
      || typeof open_size_percent !== "string" || !paper_proof || typeof paper_proof !== "object"
      || Array.isArray(paper_proof) || typeof (paper_proof as { stage?: unknown }).stage !== "string" || !Array.isArray(events)) {
    throw new Error("CAPITALGUARD_CORE_PAPER_PROOF_INVALID");
  }
  // Core owns the allowlisted evidence projection and checks analyst/record ownership.
  // Accept the earlier Core shape during independent Core/Web rollouts; only expose the two safe fields.
  const lifecycle = committed_lifecycle as { latest_event?: unknown; event_count?: unknown } | null | undefined;
  const lifecycleFields = lifecycle && (lifecycle.latest_event === null || (typeof lifecycle.latest_event === "string" && /^(CREATED_PENDING|ACTIVATED|PARTIAL|FINAL_CLOSE|TP[1-9][0-9]?_HIT)$/.test(lifecycle.latest_event)))
    && lifecycle.event_count === events.length
    ? { committed_lifecycle: { latest_event: lifecycle.latest_event, event_count: lifecycle.event_count } }
    : {};
  return { ok, schema_version, public_ref, status, open_size_percent, paper_proof, events, ...lifecycleFields };
}

export async function coreReadUserTradeCommandOutcome(
  input: CoreUserTradeCloseInput & { action: TradeCommandAction; reviewValue?: number }, fetchImpl: typeof fetch = fetch, env = process.env,
): Promise<TradeCommandOutcome> {
  if (!Number.isSafeInteger(input.actorTelegramId) || input.actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const raw = await coreCommandResponse(`/api/webapp/read-models/trader/${input.actorTelegramId}/trade-command-outcome`, {
    actor_telegram_id: input.actorTelegramId, public_ref: input.publicRef, action: input.action, idempotency_key: input.idempotencyKey,
    ...(input.reviewValue === undefined ? {} : { review_value: input.reviewValue }),
  }, fetchImpl, env);
  const parsed = tradeCommandOutcomeSchema.safeParse(raw);
  if (!parsed.success || parsed.data.action !== input.action) throw new Error("CAPITALGUARD_CORE_USER_TRADE_OUTCOME_INVALID");
  return parsed.data;
}

export async function coreCloseUserTrade(input: CoreUserTradeCloseInput, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreUserTradeCloseConfirmation> {
  if (!Number.isSafeInteger(input.actorTelegramId) || input.actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const publicRef = input.publicRef.trim();
  const idempotencyKey = input.idempotencyKey.trim();
  if (!publicRef || publicRef.length > 80) throw new Error("CAPITALGUARD_PUBLIC_REF_REQUIRED");
  if (idempotencyKey.length < 16 || idempotencyKey.length > 128) throw new Error("CAPITALGUARD_IDEMPOTENCY_KEY_INVALID");
  const path = `/api/webapp/read-models/trader/${input.actorTelegramId}/recommendations/${encodeURIComponent(publicRef)}/commands/close`;
  const result = await coreCommand(path, { actor_telegram_id: input.actorTelegramId, idempotency_key: idempotencyKey }, fetchImpl, env);
  if (result.entity_type !== "USER_TRADE" || result.public_ref !== publicRef || typeof result.close_price !== "number") {
    throw new Error("CAPITALGUARD_CORE_USER_TRADE_CLOSE_INVALID");
  }
  return result as unknown as CoreUserTradeCloseConfirmation;
}

export async function coreCancelPendingUserTrade(input: CoreUserTradeCloseInput, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreUserTradeCancelConfirmation> {
  if (!Number.isSafeInteger(input.actorTelegramId) || input.actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const publicRef = input.publicRef.trim();
  const idempotencyKey = input.idempotencyKey.trim();
  if (!publicRef || publicRef.length > 80) throw new Error("CAPITALGUARD_PUBLIC_REF_REQUIRED");
  if (idempotencyKey.length < 16 || idempotencyKey.length > 128) throw new Error("CAPITALGUARD_IDEMPOTENCY_KEY_INVALID");
  const path = `/api/webapp/read-models/trader/${input.actorTelegramId}/recommendations/${encodeURIComponent(publicRef)}/commands/cancel`;
  const result = await coreCommand(path, { actor_telegram_id: input.actorTelegramId, idempotency_key: idempotencyKey }, fetchImpl, env);
  if (result.entity_type !== "USER_TRADE" || result.public_ref !== publicRef || result.status !== "CANCELLED" || result.close_price !== null || result.pnl_percentage !== null) {
    throw new Error("CAPITALGUARD_CORE_USER_TRADE_CANCEL_INVALID");
  }
  return result as unknown as CoreUserTradeCancelConfirmation;
}

export async function corePartialCloseUserTrade(input: CoreUserTradePartialCloseInput, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreUserTradePartialCloseConfirmation> {
  if (!Number.isSafeInteger(input.actorTelegramId) || input.actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const publicRef = input.publicRef.trim();
  const idempotencyKey = input.idempotencyKey.trim();
  if (!publicRef || publicRef.length > 80) throw new Error("CAPITALGUARD_PUBLIC_REF_REQUIRED");
  if (idempotencyKey.length < 16 || idempotencyKey.length > 128) throw new Error("CAPITALGUARD_IDEMPOTENCY_KEY_INVALID");
  if (!Number.isFinite(input.closePercent) || input.closePercent <= 0 || input.closePercent > 100) throw new Error("CAPITALGUARD_PARTIAL_CLOSE_PERCENT_INVALID");
  const path = `/api/webapp/read-models/trader/${input.actorTelegramId}/recommendations/${encodeURIComponent(publicRef)}/commands/partial-close`;
  const result = await coreCommand(path, { actor_telegram_id: input.actorTelegramId, close_percent: input.closePercent, idempotency_key: idempotencyKey }, fetchImpl, env);
  if (result.entity_type !== "USER_TRADE" || result.public_ref !== publicRef || result.status !== "ACTIVATED" || typeof result.closed_percent !== "number" || typeof result.remaining_open_size_percent !== "number" || typeof result.partial_close_price !== "number") {
    throw new Error("CAPITALGUARD_CORE_USER_TRADE_PARTIAL_CLOSE_INVALID");
  }
  return result as unknown as CoreUserTradePartialCloseConfirmation;
}

export async function coreMoveUserTradeStopToBreakeven(input: CoreUserTradeCloseInput, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreUserTradeBreakevenConfirmation> {
  if (!Number.isSafeInteger(input.actorTelegramId) || input.actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const publicRef = input.publicRef.trim();
  const idempotencyKey = input.idempotencyKey.trim();
  if (!publicRef || publicRef.length > 80) throw new Error("CAPITALGUARD_PUBLIC_REF_REQUIRED");
  if (idempotencyKey.length < 16 || idempotencyKey.length > 128) throw new Error("CAPITALGUARD_IDEMPOTENCY_KEY_INVALID");
  const path = `/api/webapp/read-models/trader/${input.actorTelegramId}/recommendations/${encodeURIComponent(publicRef)}/commands/move-stop-to-breakeven`;
  const result = await coreCommand(path, { actor_telegram_id: input.actorTelegramId, idempotency_key: idempotencyKey }, fetchImpl, env);
  if (result.entity_type !== "USER_TRADE" || result.public_ref !== publicRef || result.status !== "ACTIVATED" || typeof result.stop_loss !== "number") {
    throw new Error("CAPITALGUARD_CORE_USER_TRADE_BREAKEVEN_INVALID");
  }
  return result as unknown as CoreUserTradeBreakevenConfirmation;
}

export async function coreUpdatePendingUserTradeEntry(input: CorePendingUserTradeEntryInput, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CorePendingUserTradeEntryConfirmation> {
  if (!Number.isSafeInteger(input.actorTelegramId) || input.actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const publicRef = input.publicRef.trim(); const idempotencyKey = input.idempotencyKey.trim();
  if (!publicRef || publicRef.length > 80) throw new Error("CAPITALGUARD_PUBLIC_REF_REQUIRED");
  if (idempotencyKey.length < 16 || idempotencyKey.length > 128) throw new Error("CAPITALGUARD_IDEMPOTENCY_KEY_INVALID");
  if (!Number.isFinite(input.entry) || input.entry <= 0) throw new Error("CAPITALGUARD_PENDING_ENTRY_INVALID");
  const path = `/api/webapp/read-models/trader/${input.actorTelegramId}/recommendations/${encodeURIComponent(publicRef)}/commands/update-entry`;
  const result = await coreCommand(path, { actor_telegram_id: input.actorTelegramId, entry: input.entry, idempotency_key: idempotencyKey }, fetchImpl, env);
  if (result.entity_type !== "USER_TRADE" || result.public_ref !== publicRef || (result.status !== "WATCHLIST" && result.status !== "PENDING_ACTIVATION") || typeof result.entry !== "number") throw new Error("CAPITALGUARD_CORE_PENDING_ENTRY_INVALID");
  return result as unknown as CorePendingUserTradeEntryConfirmation;
}

export const HISTORICAL_INTAKE_KEY_REQUIRED = historicalCopy.submit.key;

export async function coreCreateHistoricalIntake(input: { actorTelegramId: number; sourceKind: "TELEGRAM_EXPORT" | "MANUAL_ADMIN_IMPORT"; inputMode: "PASTE" | "UPLOAD" | "TELEGRAM_EXPORT"; items: CoreHistoricalIntakeItem[]; isPartial: boolean; batchLabel?: string; idempotencyKey: string }, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreHistoricalIntakeResponse> {
  if (!Number.isSafeInteger(input.actorTelegramId) || input.actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  if (!Array.isArray(input.items) || input.items.length < 1 || input.items.length > 5000) throw new Error("CAPITALGUARD_HISTORICAL_ITEMS_INVALID");
  if (typeof input.idempotencyKey !== "string" || !/^[a-zA-Z0-9._:-]{16,128}$/.test(input.idempotencyKey) || /\s/.test(input.idempotencyKey)) {
    throw new Error(HISTORICAL_INTAKE_KEY_REQUIRED);
  }
  const items = input.items.map(item => ({
    item_key: item.itemKey,
    raw_text: item.rawText,
    source_chat_id: item.sourceChatId,
    source_message_id: item.sourceMessageId,
    source_message_revision: item.sourceMessageRevision ?? 0,
    source_message_timestamp: item.sourceMessageTimestamp,
    source_reply_to_message_id: item.sourceReplyToMessageId,
    source_uri: item.sourceUri,
    source_origin_type: item.sourceOriginType,
    related_item_key: item.relatedItemKey,
    media: item.media,
  }));
  const result = await coreCommand("/api/webapp/historical/intake", {
    actor_telegram_id: input.actorTelegramId,
    source_kind: input.sourceKind,
    input_mode: input.inputMode,
    items,
    is_partial: input.isPartial,
    batch_label: input.batchLabel,
    idempotency_key: input.idempotencyKey,
  }, fetchImpl, env, INTAKE_JSON_BYTES);
  if (!result.batch || typeof result.batch !== "object" || !Array.isArray((result.batch as { items?: unknown }).items)) throw new Error("CAPITALGUARD_HISTORICAL_INTAKE_INVALID");
  return result as unknown as CoreHistoricalIntakeResponse;
}

export async function coreReadHistoricalIntakeOutcome(actorTelegramId: number, operationKey: string, fetchImpl: typeof fetch = fetch, env = process.env): Promise<{ state: "NOT_VISIBLE" } | { state: "SAVED"; batchId: number; batchRef: string }> {
  const raw = await coreReadOnlyFetch("/api/webapp/historical/intake/outcome", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ actor_telegram_id: actorTelegramId, operation_key: operationKey }),
  }, fetchImpl, env) as { ok?: boolean; state?: string; batch_id?: number; batch_ref?: string };
  if (raw?.ok && raw.state === "NOT_VISIBLE") return { state: "NOT_VISIBLE" };
  if (raw?.ok && raw.state === "SAVED" && typeof raw.batch_id === "number" && Number.isSafeInteger(raw.batch_id) && raw.batch_id > 0 && typeof raw.batch_ref === "string") {
    return { state: "SAVED", batchId: raw.batch_id, batchRef: raw.batch_ref };
  }
  throw new Error("CAPITALGUARD_HISTORICAL_INTAKE_OUTCOME_INVALID");
}

export async function coreListHistoricalIntake(actorTelegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreHistoricalIntakeListResponse> {
  if (!Number.isSafeInteger(actorTelegramId) || actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const result = await coreReadOnlyFetch(query("/api/webapp/historical/intake", { actor_telegram_id: String(actorTelegramId), limit: "25" }), {}, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || !Array.isArray((result as { batches?: unknown }).batches)) throw new Error("CAPITALGUARD_HISTORICAL_INTAKE_LIST_INVALID");
  return result as CoreHistoricalIntakeListResponse;
}

export async function coreGetHistoricalIntakeReport(batchId: number, actorTelegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreHistoricalIntakeReportResponse> {
  if (!Number.isSafeInteger(batchId) || batchId <= 0 || !Number.isSafeInteger(actorTelegramId) || actorTelegramId <= 0) throw new Error("CAPITALGUARD_HISTORICAL_INTAKE_INPUT_INVALID");
  const result = await coreReadOnlyFetch(query(`/api/webapp/historical/intake/${batchId}/report`, { actor_telegram_id: String(actorTelegramId) }), {}, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || !(result as { report?: unknown }).report) throw new Error("CAPITALGUARD_HISTORICAL_REPORT_INVALID");
  return result as CoreHistoricalIntakeReportResponse;
}

export async function coreCorrectHistoricalItem(input: { actorTelegramId: number; batchId: number; itemId: number; fields: CoreHistoricalCorrectionFields; idempotencyKey: string; note?: string }, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreHistoricalIntakeResponse> {
  if (!Number.isSafeInteger(input.actorTelegramId) || input.actorTelegramId <= 0 || !Number.isSafeInteger(input.batchId) || input.batchId <= 0 || !Number.isSafeInteger(input.itemId) || input.itemId <= 0) throw new Error("CAPITALGUARD_HISTORICAL_CORRECTION_INPUT_INVALID");
  const key = input.idempotencyKey.trim();
  if (key.length < 16 || key.length > 128) throw new Error("CAPITALGUARD_HISTORICAL_CORRECTION_IDEMPOTENCY_INVALID");
  const result = await coreCommand(`/api/webapp/historical/intake/${input.batchId}/items/${input.itemId}/correction`, {
    actor_telegram_id: input.actorTelegramId,
    item_id: input.itemId,
    fields: input.fields,
    note: input.note,
    idempotency_key: key,
  }, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || !(result as { batch?: unknown }).batch) throw new Error("CAPITALGUARD_HISTORICAL_CORRECTION_INVALID");
  return result as unknown as CoreHistoricalIntakeResponse;
}

export async function coreGetHistoricalIntake(batchId: number, actorTelegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreHistoricalIntakeResponse> {
  if (!Number.isSafeInteger(batchId) || batchId <= 0 || !Number.isSafeInteger(actorTelegramId) || actorTelegramId <= 0) throw new Error("CAPITALGUARD_HISTORICAL_INTAKE_INPUT_INVALID");
  const result = await coreReadOnlyFetch(query(`/api/webapp/historical/intake/${batchId}`, { actor_telegram_id: String(actorTelegramId) }), {}, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || !(result as { batch?: unknown }).batch) throw new Error("CAPITALGUARD_HISTORICAL_INTAKE_INVALID");
  return result as CoreHistoricalIntakeResponse;
}

export async function coreGetTraderHistorical(telegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<{ as_of: string; items: CoreHistoricalRecord[]; channel_audit_enabled?: boolean; channel_audit_restriction_reason?: string | null }> {
  if (!Number.isSafeInteger(telegramId) || telegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const result = await coreReadOnlyFetch(`/api/webapp/read-models/trader/${telegramId}/historical`, { cache: "no-store" }, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || !Array.isArray((result as { items?: unknown }).items)) throw new Error("CAPITALGUARD_CORE_HISTORICAL_INVALID");
  return result as { as_of: string; items: CoreHistoricalRecord[]; channel_audit_enabled?: boolean; channel_audit_restriction_reason?: string | null };
}

export type CoreSignalDiscoveryItem = { proof_market?: AnalystMarket; public_ref: string | null; analyst_code: string | null; analyst_name: string | null; asset: string; side: string; status: string; pnl_pct: number | null; created_at: string | null; closed_at: string | null };

export type CorePrivateLedgerSummary = {
  ok: true;
  schema: "capitalguard_private_ledger_v1";
  as_of_utc: string;
  row_count: number;
  scope: { kind: "ANALYST_RECOMMENDATIONS" | "ANALYST_SCALAR_RECOMMENDATIONS" | "PERSONAL_SCALAR_TRADES"; period: "ALL"; market: "ALL"; outside_scope: string[] };
  outcome: { method: string; unit: "PRICE_RETURN_PCT"; denominator: number; wins: number; losses: number; breakeven: number; win_rate_pct: string | number | null; basis_mix: Record<string, number> };
};
export async function coreReadPrivateLedgerSummary(telegramId: number, fetchImpl: typeof fetch = fetch, env = process.env) {
  const result = await coreReadOnlyFetch(query("/api/webapp/read-models/private-ledger-summary", { actor_telegram_id: String(telegramId) }), { cache: "no-store" }, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { schema?: unknown }).schema !== "capitalguard_private_ledger_v1") {
    throw new Error("CAPITALGUARD_PRIVATE_LEDGER_INVALID");
  }
  return result as CorePrivateLedgerSummary;
}

type ChannelFollowingItem = { id: number; title: string | null; following: boolean; version: string };
export async function coreReadChannelFollowing(telegramId: number, afterId: number) {
  const result = await coreReadOnlyFetch(query("/api/webapp/channel-following", { actor_telegram_id: String(telegramId), after_id: String(afterId) }));
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || !Array.isArray((result as { items?: unknown }).items)) {
    throw new Error("CAPITALGUARD_CHANNEL_FOLLOWING_INVALID");
  }
  return result as { ok: true; items: ChannelFollowingItem[]; next_after_id: number | null };
}
export async function coreSetChannelFollowing(telegramId: number, input: { watchId: number; following: boolean; expectedVersion: string }) {
  return coreCommand(`/api/webapp/channel-following/${input.watchId}`, {
    actor_telegram_id: telegramId, following: input.following, expected_version: input.expectedVersion,
  }, fetch, process.env) as Promise<{ ok: true; item: ChannelFollowingItem }>;
}

export async function coreGetSignalDiscovery(input: { asset?: string; windowDays: number; minPnlPct?: number }, fetchImpl: typeof fetch = fetch, env = process.env): Promise<{ as_of: string; window_days: number; items: CoreSignalDiscoveryItem[] }> {
  const params: Record<string, string> = { window_days: String(input.windowDays) };
  if (input.asset?.trim()) params.asset = input.asset.trim().toUpperCase();
  if (input.minPnlPct !== undefined) params.min_pnl_pct = String(input.minPnlPct);
  const result = await coreReadOnlyFetch(query("/api/webapp/read-models/signals", params), {}, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || !Array.isArray((result as { items?: unknown }).items)) throw new Error("CAPITALGUARD_CORE_SIGNAL_DISCOVERY_INVALID");
  return result as { as_of: string; window_days: number; items: CoreSignalDiscoveryItem[] };
}

type ApprovedSignalDiscovery = Awaited<ReturnType<typeof coreGetSignalDiscovery>> & {
  coverage?: { scope: "APPROVED_PUBLISHED_ONLY" | "UNAVAILABLE"; examined_count: number | null; limit: number };
};

export async function coreGetApprovedSignalDiscovery(input: { asset?: string; windowDays: number; minPnlPct?: number }, fetchImpl: typeof fetch = fetch, env = process.env): Promise<ApprovedSignalDiscovery> {
  const params: Record<string, string> = { window_days: String(input.windowDays), approved_scope_only: "true" };
  if (input.asset?.trim()) params.asset = input.asset.trim().toUpperCase();
  if (input.minPnlPct !== undefined) params.min_pnl_pct = String(input.minPnlPct);
  const result = await coreReadOnlyFetch(query("/api/webapp/read-models/signals", params), { cache: "no-store" }, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || !Array.isArray((result as { items?: unknown }).items) || !("coverage" in result)) throw new Error("CAPITALGUARD_CORE_APPROVED_SIGNAL_DISCOVERY_INVALID");
  return result as ApprovedSignalDiscovery;
}

export async function coreGetAnalysts(actorTelegramId: number, fetchImpl: typeof fetch = fetch, env = process.env) {
  const result = await coreReadOnlyFetch(query("/api/webapp/read-models/analysts", { actor_telegram_id: String(actorTelegramId) }), { cache: "no-store" }, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || !Array.isArray((result as { items?: unknown }).items)) throw new Error("CAPITALGUARD_CORE_ANALYST_READ_MODEL_INVALID");
  return result as { items: Array<AnalystIdentity & { own: boolean }> };
}

export async function coreGetAnalystDossier(actor: number, code: string, market: AnalystMarket, days: number, fetchImpl: typeof fetch = fetch, env = process.env) {
  const url = query(`/api/webapp/read-models/analysts/${encodeURIComponent(code)}/dossier`, { actor_telegram_id: String(actor), market, days: String(days) });
  return coreReadOnlyFetch(url, { cache: "no-store" }, fetchImpl, env) as Promise<{ ok: true; report: AnalystScopedReport }>;
}

export const comparisonFrameToken = z.string().regex(/^[0-9a-f]{64}$/);
export const comparisonExplanation = z.strictObject({
  code: z.string().regex(/^[A-Z0-9-]{1,40}$/), through: alertInstant.max(35), token: comparisonFrameToken,
});
export type ComparisonExplanation = z.infer<typeof comparisonExplanation>;
const comparisonEvidenceRow = z.strictObject({
  ref: z.string().regex(/^REC-[A-Z0-9-]{1,36}$/), proof_link: z.literal(true), asset: z.string().min(1).max(80),
  side: z.string().max(30), state: z.literal("CLOSED"), lifecycle_bucket: z.enum(["closed_targets", "closed_stop", "closed_manual"]),
  created_at: alertInstant, closed_at: alertInstant.nullable(), remaining_pct: z.null(), result_pct: recordedReturnValue,
  basis: z.string().max(80).nullable(), unavailable_reason: z.null(),
});
const comparisonEvidenceRecord = z.strictObject({code: z.string().regex(/^[A-Z0-9-]{1,40}$/), row:comparisonEvidenceRow});
export type ComparisonEvidence = z.infer<typeof comparisonEvidenceRecord>;
export type CoreAnalystComparison = {
  ok: true; reports: (AnalystScopedReport & {evidence_available?: boolean})[];
  comparison_frame?: string; comparison_revision?: string; comparison_evidence?: ComparisonEvidence | null;
};

export async function coreCompareAnalysts(actor: number, codes: string[], market: AnalystMarket, days: number,
  fetchImpl: typeof fetch = fetch, env = process.env, explanation?: ComparisonExplanation): Promise<CoreAnalystComparison> {
  const params = { actor_telegram_id:String(actor), codes:codes.join(","), market, days:String(days), include_evidence:"true",
    ...(explanation ? {explain_code:explanation.code, frame_through:explanation.through, frame_token:explanation.token} : {}) };
  const result = await coreReadOnlyFetch(query("/api/webapp/read-models/analyst-comparison", params), {cache:"no-store"}, fetchImpl, env) as CoreAnalystComparison;
  if (result?.ok !== true || !Array.isArray(result.reports) || result.reports.length !== codes.length || result.reports.some(
    (report, index) => report?.analyst?.code !== codes[index] || report?.scope?.audience !== "AUTHORIZED_PUBLISHED"
      || report.scope.market !== market || report.scope.days !== days || "recommendations" in report)) {
    throw new Error("CAPITALGUARD_COMPARISON_INVALID");
  }
  if (result.comparison_frame !== undefined || result.comparison_revision !== undefined || explanation) {
    comparisonFrameToken.parse(result.comparison_frame);
    comparisonFrameToken.parse(result.comparison_revision);
    if (result.reports.some(report => typeof report.evidence_available !== "boolean")) throw new Error("CAPITALGUARD_COMPARISON_INVALID");
  }
  if (explanation) {
    if (result.comparison_frame !== explanation.token || result.reports.some(report => report.scope.created_through_utc !== explanation.through)) {
      throw new Error("CAPITALGUARD_COMPARISON_INVALID");
    }
    const evidence = comparisonEvidenceRecord.nullable().parse(result.comparison_evidence);
    const target = result.reports.find(report => report.analyst.code === explanation.code);
    if (!target || target.evidence_available !== Boolean(evidence) || (evidence && (evidence.code !== explanation.code
      || Date.parse(evidence.row.created_at) < Date.parse(target.scope.created_from_utc)
      || Date.parse(evidence.row.created_at) > Date.parse(target.scope.created_through_utc)))) {
      throw new Error("CAPITALGUARD_COMPARISON_INVALID");
    }
    return {...result, comparison_evidence:evidence};
  }
  if ("comparison_evidence" in result) throw new Error("CAPITALGUARD_COMPARISON_INVALID");
  return result;
}

export async function coreGetAnalystProof(actor: number, code: string, market: AnalystMarket, ref: string, fetchImpl: typeof fetch = fetch, env = process.env) {
  const url = query(`/api/webapp/read-models/analysts/${encodeURIComponent(code)}/proof/${encodeURIComponent(ref)}`, { actor_telegram_id: String(actor), market });
  return coreReadOnlyFetch(url, { cache: "no-store" }, fetchImpl, env) as Promise<{ ok: true; report: AnalystScopedReport }>;
}

export type CoreAnalystDashboard = {
  ok: true;
  schema_version: string;
  as_of: string;
  profile: { analyst_code: string | null; public_ref: string | null; public_name: string; bio: string | null; specialty_market: string | null; strategy_style: string | null };
  health: { sample_size: number; win_rate_pct: number; total_pnl_pct: number; profit_factor: number | null; profit_factor_infinite: boolean; max_drawdown_pct: number; active_recommendations: number; risk_exposure_pct: number; freshness_days: number | null; eligible_for_ranking: boolean; minimum_sample_size: number; signal_health: { avg_minutes_to_first_target: number | null; target_observation_count: number; reversed_before_entry_count: number; most_profitable_pairs: Array<{ asset: string; pnl_pct: number }> } };
};

export async function coreGetAnalystDashboard(actorTelegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreAnalystDashboard> {
  if (!Number.isSafeInteger(actorTelegramId) || actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const result = await coreReadOnlyFetch(`/api/webapp/read-models/analyst/${actorTelegramId}/dashboard`, {}, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || !(result as { profile?: unknown }).profile || !(result as { health?: unknown }).health) throw new Error("CAPITALGUARD_CORE_ANALYST_DASHBOARD_INVALID");
  return result as CoreAnalystDashboard;
}

export async function coreGetR5Readiness(actorTelegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreR5Readiness> {
  if (!Number.isSafeInteger(actorTelegramId) || actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const result = await coreReadOnlyFetch(query("/api/webapp/owner/r5-readiness", { actor_telegram_id: String(actorTelegramId) }), {}, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || (result as { status?: unknown }).status !== "HOLD") throw new Error("CAPITALGUARD_CORE_R5_READINESS_INVALID");
  return result as CoreR5Readiness;
}

export async function coreGetHistoricalTrustQuality(actorTelegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreHistoricalTrustQuality> {
  if (!Number.isSafeInteger(actorTelegramId) || actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const result = await coreReadOnlyFetch(query("/api/webapp/owner/historical-quality", { actor_telegram_id: String(actorTelegramId) }), {}, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || !["HOLD", "EVIDENCE_READY"].includes(String((result as { status?: unknown }).status))) throw new Error("CAPITALGUARD_CORE_HISTORICAL_QUALITY_INVALID");
  return result as CoreHistoricalTrustQuality;
}

export async function coreGetHistoricalTrustReadiness(actorTelegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreHistoricalTrustReadiness> {
  if (!Number.isSafeInteger(actorTelegramId) || actorTelegramId <= 0) throw new Error("CAPITALGUARD_TMA_TELEGRAM_ID_REQUIRED");
  const result = await coreReadOnlyFetch(query("/api/webapp/owner/historical-trust-readiness", { actor_telegram_id: String(actorTelegramId) }), {}, fetchImpl, env);
  if (!result || typeof result !== "object" || (result as { ok?: unknown }).ok !== true || !["HOLD", "READY_FOR_OWNER_RELEASE"].includes(String((result as { status?: unknown }).status))) throw new Error("CAPITALGUARD_CORE_HISTORICAL_TRUST_READINESS_INVALID");
  return result as CoreHistoricalTrustReadiness;
}

export type CoreBatchReviewPreview = {
  id: number; ref: string; status: string; source_kind: string; total_records: number;
  accepted_records: number; rejected_records: number; can_approve: boolean; snapshot: string;
  page: number; page_count: number; receipt_ids: number[];
  contents: Array<{ id: number; status: string; source_message_id: number | null; source_message_revision: number; source_origin_type: string; raw_text: string | null; content_basis: Record<string, unknown> | null; rejection_reason: string | null }>;
};
export async function corePreviewHistoricalBatchReview(actorTelegramId: number, batchId: number, page: number, fetchImpl: typeof fetch = fetch, env = process.env) {
  const result = await coreReadOnlyFetch(query(`/api/webapp/owner/review-batches/${batchId}/preview`, { actor_telegram_id: String(actorTelegramId), page: String(page) }), {}, fetchImpl, env) as { ok?: boolean; batch?: CoreBatchReviewPreview } | null;
  if (!result?.ok || result.batch?.id !== batchId || !Array.isArray(result.batch.contents) || !Array.isArray(result.batch.receipt_ids) || result.batch.page !== page || !Number.isInteger(result.batch.page_count) || !/^[a-f0-9]{64}$/.test(result.batch.snapshot)) throw new Error("CAPITALGUARD_CORE_REVIEW_PREVIEW_INVALID");
  return result.batch;
}

export async function coreReviewHistoricalBatch(input: { actorTelegramId: number; batchId: number; approved: boolean; note?: string; reviewedSnapshot?: string; idempotencyKey: string }, fetchImpl: typeof fetch = fetch, env = process.env) {
  return coreCommand("/api/webapp/owner/review-batches", {
    actor_telegram_id: input.actorTelegramId,
    batch_id: input.batchId,
    approved: input.approved,
    ...(input.reviewedSnapshot ? { reviewed_snapshot: input.reviewedSnapshot } : {}),
    note: input.note,
    idempotency_key: input.idempotencyKey,
  }, fetchImpl, env);
}

export async function coreIngestHistoricalEvidence(input: { actorTelegramId: number; batchId: number; idempotencyKey: string }, fetchImpl: typeof fetch = fetch, env = process.env) {
  return coreCommand(`/api/webapp/owner/review-batches/${input.batchId}/ingest-evidence`, {
    actor_telegram_id: input.actorTelegramId,
    batch_id: input.batchId,
    idempotency_key: input.idempotencyKey,
  }, fetchImpl, env);
}

export async function coreReplayHistoricalSignalFromBinance(input: CoreHistoricalBinanceReplayInput, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreHistoricalBinanceReplayConfirmation> {
  if (!Number.isSafeInteger(input.actorTelegramId) || input.actorTelegramId <= 0 || !Number.isSafeInteger(input.signalId) || input.signalId <= 0) throw new Error("CAPITALGUARD_OWNER_REPLAY_INPUT_INVALID");
  if (!Number.isSafeInteger(input.limit) || input.limit < 1 || input.limit > 1500 || input.idempotencyKey.trim().length < 16) throw new Error("CAPITALGUARD_OWNER_REPLAY_INPUT_INVALID");
  const result = await coreCommand(`/api/webapp/owner/historical-signals/${input.signalId}/replay-binance`, { actor_telegram_id: input.actorTelegramId, signal_id: input.signalId, start: input.start, end: input.end, interval: input.interval, limit: input.limit, idempotency_key: input.idempotencyKey }, fetchImpl, env);
  if (result.ok !== true || result.signal_id !== input.signalId || typeof result.event_count !== "number" || result.commercial_enabled !== false) throw new Error("CAPITALGUARD_OWNER_REPLAY_INVALID");
  return result as CoreHistoricalBinanceReplayConfirmation;
}

export type CoreHistoricalReplayRetryConfirmation = { ok: boolean; receipt_id: number; signal_id: number; materialization_id: number; replay_run_id: number; replay_run_ref: string; status: string; event_count: number; coverage_status: string | null; coverage_ratio: number | null; actual_start: string | null; actual_end: string | null; quality_status: string; ambiguity_status: string; commercial_enabled: false };

export async function coreRetryHistoricalReplay(input: { actorTelegramId: number; receiptId: number; idempotencyKey: string }, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreHistoricalReplayRetryConfirmation> {
  if (!Number.isSafeInteger(input.actorTelegramId) || input.actorTelegramId <= 0 || !Number.isSafeInteger(input.receiptId) || input.receiptId <= 0 || input.idempotencyKey.trim().length < 16) throw new Error("CAPITALGUARD_HISTORICAL_REPLAY_RETRY_INPUT_INVALID");
  const result = await coreCommand(`/api/webapp/owner/historical-receipts/${input.receiptId}/replay-retry`, { actor_telegram_id: input.actorTelegramId, receipt_id: input.receiptId, idempotency_key: input.idempotencyKey }, fetchImpl, env);
  if (typeof result !== "object" || result === null || result.ok !== true || result.receipt_id !== input.receiptId || result.commercial_enabled !== false || typeof result.event_count !== "number") throw new Error("CAPITALGUARD_HISTORICAL_REPLAY_RETRY_INVALID");
  return result as CoreHistoricalReplayRetryConfirmation;
}

export async function coreReplayReviewedBatchFromBinance(input: CoreHistoricalBatchBinanceReplayInput, fetchImpl: typeof fetch = fetch, env = process.env): Promise<CoreHistoricalBatchBinanceReplayConfirmation> {
  if (!Number.isSafeInteger(input.actorTelegramId) || input.actorTelegramId <= 0 || !Number.isSafeInteger(input.batchId) || input.batchId <= 0 || input.idempotencyKey.trim().length < 16) throw new Error("CAPITALGUARD_OWNER_BATCH_REPLAY_INPUT_INVALID");
  const result = await coreCommand(`/api/webapp/owner/review-batches/${input.batchId}/replay-binance`, { actor_telegram_id: input.actorTelegramId, batch_id: input.batchId, idempotency_key: input.idempotencyKey }, fetchImpl, env);
  if (result.ok !== true || result.batch_id !== input.batchId || !Array.isArray(result.signal_ids) || typeof result.event_count !== "number" || result.commercial_enabled !== false) throw new Error("CAPITALGUARD_OWNER_BATCH_REPLAY_INVALID");
  return result as CoreHistoricalBatchBinanceReplayConfirmation;
}

/**
 * Core owns the Telegram bot secret and validates the initData HMAC. Web never
 * receives or stores a bot token; it accepts identity data only after this
 * server-to-server check succeeds.
 */
// The Railway edge has returned brief 502s during a single-replica handover.
// Retry only this read, never a login/session write, a role denial, or a Core command.
const WORKSPACE_ROLE_GATEWAY_RETRY_DELAYS_MS = [750, 2_250, 5_000] as const;

function workspaceRoleRetryDelay(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise(resolve => {
    if (signal.aborted) return resolve();
    const finish = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", finish);
      resolve();
    };
    const timer = setTimeout(finish, ms);
    signal.addEventListener("abort", finish, { once: true });
  });
}

export async function coreReadWorkspaceRole(actorTelegramId: number, fetchImpl: typeof fetch = fetch, env = process.env): Promise<{ role: "user" | "trader" | "analyst" | "admin"; canCreateRecommendation: boolean }> {
  const path = query("/api/webapp/identity/workspace-role", { actor_telegram_id: String(actorTelegramId) });
  const deadline = new AbortController();
  const timer = setTimeout(() => deadline.abort(), getRequestTimeoutMs(env));
  try {
    for (let retry = 0; ; retry++) {
      try {
        const result = await coreReadOnlyFetch(path, { method: "GET", signal: deadline.signal }, fetchImpl, env) as { role?: unknown; can_create_recommendation?: unknown } | null;
        if (deadline.signal.aborted) throw new Error("CAPITALGUARD_CORE_TIMEOUT");
        const role = result?.role;
        if (role !== "user" && role !== "trader" && role !== "analyst" && role !== "admin") throw new Error("CAPITALGUARD_CORE_WORKSPACE_ROLE_INVALID");
        return { role, canCreateRecommendation: result?.can_create_recommendation === true };
      } catch (error) {
        if (deadline.signal.aborted) throw new Error("CAPITALGUARD_CORE_TIMEOUT");
        const delay = WORKSPACE_ROLE_GATEWAY_RETRY_DELAYS_MS[retry];
        if ((error as CoreCommandError | undefined)?.status !== 502 || delay === undefined) throw error;
        await workspaceRoleRetryDelay(delay, deadline.signal);
        if (deadline.signal.aborted) throw new Error("CAPITALGUARD_CORE_TIMEOUT");
      }
    }
  } finally {
    clearTimeout(timer);
  }
}

export async function coreVerifyTelegramInitData(initData: string, fetchImpl: typeof fetch = fetch, env = process.env): Promise<{ ok: true; telegram_id: number; role?: "user" | "admin" | "analyst" | "trader" }> {
  const normalized = initData.trim();
  if (!normalized || normalized.length > 10_000) throw new Error("CAPITALGUARD_TMA_INITDATA_INVALID");
  let payload: Record<string, unknown>;
  try {
    payload = await coreCommand("/api/webapp/telegram/verify", { init_data: normalized }, fetchImpl, env);
  } catch (error) {
    // Only the verify endpoint's own auth denials become an auth rejection; a
    // rejected service key, outage, timeout or any other status stays a server
    // error so an upstream problem is never disguised as a user auth failure.
    const denial = error as CoreCommandError;
    if (denial?.status === 403 && (denial.code === "Authentication Failed" || denial.code === "Telegram identity is invalid")) {
      throw new Error("CAPITALGUARD_TMA_AUTH_DENIED");
    }
    // A 200 with an invalid success envelope is an upstream contract failure,
    // never a user denial.
    if (error instanceof Error && error.message === "CAPITALGUARD_CORE_COMMAND_INVALID") {
      throw new Error("CAPITALGUARD_TMA_VERIFY_CONTRACT_INVALID");
    }
    throw error;
  }
  if (typeof payload.telegram_id !== "number" || !Number.isSafeInteger(payload.telegram_id) || payload.telegram_id <= 0) {
    throw new Error("CAPITALGUARD_TMA_VERIFY_CONTRACT_INVALID");
  }
  // A rolling deploy can still reach an older Core that returns only an identity.
  // Never replace a stored role using missing or unrecognized role data.
  const role = payload.role;
  return {
    ok: true as const, telegram_id: payload.telegram_id,
    ...(role === "user" || role === "admin" || role === "analyst" || role === "trader" ? { role } : {}),
  };

}

export async function coreAssignAnalyst(input: { actorTelegramId: number; targetTelegramId: number; idempotencyKey: string }, fetchImpl: typeof fetch = fetch, env = process.env) {
  const result = await coreCommand("/api/webapp/identity/analyst-assignment", {
    actor_telegram_id: input.actorTelegramId, target_telegram_id: input.targetTelegramId, idempotency_key: input.idempotencyKey,
  }, fetchImpl, env);
  if (result.ok !== true || result.role !== "analyst" || typeof result.changed !== "boolean") {
    throw new Error("CAPITALGUARD_CORE_ANALYST_ASSIGNMENT_INVALID");
  }
  return { changed: result.changed };
}
