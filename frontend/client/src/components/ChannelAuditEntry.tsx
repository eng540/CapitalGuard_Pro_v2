import React, { useCallback, useEffect, useRef, useState } from "react";
import { useLocation, useSearch } from "wouter";
import { Button } from "@/components/ui/button";
import { hasFreshAnalystAuthorization } from "@/lib/analyst-authorization-freshness";
import { usePrivateReadOnline } from "@/lib/private-read-online";
import { recordedUtcTimestamp } from "@/lib/recommendation-chart-values";
import { WorkspaceReadState } from "./WorkspaceReadState";
import { trpc } from "@/lib/trpc";
import { channelAuditCopy as copy } from "@shared/arabic-user-copy.generated";
import { channelAuditScopeLimits, channelAuditSimulationWindows } from "@shared/channel-audit-limits.generated";
import { PUBLIC_AUDIT_PROFILE_URL } from "@shared/public-audit-link";
import { ReplayCoverageReading } from "./ReplayCoverageNotice";
import { ChannelAuditLinkCheck } from "./ChannelAuditLinkCheck";
import type { AuditFailureBreakdown, ForwardChannelAudit, PublicChannelAudit } from "../../../server/channel-audit";
import type { CoreAnalystPublicationStatus } from "../../../server/core-adapter";

const active = (phase?: string) => phase === "QUEUED" || phase === "READING" || phase === "PROCESSING";
const phaseCopy = {
  QUEUED: "تم تسجيل الطلب؛ لم تبدأ القراءة بعد.",
  READING: "جارٍ قراءة المعاينة العامة.",
  PROCESSING: "جارٍ استخراج التوصيات ومحاكاتها في السجل.",
  FINISHED: "اكتملت معالجة العينة المحددة.",
  SOURCE_INCOMPLETE: "تعذّر إكمال قراءة النطاق؛ لا يظهر منه حكم.",
  INTERRUPTED: "توقف التدقيق قبل اكتماله. تعرض الصفحة ما حُفظ فقط.",
} as const;
const sourceFailures = new Map<string, string>([
  ["SOURCE_TIMEOUT", "انتهت المهلة قبل أن تكتمل استجابة معاينة Telegram العامة."],
  ["SOURCE_RATE_LIMITED", "فرض Telegram حدّاً على عدد الطلبات؛ لم تُكرّر القراءة بعد هذا الرد."],
  ["SOURCE_ACCESS_REFUSED", "رفض مصدر المعاينة إتاحة الصفحة العامة لهذا الطلب."],
  ["SOURCE_PREVIEW_MISSING", "لم يُرجع Telegram قسم معاينة منشورات يمكن التحقق منه."],
  ["SOURCE_NO_VISIBLE_POSTS", "لم تتضمن المعاينة المستلمة منشورات ظاهرة يمكن التحقق منها."],
  ["SOURCE_FORMAT_UNSUPPORTED", "لم يُرجع Telegram معاينة HTML بالصيغة المدعومة."],
  ["SOURCE_PAGE_TOO_LARGE", "تجاوز رد المعاينة الحد المسموح لحجم الصفحة."],
  ["SOURCE_COVERAGE_UNVERIFIABLE", "تعذّر التحقق من أن المنشورات وحدود الصفحة تطابق القناة والنطاق المطلوبين."],
  ["SOURCE_UNAVAILABLE", "تعذّر الوصول إلى معاينة Telegram العامة لهذا الطلب."],
]);
const reasons: Record<string, string> = {
  REPOST_OUTSIDE_SCOPE: "إعادة نشر خارج النطاق", DUPLICATE_TEXT: "نص مطابق مكرر",
  ANALYSIS_WITHOUT_NUMBERS: "تحليل بلا أرقام", SUCCESS_CLAIM: "منشور يروي نتيجة سابقة",
  UPDATE_OF_ORIGINAL: "تحديث على توصية سابقة لا يحسب توصية جديدة",
  NO_STATED_STOP_UNDEFINED_RISK: "بلا وقف مذكور؛ المخاطرة غير معرفة",
  PERCENT_TARGET_NOT_PROVEN: "هدف بالنسبة لم يثبت من الدخول المكتوب",
  PERCENT_TARGET_AMBIGUOUS: "هدف بالنسبة ملتبس: لا يبين هل النسبة حركة سعر أم ربح أم حصة",
  ENTRY_ZONE_EDGE_POLICY_NOT_PROVEN: "منطقة دخول بلا سياسة حافة مثبتة للمحاكاة",
  AUDIT_INTERRUPTED: "توقف التدقيق قبل تسوية هذا المنشور",
  EDIT_MARKER_VISIBLE: "تعديل ظاهر في Telegram", TEXT_OR_TIMESTAMP_UNAVAILABLE: "نص أو وقت نشر غير متاح",
  HISTORICAL_WINDOW_NOT_FINISHED: "لم تكتمل نافذة المحاكاة بعد", AUDIT_TIME_BUDGET: "انتهت مهلة التدقيق",
  EXTRACTION_RATE_LIMITED: "بلغ القارئ حد المعدل", EXTRACTION_UNAVAILABLE: "لم تتوفر نتيجة قراءة",
  STANDALONE_LEVELS_NOT_PROVEN: "تعذر إثبات مستويات توصية مستقلة",
  DIRECTION_MISSING: "لم يُذكر اتجاه الصفقة في المنشور",
  DIRECTION_CONFLICTING: "اتجاه الصفقة متعارض في المنشور",
  ASSET_MISSING: "لم يُذكر أصل التداول في المنشور",
  TARGET_PRICE_MISSING: "هدف مذكور بلا سعر",
  MESSAGE_KIND_PLAN_CONFLICT: "نوع المنشور يتعارض مع شروط خطة مذكورة فيه",
  REPLAY_GATE_BLOCKED: "لم يجتز شروط المحاكاة", CORE_REPLAY_UNAVAILABLE: "تعذّرت المحاكاة",
  REPLAY_NOT_FULLY_RESOLVED: "بيانات أو نتيجة المحاكاة غير مكتملة", NO_REPLAY_RECORDED: "لا توجد محاكاة مسجلة",
  CLOSED_STOP: "أُغلقت عند الوقف", CLOSED_TARGETS: "أُغلقت عند الأهداف", FINAL_CLOSE: "إغلاق نهائي مسجل",
  NOT_ACTIVATED: "لم يتفعّل الدخول",
  WAITING: "بانتظار المعالجة", REPLAY_MEASURED: "اكتملت المحاكاة المسجّلة",
};

// One Arabic title per failure stage, shared by the result, each item row and
// the history summary on Web and in the Telegram Mini App (same component).
const failureStageCopy = [
  ["READER", "مرحلة قراءة الذكاء"],
  ["SOURCE_OR_TERMS", "نص المنشور أو شروطه غير المثبتة"],
  ["REPLAY", "المحاكاة أو شروط بدئها وبياناتها"],
  ["BUDGET", "مهلة التدقيق"],
  ["OTHER_OR_UNKNOWN", "مرحلة غير مثبتة من الإيصال"],
] as const;
const failureStageLabel = new Map<string, string>(failureStageCopy);
const budgetEvidenceCopy = [
  ["NO_SEND_PROVEN", "انتهت المهلة قبل أي إرسال مثبت إلى القارئ"],
  ["SAVED_RESPONSE", "انتهت المهلة بعد رد قراءة محفوظ، ولا يثبت ذلك اكتمال المحاكاة"],
  ["SENT_NO_SAVED_RESPONSE", "أُرسل إلى القارئ دون رد محفوظ، ولا يثبت ذلك اكتمال القراءة"],
  ["EVIDENCE_INSUFFICIENT", "دليل الإرسال والرد غير كافٍ لتحديد موضع انتهاء المهلة"],
] as const;
const budgetEvidenceLabel = new Map<string, string>(budgetEvidenceCopy);
const reasonLabel = (key: string) => Object.hasOwn(reasons, key) ? reasons[key] : "سبب آخر مسجل";

function FailureBreakdown({ breakdown, legacyReasons }: {
  breakdown: AuditFailureBreakdown | undefined; legacyReasons: Record<string, number>;
}) {
  if (!breakdown) return <>
    <p className="mt-1 text-muted-foreground">لا يتوفر تفصيل المرحلة لهذا الإيصال.</p>
    <ul>{Object.entries(legacyReasons).map(([key, n]) => <li key={key}>{reasonLabel(key)}: {n}</li>)}</ul>
  </>;
  return <div className="mt-1 space-y-2">
    {failureStageCopy.map(([stage, label]) => {
      const detail = breakdown.stages[stage];
      if (detail.count === 0) return null;
      return <div key={stage}>
        <h5 className="font-medium">{label}: {detail.count}</h5>
        <ul className="list-inside list-disc">
          {Object.entries(detail.reasons).filter(([, n]) => n > 0)
            .map(([key, n]) => <li key={key}>{reasonLabel(key)}: {n}</li>)}
        </ul>
        {stage === "BUDGET" && <ul className="list-inside list-disc">
          {budgetEvidenceCopy.map(([evidence, text]) => breakdown.stages.BUDGET.budget_evidence[evidence] > 0
            ? <li key={evidence}>{text}: {breakdown.stages.BUDGET.budget_evidence[evidence]}</li> : null)}
        </ul>}
      </div>;
    })}
  </div>;
}

function HistoryFailureSummary({ breakdown }: { breakdown: AuditFailureBreakdown | null | undefined }) {
  if (!breakdown) return <p className="text-muted-foreground">لا يتوفر تفصيل المرحلة</p>;
  if (breakdown.total === 0) return <p className="text-muted-foreground">لا بنود تعذر تدقيق في هذا الإيصال.</p>;
  const stages = failureStageCopy.filter(([stage]) => breakdown.stages[stage].count > 0)
    .map(([stage, label]) => `${label}: ${breakdown.stages[stage].count}`);
  return <p className="text-muted-foreground">تعذر التدقيق حسب المرحلة: {stages.join(" · ")}</p>;
}

function Stamp({ value }: { value: string | null }) {
  if (!value) return <>غير متاح</>;
  const date = new Date(value);
  if (!Number.isFinite(date.valueOf())) return <>غير متاح</>;
  return <time dateTime={value}>{date.toLocaleString("en-GB", {timeZone: "Asia/Aden", dateStyle: "medium", timeStyle: "short", hourCycle: "h23"})} بتوقيت عدن</time>;
}

type PublicAuditItem = NonNullable<PublicChannelAudit["items"]>[number];
const postId = /^[1-9][0-9]{0,18}$/;
const comparisonCopy = {
  heading: "مقارنة الادعاءات بالأصل",
  supported: "مدعوم",
  unsupported: "غير مدعوم",
  uncertain: "لا حكم مؤكد",
  recordedReasons: new Map<string, string>([
    ["ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED", "لم تثبت المحاكاة إصابة الهدف المذكور بحلول وقت نشر الادعاء."],
    ["ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED_NO_FILL_PROVEN", "لم يثبت تفعّل دخول التوصية الأصلية."],
    ["ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED_NO_TARGET_HIT_BEFORE_CLAIM", "لم تثبت إصابة أي هدف بحلول وقت نشر الادعاء."],
  ]),
} as const;

const unresolvedClaimCopy = new Map<string, string>([
  ["CLAIM_DUPLICATE_TEXT", "نص الادعاء مكرر في هذه العينة ولا يُعد دليلاً مستقلاً."],
  ["CLAIM_POST_NOT_USABLE", "بيانات منشور الادعاء لا تكفي للتحقق منه أو أنه خارج النطاق."],
  ["ORIGINAL_REPLY_NOT_OBSERVED", "لم يظهر رد صريح يربط هذا الادعاء بمنشور أصلي."],
  ["ORIGINAL_NOT_IN_SAMPLE", "المنشور المشار إليه غير موجود ضمن هذه العينة المحفوظة."],
  ["ORIGINAL_CHRONOLOGY_NOT_PROVEN", "لم يثبت أن المنشور المشار إليه سبق الادعاء."],
  ["ORIGINAL_LINK_CONFLICT", "أصل التداول أو اتجاهه في الادعاء لا يطابق المنشور المشار إليه."],
  ["ORIGINAL_TERMS_NOT_PROVEN", "المنشور المشار إليه لا يحتوي شروط توصية مثبتة للمقارنة."],
  ["ORIGINAL_REPLAY_NOT_VERIFIED", "لم تكتمل محاكاة موثقة للمنشور الأصلي."],
  ["ORIGINAL_REPLAY_OUTSIDE_CLAIM_WINDOW", "وقت نشر الادعاء بعد نهاية نافذة المحاكاة المسجّلة."],
  ["ORIGINAL_REPLAY_INTRACANDLE_ORDER_NOT_PROVEN", "لم يثبت ترتيب تعبئة الدخول وإصابة الهدف داخل الشمعة نفسها."],
  ["CLAIM_PROFIT_BASIS_NOT_PROVEN", "إصابة هدف سعري لا تثبت الربح المعلن؛ لم يُسجّل أساس قابل للمقارنة لهذا الربح."],
]);

function claimComparison(item: PublicAuditItem, hasOriginal: boolean) {
  // Translate the saved disposition only; never compare prices or recompute a replay in Web.
  const code = item.claim_vs_replay ?? "";
  if (!hasOriginal && code.startsWith("ORIGINAL_REPLAY_")) {
    return {label:comparisonCopy.uncertain,hitAt:null,reason:"المنشور المشار إليه غير موجود ضمن هذه العينة المحفوظة."};
  }
  const hit = /^ORIGINAL_REPLAY_TP([1-9][0-9]*)_HIT$/.exec(code);
  if (hit && Number.isSafeInteger(Number(hit[1])) && (item.claimed_target_index === undefined || Number(hit[1]) === item.claimed_target_index)) {
    const at = item.claim_target_hit_at;
    return { label: comparisonCopy.supported, reason: `سجّلت المحاكاة إصابة الهدف ${hit[1]} بحلول وقت نشر الادعاء.`,
      hitAt: at && /(?:Z|[+-]\d{2}:\d{2})$/.test(at) && Number.isFinite(Date.parse(at)) ? at : null };
  }
  const recorded = comparisonCopy.recordedReasons.get(code);
  if (recorded) return { label: comparisonCopy.unsupported, reason: recorded, hitAt: null };
  const unresolved = item.claim_unresolved_reason ? unresolvedClaimCopy.get(item.claim_unresolved_reason) : undefined;
  if (unresolved && code === "ORIGINAL_NOT_VERIFIED") return {label:comparisonCopy.uncertain,hitAt:null,reason:unresolved};
  return { label: comparisonCopy.uncertain, hitAt: null, reason: code === "ORIGINAL_NOT_VERIFIED"
    ? "لم تُثبت المحاكاة نتيجة يمكن مقارنتها بالادعاء."
    : item.classification === "UPDATE" && item.claimed_target_index === undefined
      ? "لم يُسجّل حكم على هذا التحديث."
      : "لم تُسجّل نتيجة مقارنة معروفة لهذا المنشور." };
}

function AuditPostReference({ id, label, source, channel }: { id: string; label: string; source?: string; channel: string }) {
  const text = <>{label} <bdi>{id}</bdi></>;
  // Use only a recorded public link for this exact post and audited channel.
  return PUBLIC_AUDIT_PROFILE_URL.test(channel) && source === `${channel}/${id}`
    ? <a href={source} className="text-cyan-100 underline underline-offset-2">{text}</a> : <span>{text}</span>;
}

function sourceTimingLabel(status: string) {
  return status === "UNVERIFIABLE" ? "غير متحقق زمنياً" : status === "VERIFIED" ? "متحقق" : status === "UNAVAILABLE" ? "غير متاح" : "حالة غير معلنة";
}

const auditGroups = [
  { state: "EXCLUDED", label: "مستبعد", count: "excluded" },
  { state: "NON_AUDITABLE", label: "غير قابل للتدقيق", count: "non_auditable" },
  { state: "PENDING", label: "قيد المعالجة", count: "pending" },
  { state: "FULL_REPLAY", label: "محاكاة مكتملة", count: "fully_replayed" },
] as const;
const classificationCopy = new Map<string, string>([
  ["COMPLETE", "توصية بمستويات مكتوبة"], ["ENTRY_ZONE", "منطقة دخول"], ["PERCENT_TARGET", "هدف نسبي"],
  ["NO_STATED_STOP", "بلا وقف مذكور"], ["UPDATE", "تحديث"], ["SUCCESS_CLAIM", "ادعاء نتيجة"],
  ["ANALYSIS_WITHOUT_NUMBERS", "تحليل بلا أرقام"], ["REVIEW_REQUIRED", "يحتاج مراجعة"],
]);
const riskCopy = new Map<string, string>([["STOP_STATED", "الوقف مذكور"], ["UNDEFINED", "المخاطرة غير محددة"], ["UNRESOLVED", "المخاطرة غير محسومة"]]);

const evidenceId = (auditId: number, messageId: string) => `audit-${auditId}-post-${messageId}`;
const savedAuditUnavailable = "لم يُعثر على نتيجة التدقيق المطلوبة لهذا الحساب.";
const savedAuditPath = (id: number, hash = "#public-audit-result") => `/historical?audit=${id}${hash}`;

// An absent selector means latest. An invalid selector is never a latest read.
function readSavedAuditId(search: string): number | null | undefined {
  const values = new URLSearchParams(search).getAll("audit");
  if (!values.length) return undefined;
  if (values.length !== 1 || !/^[1-9][0-9]*$/.test(values[0])) return null;
  const id = Number(values[0]);
  return Number.isSafeInteger(id) ? id : null;
}

function AuditEvidenceLink({ auditId, messageId, label }: { auditId: number, messageId: string, label: string }) {
  return <a href={savedAuditPath(auditId, `#${evidenceId(auditId, messageId)}`)}
    className="text-cyan-100 underline underline-offset-2">{label}</a>;
}

function hasRecordedTime(value: string | null | undefined): value is string {
  return typeof value === "string" && /(?:Z|[+-]\d{2}:\d{2})$/.test(value) && Number.isFinite(Date.parse(value));
}

const requiredTradeTerms = "الأصل والاتجاه والدخول والوقف والأهداف";
const detailedAuditReasons = {
  PUBLIC_TEXT_MISSING: ["TEXT_OR_TIMESTAMP_UNAVAILABLE", "لم يظهر نص المنشور في المعاينة العامة، فلا نص يمكن التحقق من شروطه."],
  PUBLISH_TIME_MISSING: ["TEXT_OR_TIMESTAMP_UNAVAILABLE", "وقت النشر غير مثبت؛ لا يمكن معرفة متى تبدأ المحاكاة."],
  PUBLIC_TEXT_AND_TIME_MISSING: ["TEXT_OR_TIMESTAMP_UNAVAILABLE", "لم يظهر النص أو وقت النشر في المعاينة العامة؛ لا شروط مكتوبة ولا وقت مثبت لبدء المحاكاة."],
  SOURCE_RECORD_UNUSABLE: ["TEXT_OR_TIMESTAMP_UNAVAILABLE", "ظهر نص ووقت، لكن لم تثبت صلاحية سجل المنشور للمحاكاة."],
  READER_NOT_AVAILABLE: ["EXTRACTION_UNAVAILABLE", "لم تتوفر قراءة لهذا المنشور. لا يمكن الحكم على شروطه من هذه المحاولة."],
  READ_SKIPPED_UNAVAILABLE: ["EXTRACTION_UNAVAILABLE", "لم يُرسل هذا المنشور للقراءة بعد أن توقفت خدمة القراءة لبقية العينة. لم يُحكم على محتواه."],
  READER_REQUEST_LIMIT: ["EXTRACTION_RATE_LIMITED", "رُفض طلب قراءة هذا المنشور بسبب حد الطلبات. لم يُحكم على محتواه."],
  READ_SKIPPED_REQUEST_LIMIT: ["EXTRACTION_RATE_LIMITED", "لم يُرسل هذا المنشور للقراءة بعد بلوغ حد الطلبات. لم يُحكم على محتواه."],
  READER_OUTPUT_UNUSABLE: ["EXTRACTION_UNAVAILABLE", "وصل رد لا يصلح لإثبات شروط الصفقة. تعذّر على التدقيق التحقق منها؛ هذا ليس حكمًا على النص."],
  READER_TIMED_OUT: ["EXTRACTION_UNAVAILABLE", "انتهت مهلة قراءة المنشور قبل الحصول على نتيجة. لم يُحكم على محتواه."],
  READER_NOT_COMPLETED: ["EXTRACTION_UNAVAILABLE", "لم تكتمل محاولة القراءة بنتيجة يمكن استخدامها. لم يُحكم على محتوى المنشور."],
  READER_ATTEMPTS_EXHAUSTED: ["EXTRACTION_UNAVAILABLE", "استُنفدت محاولات قراءة هذا المنشور دون نتيجة يمكن استخدامها. لم يُحكم على محتواه."],
  READER_NO_STANDALONE_PLAN: ["STANDALONE_LEVELS_NOT_PROVEN", `لم تُقرأ من المنشور توصية مستقلة تجمع ${requiredTradeTerms}. لا محاكاة ولا حكم على الأداء.`],
  READER_TERMS_NOT_VERIFIED: ["STANDALONE_LEVELS_NOT_PROVEN", `لم يثبت من المنشور كل ما تحتاجه المحاكاة: ${requiredTradeTerms}. لا حكم على الأداء.`],
  RESUME_SEND_LIMIT: ["EXTRACTION_UNAVAILABLE", "بلغ هذا المنشور حد إرسالات القراءة المسموح في هذه الجولة. لم يُحكم على محتواه."],
  OWNER_PAUSED: ["EXTRACTION_UNAVAILABLE", "توقفت محاولة القراءة هذه بسبب إيقاف المالك للتدقيق. لا يبيّن هذا السبب ما حدث في المحاولات السابقة، ولا حكم على محتوى المنشور."],
} as const satisfies Record<NonNullable<PublicAuditItem["audit_detail"]>, readonly [string, string]>;

const whyNoVerdict = new Map<string, string>([
  ["EDIT_MARKER_VISIBLE", "لا توجد نسخة أصلية غير معدلة محفوظة تكفي لإثبات شروط المنشور وقت نشره."],
  ["TEXT_OR_TIMESTAMP_UNAVAILABLE", "لم يحفظ هذا الإيصال ما إذا كان الناقص هو النص أو وقت النشر أو كلاهما."],
  ["EXTRACTION_UNAVAILABLE", "لم يحفظ هذا الإيصال سبب التعذّر بالتفصيل. لا يمكن اعتباره حكماً على المحتوى."],
  ["EXTRACTION_RATE_LIMITED", "بلغت خدمة القراءة حد الطلبات. لا يسجل هذا الإيصال هل أُرسل هذا المنشور إليها."],
  ["STANDALONE_LEVELS_NOT_PROVEN", `تحتاج المحاكاة إلى ${requiredTradeTerms}. لا يحدد هذا الإيصال أي الشروط لم تثبت.`],
  ["DIRECTION_MISSING", "قُرئ المنشور ولم يثبت فيه اتجاه شراء أو بيع، فلا محاكاة."],
  ["DIRECTION_CONFLICTING", "قُرئ المنشور واتجاهه متعارض، فلا يُختار اتجاه بالتخمين ولا محاكاة."],
  ["ASSET_MISSING", "قُرئ المنشور ولم يثبت فيه أصل التداول، فلا محاكاة."],
  ["TARGET_PRICE_MISSING", "قُرئ المنشور وفيه هدف بلا سعر مثبت، فلا تكتمل شروط المحاكاة."],
  ["MESSAGE_KIND_PLAN_CONFLICT", "قُرئ المنشور ونوعه يتعارض مع شروط خطة مذكورة فيه، فلا محاكاة ولا استبعاد مثبت."],
  ["NO_STATED_STOP_UNDEFINED_RISK", "الناقص هو وقف الخسارة المكتوب. لا يمكن إثبات حدود المخاطرة."],
  ["PERCENT_TARGET_NOT_PROVEN", "لا يوجد دخول مثبت يصلح لتحويل النسبة إلى هدف سعري."],
  ["PERCENT_TARGET_AMBIGUOUS", "تحتاج المحاكاة إلى هدف سعري أو إلى نسبة تحدد صراحة ما تقيسه ومن أي دخول."],
  ["ENTRY_ZONE_EDGE_POLICY_NOT_PROVEN", "ورد نطاق للدخول، لكن لم تثبت طريقة اختيار سعر الدخول منه."],
  ["HISTORICAL_WINDOW_NOT_FINISHED", "لم يمر الوقت المطلوب بعد نشر التوصية لقراءة نتيجة المحاكاة كاملة."],
  ["AUDIT_TIME_BUDGET", "انتهى الوقت قبل اكتمال فحص هذا المنشور."],
  ["AUDIT_INTERRUPTED", "توقّف التدقيق قبل اكتمال فحص هذا المنشور."],
  ["REPLAY_GATE_BLOCKED", "لم تتوفر شروط مثبتة كافية لبدء المحاكاة. لم يسجّل الإيصال تفصيلاً أدق."],
  ["CORE_REPLAY_UNAVAILABLE", "تعذّر إكمال المحاكاة؛ لم يحفظ الإيصال نتيجة يمكن التحقق منها."],
  ["REPLAY_NOT_FULLY_RESOLVED", "لم تكتمل بيانات الأسعار أو نتيجة المحاكاة بما يكفي لحكم موثق."],
  ["NO_REPLAY_RECORDED", "لم يُسجّل لهذا المنشور دليل محاكاة يتيح الحكم على الأداء."],
]);

function auditItemExplanation(item: PublicAuditItem) {
  if (item.state !== "NON_AUDITABLE" && item.state !== "PENDING") return undefined;
  const detail = item.audit_detail && Object.hasOwn(detailedAuditReasons, item.audit_detail)
    ? detailedAuditReasons[item.audit_detail] : undefined;
  return detail?.[0] === item.reason ? detail[1] : whyNoVerdict.get(item.reason);
}

function AuditItemRow({ result, item, knownState }: { result: PublicChannelAudit; item: PublicAuditItem; knownState: boolean }) {
  const validId = postId.test(item.message_id);
  const zone = item.entry_zone;
  const explanation = auditItemExplanation(item);
  const coverage = item.market_coverage;
  const hits = (item.replay_target_hits ?? []).filter(hit => hit.index > 0 && hasRecordedTime(hit.at));
  const activated = hasRecordedTime(item.replay_activated_at);
  const anyEvidence = Boolean(item.price_source || coverage || activated || hits.length);
  return <li id={validId ? evidenceId(result.id, item.message_id) : undefined} tabIndex={-1} className="scroll-mt-4 rounded-lg border border-white/10 p-3">
    <div className="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1">
      <span className="font-medium">{validId ? <AuditPostReference id={item.message_id} label="المنشور" source={item.source_uri} channel={result.link}/> : "منشور بلا معرّف متاح"}</span>
      <span className="text-xs text-muted-foreground">{!knownState ? "دخوله في مقام التغطية غير مؤكد" : item.state === "EXCLUDED" ? "خارج مقام التغطية" : "داخل مقام التغطية"}</span>
    </div>
    <p className="mt-1 text-muted-foreground">{Object.hasOwn(reasons, item.reason) ? reasons[item.reason] : "سبب آخر مسجل"}</p>
    {item.state === "NON_AUDITABLE" && item.failure_stage && failureStageLabel.has(item.failure_stage) &&
      <p className="mt-1 text-sm">مرحلة تعذر التدقيق: {failureStageLabel.get(item.failure_stage)}</p>}
    {item.state === "NON_AUDITABLE" && item.budget_evidence && budgetEvidenceLabel.has(item.budget_evidence) &&
      <p className="mt-1 text-sm text-muted-foreground">{budgetEvidenceLabel.get(item.budget_evidence)}</p>}
    {explanation && <p className="mt-1 text-sm text-muted-foreground">{explanation}</p>}
    <details className="mt-2 text-xs text-muted-foreground">
      <summary className="cursor-pointer font-medium text-cyan-100">الدليل المسجّل</summary>
      <dl className="mt-2 space-y-1">
        <div><dt className="inline">وقت النشر: </dt><dd className="inline"><Stamp value={hasRecordedTime(item.published_at) ? item.published_at : null}/></dd></div>
        {item.classification && <div><dt className="inline">التصنيف: </dt><dd className="inline">{classificationCopy.get(item.classification) ?? "تصنيف غير معروف"}</dd></div>}
        {item.window_minutes !== undefined && <div><dt className="inline">نافذة محاكاة هذا المنشور: </dt><dd className="inline"><bdi>{item.window_minutes}</bdi> دقيقة{item.window_minutes === channelAuditSimulationWindows.relativeWindowMinutes ? " (16 ساعة و40 دقيقة؛ حد الهدف النسبي، لا 24 ساعة)" : ""}</dd></div>}
        {item.asset && <div><dt className="inline">الأصل: </dt><dd className="inline"><bdi>{item.asset}</bdi></dd></div>}
        {item.side && <div><dt className="inline">الاتجاه: </dt><dd className="inline">{item.side === "LONG" ? "شراء" : "بيع"}</dd></div>}
        {item.risk && <div><dt className="inline">المخاطرة: </dt><dd className="inline">{riskCopy.get(item.risk) ?? "المخاطرة غير متاحة"}</dd></div>}
        {item.target_count !== undefined && <div><dt className="inline">عدد الأهداف المسجّل: </dt><dd className="inline">{item.target_count}</dd></div>}
        {item.price_source && <div><dt className="inline">مصدر الأسعار: </dt><dd className="inline"><bdi>{item.price_source.name ?? "غير معلن"}</bdi> · <span>{sourceTimingLabel(item.price_source.status)}</span> · وقت الجلب: <Stamp value={hasRecordedTime(item.price_source.as_of) ? item.price_source.as_of : null}/></dd></div>}
      </dl>
      {zone && <p className="mt-2">الحدود المكتوبة لمنطقة الدخول، وليست دخولاً مثبتاً: <bdi dir="ltr" className="whitespace-nowrap"><span>{zone.first}</span> / <span>{zone.middle}</span> / <span>{zone.last}</span></bdi></p>}
      {coverage && <div className="mt-2 border-t border-white/10 pt-2">
        <p className="font-medium">تغطية أسعار هذا المنشور، لا تغطية العينة</p>
        <ReplayCoverageReading status={coverage.status ?? null} ratio={coverage.status && ["FULL", "PARTIAL_WINDOW", "GAPPED"].includes(coverage.status) ? coverage.ratio : null} />
        {hasRecordedTime(coverage.start) && <p>بداية تغطية الأسعار: <Stamp value={coverage.start}/></p>}
        {hasRecordedTime(coverage.end) && <p>نهاية تغطية الأسعار: <Stamp value={coverage.end}/></p>}
      </div>}
      {activated && <p className="mt-2">تفعّل الدخول المسجّل: <Stamp value={item.replay_activated_at ?? null}/></p>}
      {hits.length > 0 && <ul className="mt-2 list-inside list-disc">{hits.map((hit, index) =>
        <li key={`${hit.index}:${hit.at}:${index}`}>إصابة الهدف {hit.index}: <Stamp value={hit.at}/></li>)}</ul>}
      {!anyEvidence && <p className="mt-2">لا يوجد دليل أسعار أو أحداث محاكاة مسجّل لهذا المنشور.</p>}
    </details>
  </li>;
}

function AuditItemEvidence({ result }: { result: PublicChannelAudit }) {
  const items = result.items;
  const unknown = items?.filter(item => !auditGroups.some(group => group.state === item.state)) ?? [];
  return <section aria-labelledby="audit-item-evidence-title" className="mt-4 border-t border-white/10 pt-3">
    <h4 id="audit-item-evidence-title" className="font-semibold">كشف عناصر عينة التدقيق وأدلتها</h4>
    {!result.scope_complete && <p className="mt-1 text-xs text-amber-200">نطاق القراءة غير مكتمل؛ تظهر أدناه المنشورات المحفوظة فقط.</p>}
    {!items ? <p className="mt-1 text-muted-foreground">لم تُعد تفاصيل المنشورات لهذه العينة.</p> : <>
      {items.length < result.report.observed && <p className="mt-1 text-xs text-muted-foreground">لا تتوفر تفاصيل كل المنشورات؛ المجاميع كما سُجّلت.</p>}
      <div className="mt-2 space-y-2">
        {auditGroups.map(({ state, label, count }) => {
          const rows = items.filter(item => item.state === state);
          return <details key={state} className="rounded-xl border border-white/10 p-2">
            <summary className="cursor-pointer px-1 font-medium">{`${label}: ${result.report[count]}`}</summary>
            {rows.length ? <ol className="mt-2 space-y-2">{rows.map((item, i) => <AuditItemRow key={`${item.message_id}:${i}`} result={result} item={item} knownState/>)}</ol>
              : <p className="mt-2 px-1 text-xs text-muted-foreground">{result.report[count] > 0 ? "تفاصيل منشورات هذه المجموعة غير متاحة." : "لا منشورات محفوظة في هذه المجموعة."}</p>}
          </details>;
        })}
        {unknown.length > 0 && <details className="rounded-xl border border-white/10 p-2">
          <summary className="cursor-pointer px-1 font-medium">حالة غير معروفة</summary>
          <ol className="mt-2 space-y-2">{unknown.map((item, i) => <AuditItemRow key={`${item.message_id}:${i}`} result={result} item={item} knownState={false}/>)}</ol>
        </details>}
      </div>
    </>}
  </section>;
}

function ClaimComparisons({ result }: { result: PublicChannelAudit }) {
  const byId = new Map(result.items?.map(item => [item.message_id, item]));
  const comparisonRows = Array.from(byId.values()).flatMap(item => {
    const validPost = postId.test(item.message_id);
    const reply = item.linked_message_id;
    const id = reply && postId.test(reply) && reply !== item.message_id ? reply : null;
    return validPost && (id || item.classification === "SUCCESS_CLAIM") ? [{item, id}] : [];
  });
  const hasSavedClassification = result.items?.some(item => item.classification || item.claim_vs_replay);
  return <section aria-labelledby="channel-audit-claim-heading" className="mt-4 border-t border-white/10 pt-3">
    <h4 id="channel-audit-claim-heading" className="font-semibold">{comparisonCopy.heading}</h4>
    {!result.items ? <p className="mt-1 text-muted-foreground">تفاصيل المقارنة لكل منشور غير متاحة لهذه النتيجة.</p>
      : !hasSavedClassification && result.items.length > 0 ? <p className="mt-1 text-muted-foreground">لا تتوفر بيانات تصنيف الادعاءات المحفوظة لهذه العينة.</p>
      : comparisonRows.length === 0 ? <p className="mt-1 text-muted-foreground">لا توجد ادعاءات محفوظة قابلة للعرض في هذه النتيجة.</p>
      : <>
        <p className="mt-1 text-xs text-muted-foreground">تُعرض الادعاءات المحفوظة مع ما ثبت أو تعذّر إثباته في هذه العينة. لا يثبت ذلك عائداً أو أداء القناة.</p>
        <ol className="mt-2 space-y-2">
          {comparisonRows.map(({ item, id }) => {
            const comparison = claimComparison(item, id !== null && byId.has(id));
            const target = item.claimed_target_index;
            const claim = target !== undefined && Number.isSafeInteger(target) && target > 0 ? `ادعاء بلوغ الهدف ${target}`
              : item.classification === "SUCCESS_CLAIM" ? "ادعاء نتيجة دون هدف محدد"
                : item.classification === "UPDATE" ? "تحديث مرتبط بالأصل" : "منشور مرتبط بالأصل";
            return <li key={item.message_id} className="rounded-xl border border-white/10 p-3">
              <h5 className="font-medium">{claim}</h5>
              <p className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
                <AuditPostReference id={item.message_id} label={item.classification === "SUCCESS_CLAIM" ? "منشور الادعاء" : "المنشور المرتبط"} source={item.source_uri} channel={result.link} />
                {id && <AuditPostReference id={id} label={item.claim_unresolved_reason === "ORIGINAL_TERMS_NOT_PROVEN" ? "المنشور المشار إليه" : "المنشور الأصلي"} source={byId.get(id)?.source_uri} channel={result.link} />}
              </p>
              <p className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-xs">
                <AuditEvidenceLink auditId={result.id} messageId={item.message_id} label={`عرض دليل المنشور ${item.message_id} في العينة`} />
                {id && byId.has(id) && <AuditEvidenceLink auditId={result.id} messageId={id} label={item.claim_unresolved_reason === "ORIGINAL_TERMS_NOT_PROVEN" ? `عرض دليل المنشور المشار إليه ${id} في العينة` : `عرض دليل المنشور الأصلي ${id} في العينة`} />}
              </p>
              <p className="mt-2 font-medium">{comparison.label}</p>
              <p className="text-muted-foreground">{comparison.reason}</p>
              {comparison.hitAt && <p className="mt-1 text-xs text-muted-foreground">وقت الإصابة المسجّل: <Stamp value={comparison.hitAt} /></p>}
            </li>;
          })}
        </ol>
      </>}
  </section>;
}

function AuditCoverageCounts({report,compact=false}: {report:PublicChannelAudit["report"];compact?:boolean}) {
  const summary = [["المشاهد",report.observed],["المستبعد",report.excluded],
    ["المقام بعد الاستبعادات",report.coverage_denominator ?? report.denominator],
    ["تغطية المحاكاة",report.coverage.denominator > 0 ? `${report.coverage.numerator} من ${report.coverage.denominator}` : "لا مقام"]] as const;
  const metrics = compact ? summary : [summary[0],summary[2],["المحسوبة",report.calculated ?? report.fully_replayed],summary[1],
    ["غير قابل للتدقيق",report.non_auditable],["قيد المعالجة",report.pending],["محاكاة مكتملة",report.fully_replayed],summary[3]];
  return <dl className={compact ? "grid grid-cols-2 gap-2" : "mt-2 grid grid-cols-2 gap-2 sm:grid-cols-3"}>
    {metrics.map(([label,value]) => <div key={label} className="rounded-lg bg-white/5 px-2 py-2">
      <dt className="text-muted-foreground">{label}</dt><dd className="font-medium"><bdi>{value}</bdi></dd>
    </div>)}
  </dl>;
}

export function ChannelAuditResult({ result }: { result: PublicChannelAudit | ForwardChannelAudit }) {
  const report = result.report;
  const isPublic = result.kind === "PUBLIC_CHANNEL_PREVIEW";
  const acquiring = isPublic && (result.phase === "QUEUED" || result.phase === "READING");
  const summaryPresent = report.sample_outcomes !== null;
  const rejected = isPublic && !active(result.phase) && report.observed === 0;
  const sourceFailure = isPublic && result.phase === "SOURCE_INCOMPLETE"
    ? sourceFailures.get(result.failure ?? "") ?? "لم يسجّل القارئ سبب تعذّر القراءة."
    : null;
  const tallies = (values: Record<string, number>) => Object.entries(values).map(([key, n]) => <li key={key}>{reasons[key] ?? "سبب آخر مسجل"}: {n}</li>);
  return <section id={isPublic ? "public-audit-result" : undefined} aria-labelledby="channel-audit-result-title" className="mt-4 scroll-mt-16 rounded-2xl border border-white/10 bg-slate-950/30 p-4 text-sm">
    <h3 id="channel-audit-result-title" className="text-base font-semibold">{rejected ? "عينة التدقيق غير متاحة" : acquiring ? "حالة التدقيق" : "نتيجة العينة"}</h3>
    {isPublic ? <>
      <p className="mt-2 flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span>إيصال التدقيق: <bdi className="font-semibold">{result.id}</bdi></span>
        <a href={savedAuditPath(result.id)} className="text-cyan-100 underline underline-offset-2">رابط هذه النتيجة المحفوظة</a>
      </p>
      <p className="mt-1 text-muted-foreground">معاينة عامة غير موثقة؛ المحتوى كما ظهر وقت القراءة، وليس تاريخ القناة الكامل أو نص النشر الأصلي المثبت.</p>
      <p className="break-all"><bdi>{result.link}</bdi></p>
      {rejected ? <>
        <p role="status" className="my-2 text-amber-200">{sourceFailure ?? (result.phase === "INTERRUPTED" ? "توقف التدقيق قبل تسجيل عينة قابلة للتحقق." : "لم يُسجّل التدقيق عينة قابلة للتحقق.")} لا مقام ولا تغطية ولا حكم لهذه المحاولة.</p>
        <p>يمكنك اختيار «إعادة توجيه مثبتة» لتدقيق رسالة محفوظة واحدة، لا سجل القناة.</p>
      </> : <>
          <p role="status" className="my-2 text-cyan-100">{phaseCopy[result.phase]}{result.phase !== "QUEUED" && ` شوهد ${result.observed} منشوراً في ${result.pages} صفحات.`}</p>
          <p className="mt-1 text-muted-foreground">{result.max_posts !== null && result.max_pages !== null
            ? `حدود عينة هذا الإيصال المنفّذة فعلاً: حتى ${result.max_posts} منشوراً عبر ${result.max_pages} صفحات${result.read_budget_seconds != null ? ` خلال مهلة قراءة ${result.read_budget_seconds} ثانية` : ""}${result.scope_limits_source === "LEGACY_LINK_ONLY"
              ? "؛ وصل الطلب دون حدود مؤكدة فاقتصر على النطاق القديم المعلن ولم يتسع لحدود اليوم"
              : result.scope_limits_source === "LEGACY_UNRECORDED_RESERVATION"
              ? "؛ حُجز قبل حفظ الحدود فاقتصر تنفيذه على النطاق القديم المعلن ولم يتسع لحدود اليوم"
              : " كما أُكّدت عند إنشائه"}. المقام والتغطية على هذا الأساس.`
            : "حدود عينة هذا الإيصال: غير معروفة؛ لم تُحفظ عند إنشائه، ولا تُستبدل بحدود اليوم."}</p>
          {sourceFailure && <p className="text-amber-200">{sourceFailure} تعرض النتيجة المنشورات المحفوظة فقط.</p>}
        </>}
      {active(result.phase) && result.age_warning && result.age_seconds !== undefined &&
        <p className="mb-2 text-amber-200">مضى {result.age_seconds} ثانية على تسجيل الطلب. قد يبقى العمل جارياً، والحجز ما زال قائماً.</p>}
      {rejected ? null : acquiring ? <p>تظهر أعداد النطاق والمقام بعد تسجيل المنشورات.</p> : <>
        <p>من تاريخ: <Stamp value={result.scope_start} /></p>
        <p>إلى تاريخ: <Stamp value={result.scope_end} /></p>
        <p>وقت قراءة المصدر: <Stamp value={result.observed_at} /></p>
        <p className="mt-2 text-muted-foreground">أساس العينة: النص المتاح من المعاينة وقت القراءة. نافذة المحاكاة {result.window_hours} ساعة من وقت النشر الظاهر، وللهدف النسبي المثبت من التعبئة الفعلية {result.relative_window_minutes ?? channelAuditSimulationWindows.relativeWindowMinutes} دقيقة (16 ساعة و40 دقيقة) لا {result.window_hours} ساعة، دون وسائط أو تصحيحات لاحقة.</p>
        {!result.scope_complete && <p className="text-amber-200">لم يثبت اكتمال نطاق القراءة؛ لا حكم على العينة أو القناة.</p>}
      </>}
      {!rejected && result.limit_reached && <p>بلغت القراءة حدّ العينة الأولى؛ قد توجد منشورات عامة أقدم.</p>}
    </> : <p className="mt-1">إعادة توجيه مثبتة لرسالة واحدة بتاريخ <Stamp value={result.published_at} />؛ لا يشمل سجل القناة. نافذة المحاكاة المسجلة: <Stamp value={result.scope_start} /> إلى <Stamp value={result.scope_end} />.</p>}
    {!acquiring && !rejected && <><p className="mt-3 text-muted-foreground">مقام التغطية هو عناصر هذه القراءة بعد الاستبعادات، والمحسوبة هي المحاكاة المكتملة وحدها؛ لا يختلط المقامان.</p>
    {'ai_cost' in result ? (result.ai_cost ? <p className="mt-1 text-muted-foreground">كلفة قراءة الذكاء المقاسة: أُرسل {result.ai_cost.posts_sent_to_reader} منشوراً إلى القارئ من مقام {result.ai_cost.denominator} (مشاهد {result.ai_cost.observed})، بمجموع {result.ai_cost.reader_sends} إرسالاً وبحد أقصى {result.ai_cost.max_reader_sends_per_post} إرسالات للمنشور الواحد.</p> : <p className="mt-1 text-muted-foreground">كلفة قراءة الذكاء لهذا الإيصال: غير مقاسة؛ لم يُسجّل عدد المنشورات المرسلة إلى القارئ عند إنشائه.</p>) : null}
    <AuditCoverageCounts report={report}/>
    {report.excluded > 0 && <><h4 className="mt-3 font-medium">أسباب الاستبعاد</h4><ul>{tallies(report.exclusion_reasons)}</ul></>}
    {report.non_auditable > 0 && <><h4 className="mt-3 font-medium">لماذا تعذر التدقيق؟</h4>
      <FailureBreakdown breakdown={report.failure_breakdown} legacyReasons={report.non_auditable_reasons} /></>}
    {summaryPresent ? <><h4 className="mt-3 font-medium">نتائج المحاكاة المكتملة في هذه العينة فقط</h4><ul>{tallies(report.sample_outcomes ?? {})}</ul></>
      : <p className="mt-3 text-muted-foreground">{isPublic ? `لا يظهر ملخص أداء قبل اكتمال النطاق وكفاية العينة: ${result.min_sample} محاكاة كاملة على الأقل وتغطية ${result.min_coverage_percent}% من مقام التغطية.` : "هذه نتيجة رسالة واحدة؛ لا يصدر منها ملخص أداء لقناة."}</p>}
    <details className="mt-3"><summary>مصادر الأسعار</summary>
      {result.price_sources.length ? <ul className="mt-1 list-inside list-disc">{result.price_sources.map((source, i) =>
        <li key={i}><bdi>{source.name ?? "غير معلن"}</bdi> · حالة المصدر: {sourceTimingLabel(source.status)} · وقت الجلب: <Stamp value={source.as_of} /></li>)}</ul> : <p>لم يسجل Core مصدر أسعار لهذه النتيجة.</p>}
    </details>
    {isPublic && !active(result.phase) && <ClaimComparisons result={result} />}
    {isPublic && <AuditItemEvidence key={result.id} result={result} />}
    </>}
  </section>;
}

type AuditAvailability = "available" | "closed" | "unknown";
type AuditMode = "public" | "forward";

type AuditHistoryPosition = {account:string;cursors:number[];receiptId?:number;selected?:number[];comparing?:boolean;backToHistory?:boolean};
const compareHeading = "مراجعة تدقيقين محفوظين";
const compareUnavailable = "تعذّر تأكيد الإيصالين لهذا الحساب. لم تُعرض أيّ من القراءتين.";
const freshComparison = {retry:false,gcTime:0,refetchOnMount:"always",refetchOnWindowFocus:"always",refetchOnReconnect:"always"} as const;

function sameTabClick(event: React.MouseEvent<HTMLAnchorElement>) {
  return event.button === 0 && !event.defaultPrevented && !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey;
}

const lostAuditIdentity = (code?: string) => code === "UNAUTHORIZED" || code === "FORBIDDEN";

export function ChannelAuditEntry({ scopeKey, availability, restrictionReason, sourceUri, onUseAsSource, onReadDelivery }: {
  scopeKey: string | undefined;
  availability: AuditAvailability;
  restrictionReason?: string;
  sourceUri: string;
  onUseAsSource: (uri: string) => void;
  onReadDelivery: (publicRef: string) => Promise<CoreAnalystPublicationStatus>;
}) {
  const [mode, setMode] = useState<AuditMode>("public");
  const [previewUri, setPreviewUri] = useState<string | null>(null);
  const savedId = readSavedAuditId(useSearch());
  const [, navigate] = useLocation();
  const canReadAudit = availability === "available" && Boolean(scopeKey);
  const showForward = canReadAudit && mode === "forward";
  // This is same-tab navigation state only. Never serialize it into receipt links.
  const [position,setPosition] = useState<AuditHistoryPosition>();
  const [comparisonLost,setComparisonLost] = useState(false);
  const scopedPosition = canReadAudit && position?.account === scopeKey ? position : undefined;
  const returning = savedId !== undefined && savedId !== null && scopedPosition?.receiptId === savedId;
  const discardPosition = useCallback(() => setPosition(undefined), []);
  const comparisonVisible = scopedPosition?.comparing && scopedPosition.selected?.length === 2;
  const lostPair = Boolean(position?.comparing && !scopedPosition);
  const markRestored = useCallback(() => setPosition(value => value && (value.receiptId !== undefined || value.backToHistory)
    ? {...value,receiptId:undefined,backToHistory:false} : value), []);
  const openReceipt = (event:React.MouseEvent<HTMLAnchorElement>,receiptId:number) => {
    if (!scopedPosition || !sameTabClick(event)) return;
    event.preventDefault();
    setPosition({...scopedPosition,receiptId});
    navigate(savedAuditPath(receiptId));
  };
  const toggleHistory = () => {
    setComparisonLost(false);
    if (scopedPosition) discardPosition();
    else if (scopeKey) setPosition({account:scopeKey,cursors:[]});
  };
  const select = (id:number) => setPosition(current => {
    if (!current || current.account !== scopeKey || current.comparing) return current;
    const selection = current.selected ?? [];
    const selected = selection.includes(id) ? selection.filter(item=>item!==id) : selection.length<2 ? [...selection,id] : selection;
    return {...current,selected};
  });
  useEffect(() => {
    if (lostPair) setComparisonLost(true);
    if (position && (!scopedPosition || (savedId !== undefined && !returning))) discardPosition();
  }, [position, scopedPosition, savedId, returning, discardPosition, lostPair]);
  const chooseMode = (next: AuditMode) => {
    if (next !== mode) setPreviewUri(null);
    if (next === "forward") discardPosition();
    setMode(next);
  };

  return <section dir="rtl" aria-labelledby="channel-audit-entry-title" className="mb-5 rounded-3xl border border-cyan-400/20 bg-cyan-400/[.035] p-4 sm:p-5">
    <h2 id="channel-audit-entry-title" className="text-lg font-semibold">{copy.heading}</h2>
    <p className="mt-1 max-w-3xl text-sm leading-5 text-muted-foreground">الرابط يحدد النطاق فقط. لا يتيح قراءة قناة خاصة، ولا ينشر هذا المسار توصية أو ينفّذ صفقة.</p>
    <ol aria-label="خطوات تدقيق الرابط" className="mt-3 flex flex-wrap gap-x-4 gap-y-2 text-xs text-cyan-100">
      <li>١. لصق الرابط</li><li>٢. معاينة النطاق</li><li>٣. النتيجة وحدودها</li>
    </ol>
    {availability === "closed" ? <p className="mt-3 rounded-lg border border-white/10 px-3 py-2 text-sm text-muted-foreground">تدقيق القنوات العامة غير مفعّل الآن.{restrictionReason ? <> السبب المعلن: {restrictionReason}</> : null} يمكنك معاينة نوع الرابط ومتابعة مسار الاستقبال التاريخي أدناه.</p>
      : !canReadAudit ? <p className="mt-3 text-sm text-muted-foreground">إتاحة عينة القناة غير مؤكدة الآن. يمكنك معاينة نوع الرابط دون بدء تدقيق.</p> : null}
    {comparisonLost || lostPair ? <WorkspaceReadState state="failure" className="mt-3" message="تبدّل الحساب أو تعذّر التحقق منه. لم نعرض المقارنة السابقة."/> : null}
    {savedId === undefined ? <>
      {canReadAudit && !comparisonVisible && <div className="my-3 flex flex-wrap gap-2" role="group" aria-label="مصدر التدقيق">
        <Button variant="outline" type="button" aria-pressed={!showForward} onClick={() => chooseMode("public")}>لصق رابط</Button>
        <Button variant="outline" type="button" aria-pressed={showForward} onClick={() => chooseMode("forward")}>إعادة توجيه مثبتة</Button>
      </div>}
      {!showForward && !comparisonVisible && <ChannelAuditLinkCheck sourceUri={sourceUri} onUseAsSource={onUseAsSource}
        onReadDelivery={onReadDelivery} onPublicPreview={setPreviewUri} />}
      {canReadAudit && scopeKey && !showForward && <SavedAuditHistory key={scopeKey} scopeKey={scopeKey} position={scopedPosition}
        onToggle={toggleHistory} onSelect={select}
        onPage={cursors => setPosition(current => current?.account === scopeKey ? {...current,cursors} : current)}
        onCompare={() => setPosition(current => current?.account === scopeKey && current.selected?.length===2 ? {...current,comparing:true} : current)}
        onCloseCompare={() => setPosition(current => current ? {...current,comparing:false,backToHistory:true,receiptId:undefined} : current)}
        onOpenReceipt={openReceipt} onRestored={markRestored} onIdentityLost={discardPosition} />}
      {canReadAudit && scopeKey && !comparisonVisible && <EnabledChannelAudit scopeKey={scopeKey} mode={showForward ? "forward" : "public"} previewUri={previewUri} />}
    </> : <div className="mt-4 space-y-3">
      {returning ? <a href="/historical" className="text-cyan-100 underline underline-offset-2" onClick={event => {
        if (!sameTabClick(event)) return;
        event.preventDefault();
        navigate("/historical", {replace: true});
      }}>{returning && comparisonVisible ? "العودة إلى نفس المقارنة" : "العودة إلى سجل تدقيقاتي"}</a>
        : <a href="/historical" className="text-cyan-100 underline underline-offset-2">العودة إلى أحدث تدقيق للحساب</a>}
      {canReadAudit && scopeKey && (savedId === null ? <p role="status">{savedAuditUnavailable}</p>
        : <SavedPublicAudit key={`${scopeKey}:${savedId}`} scopeKey={scopeKey} auditId={savedId}
            fromComparison={Boolean(returning && comparisonVisible)} onIdentityLost={discardPosition} />)}
    </div>}
  </section>;
}

type HistoryNavigation = {
  scopeKey: string;
  onPage: (cursors: number[]) => void;
  onOpenReceipt: (event:React.MouseEvent<HTMLAnchorElement>,id:number)=>void;
  onSelect:(id:number)=>void;
  onCompare:()=>void;
  onCloseCompare:()=>void;
  onRestored: () => void;
  onIdentityLost: () => void;
};

function SavedAuditHistory({ position, onToggle, ...navigation }: HistoryNavigation & {
  position: AuditHistoryPosition | undefined; onToggle: () => void;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  const open = Boolean(position);
  const online = usePrivateReadOnline();
  return <section className="mt-4 rounded-2xl border border-white/10 bg-slate-950/30 p-3" aria-labelledby="saved-audit-history-title">
    <h3 id="saved-audit-history-title" tabIndex={-1} ref={heading}>
      <Button type="button" variant="outline" aria-expanded={open} aria-controls="saved-audit-history-content" onClick={onToggle}>
        سجل تدقيقاتي المحفوظة
      </Button>
    </h3>
    <div id="saved-audit-history-content" hidden={!open}>
      {position && (position.comparing && position.selected?.length === 2
        ? online ? <SavedAuditComparison {...navigation} ids={[position.selected[0],position.selected[1]]}/>
          : <div className="mt-3 space-y-2"><WorkspaceReadState state="failure" message="لا اتصال لإعادة قراءة التدقيقين. لم تُعرض أي بيانات سابقة."/>
              <Button variant="outline" onClick={navigation.onCloseCompare}>العودة إلى صفحة السجل</Button></div>
        : <SavedAuditHistoryPage {...navigation} position={position} heading={heading}/>)}
    </div>
  </section>;
}

function SavedAuditHistoryPage({ scopeKey, position, heading, onPage, onOpenReceipt, onRestored, onIdentityLost, onSelect, onCompare }: HistoryNavigation & {
  position: AuditHistoryPosition; heading: React.RefObject<HTMLHeadingElement | null>;
}) {
  const {cursors,receiptId,backToHistory} = position;
  const selected = position.selected ?? [];
  const compareButton = useRef<HTMLButtonElement>(null);
  const beforeId = cursors.at(-1);
  const history = trpc.capitalguard.channelAudit.publicHistory.useQuery({ scopeKey, beforeId }, { retry: false, staleTime: 0, refetchOnWindowFocus: true });
  const denied = lostAuditIdentity(history.error?.data?.code);
  const page = history.isError || history.fetchStatus === "paused" ? null : history.data;
  const failed = page === null;
  useEffect(() => {
    if (denied) onIdentityLost();
  }, [denied, onIdentityLost]);
  useEffect(() => {
    if ((receiptId === undefined && !backToHistory) || denied || (!page && !failed) || history.isFetching) return;
    const anchor = backToHistory ? compareButton.current : page?.audits.some(audit => audit.id === receiptId) ? document.getElementById(`saved-audit-history-receipt-${receiptId}`) : null;
    const target = anchor ?? heading.current;
    target?.focus({preventScroll: true});
    target?.scrollIntoView?.({block: "nearest"});
    onRestored();
  }, [receiptId,backToHistory,denied,page,failed,history.isFetching,heading,onRestored]);
  const previousPage = () => onPage(cursors.slice(0, -1));
  return <div className="mt-3 space-y-3 text-sm">
    {failed ? <p role="status">تعذرت قراءة سجل التدقيق. <button className="underline" type="button" onClick={() => void history.refetch()}>أعد التحقق</button></p>
      : !page ? <p role="status">جارٍ قراءة سجل التدقيق…</p> : <>
      <p className="text-muted-foreground">تدقيقات القنوات العامة لهذا الحساب، من الأحدث إلى الأقدم. حتى <bdi>{page.limit}</bdi> إيصالًا في الصفحة.</p>
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-white/10 p-3">
        <p>اختر إيصالين، حتى من صفحتين مختلفتين. <span aria-live="polite">المحدد: {selected.length} من 2.</span></p>
        <Button ref={compareButton} type="button" variant="outline" disabled={selected.length !== 2 || history.isFetching} onClick={onCompare}>راجع الإيصالين</Button>
      </div>
      {!page.audits.length ? <p role="status">{beforeId === undefined ? "لا توجد تدقيقات لقنوات عامة محفوظة لهذا الحساب." : "لا توجد تدقيقات أقدم متاحة في هذه الصفحة."}</p>
        : <ol className="space-y-2">
          {page.audits.map(audit => <li key={audit.id} className="min-w-0 space-y-1 rounded-xl border border-white/10 p-3">
            <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
              <bdi className="break-all">{audit.link}</bdi>
              <a id={`saved-audit-history-receipt-${audit.id}`} href={savedAuditPath(audit.id)} onClick={event => onOpenReceipt(event, audit.id)}
                className="text-cyan-100 underline underline-offset-2">فتح إيصال التدقيق <bdi>{audit.id}</bdi></a>
            </div>
            <Button type="button" size="sm" variant="outline" aria-pressed={selected.includes(audit.id)}
              disabled={history.isFetching || (selected.length === 2 && !selected.includes(audit.id))} onClick={() => onSelect(audit.id)}>
              {selected.includes(audit.id) ? `أزل الإيصال ${audit.id} من المقارنة` : `اختر الإيصال ${audit.id} للمقارنة`}
            </Button>
            <p className="text-muted-foreground">{phaseCopy[audit.phase]}</p>
            <p>{audit.observed_at === null ? "لم يُسجّل وقت القراءة بعد." : <>وقت قراءة المصدر: <Stamp value={audit.observed_at} /></>}</p>
            {audit.coverage === null ? <p>لم يُسجّل مقام أو تغطية لهذه المحاولة.</p>
              : <dl className="flex flex-wrap gap-x-4 gap-y-1">
                <div><dt className="inline text-muted-foreground">مقام التغطية: </dt><dd className="inline"><bdi>{audit.coverage_denominator}</bdi></dd></div>
                <div><dt className="inline text-muted-foreground">تغطية المحاكاة: </dt><dd className="inline"><bdi>{audit.coverage.denominator > 0 ? `${audit.coverage.numerator} من ${audit.coverage.denominator}` : "لا مقام"}</bdi></dd></div>
              </dl>}
            <HistoryFailureSummary breakdown={audit.failure_breakdown} />
          </li>)}
        </ol>}
    </>}
    {(beforeId !== undefined || page?.next_before_id != null) && <nav className="flex flex-wrap gap-2" aria-label="صفحات سجل التدقيق">
      {beforeId !== undefined && <Button type="button" variant="outline" onClick={previousPage}>العودة إلى الصفحة السابقة</Button>}
      {page?.next_before_id != null && <Button type="button" variant="outline" onClick={() => {
        const next = page.next_before_id;
        if (next !== null) onPage([...cursors, next]);
      }}>عرض التدقيقات الأقدم</Button>}
    </nav>}
  </div>;
}

export function comparableAuditPair(a:PublicChannelAudit,b:PublicChannelAudit) {
  const bounds = (audit:PublicChannelAudit) => recordedUtcTimestamp(audit.scope_start) !== null
    && recordedUtcTimestamp(audit.scope_end) !== null && Date.parse(audit.scope_start!) <= Date.parse(audit.scope_end!);
  const sufficient = (audit:PublicChannelAudit) => audit.phase === "FINISHED" && audit.scope_complete
    && audit.report.pending === 0 && audit.report.coverage.denominator > 0 && audit.report.sample_outcomes !== null;
  if (a.limit_reached || b.limit_reached) {
    return "لا قراءة أداء مشتركة: إحدى القراءتين بلغت حدّ العينة، وقد توجد منشورات أقدم.";
  }
  if (!bounds(a) || !bounds(b)) return "لا قراءة أداء مشتركة: حدود الفترة غير مثبتة في أحد الإيصالين.";
  if (!sufficient(a) || !sufficient(b)) return "لا قراءة أداء مشتركة: إحدى العينتين لا تعرض ملخص أداء مؤهلًا.";
  if (a.max_posts === null || a.max_pages === null || a.read_budget_seconds == null
      || b.max_posts === null || b.max_pages === null || b.read_budget_seconds == null) {
    return "حدود عينة أحد الإيصالين غير معروفة؛ لم تُحفظ عند إنشائه، لذلك لا قراءة أداء مشتركة. اقرأ كل عينة مستقلة.";
  }
  if (a.scope_start !== b.scope_start || a.scope_end !== b.scope_end || a.window_hours !== b.window_hours
      || (a.relative_window_minutes ?? channelAuditSimulationWindows.relativeWindowMinutes)
        !== (b.relative_window_minutes ?? channelAuditSimulationWindows.relativeWindowMinutes)
      || a.min_sample !== b.min_sample || a.min_coverage_percent !== b.min_coverage_percent
      || a.max_pages !== b.max_pages || a.max_posts !== b.max_posts
      || a.read_budget_seconds !== b.read_budget_seconds) {
    return "تختلف حدود العينتين أو شروط القياس، لذلك لا قراءة أداء مشتركة. اقرأ كل عينة مستقلة.";
  }
  return "تطابق الإطار المسجّل وشروطه، وكل عينة مؤهلة لقراءة نتائجها من إيصالها. لا ترتيب للقنوات هنا.";
}

function SavedAuditComparison({ids,scopeKey,onOpenReceipt,onCloseCompare}: HistoryNavigation & {ids:[number,number]}) {
  const first = trpc.capitalguard.channelAudit.publicStatus.useQuery({scopeKey,auditId:ids[0],compareSaved:true},freshComparison);
  const second = trpc.capitalguard.channelAudit.publicStatus.useQuery({scopeKey,auditId:ids[1],compareSaved:true},freshComparison);
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {heading.current?.focus();},[]);
  const waiting = first.isFetching || second.isFetching || first.isPending || second.isPending;
  const failed = first.isError || second.isError;
  const ready = hasFreshAnalystAuthorization(true,first) && hasFreshAnalystAuthorization(true,second)
    && first.data?.authorization?.scopeKey === scopeKey && second.data?.authorization?.scopeKey === scopeKey
    && first.data.authorization.auditId === ids[0] && second.data.authorization.auditId === ids[1]
    && first.data.audit?.id === ids[0] && second.data.audit?.id === ids[1];
  const a = ready ? first.data?.audit : null;
  const b = ready ? second.data?.audit : null;
  const retry = () => {void first.refetch({cancelRefetch:false});void second.refetch({cancelRefetch:false});};
  return <section className="mt-4 space-y-3 text-sm" aria-labelledby="saved-audit-comparison-title">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 id="saved-audit-comparison-title" ref={heading} tabIndex={-1} className="text-base font-semibold">{compareHeading}</h3>
      <Button type="button" variant="outline" className="min-h-11" onClick={onCloseCompare}>العودة إلى صفحة السجل</Button>
    </div>
    {failed ? <WorkspaceReadState state="failure" message={compareUnavailable} onRetry={waiting ? undefined : retry}/>
      : waiting ? <WorkspaceReadState state="loading" message="جارٍ إعادة التحقق من الإيصالين المحفوظين…"/>
      : !a || !b ? <WorkspaceReadState state="failure" message={compareUnavailable} onRetry={retry}/>
      : <>
        <p className="text-muted-foreground">لكل إيصال عينته المسجّلة من المعاينة العامة، لا تاريخ القناة كله. لم نبدأ أي تدقيق جديد، ولا نرتب القنوات.</p>
        <div className="rounded-xl border border-cyan-400/20 bg-cyan-400/[.04] p-3" role="status">{comparableAuditPair(a,b)}</div>
        <div className="grid gap-3 lg:grid-cols-2">{[a,b].map((audit,index) => {
          const report = audit.report;
          const visibleCounts = audit.phase !== "QUEUED" && audit.phase !== "READING" && report.observed > 0;
          return <article key={audit.id} aria-label={index === 0 ? "الإيصال الأول" : "الإيصال الثاني"} className="min-w-0 space-y-2 rounded-xl border border-white/10 bg-slate-950/45 p-4">
            <h4 className="font-semibold">{index === 0 ? "الإيصال الأول" : "الإيصال الثاني"} · <bdi>{audit.id}</bdi></h4>
            <p className="break-all"><bdi>{audit.link}</bdi></p>
            <p className="text-muted-foreground">{phaseCopy[audit.phase]}</p>
            <dl className="grid gap-1 text-xs text-muted-foreground">
              {([["بداية العينة",audit.scope_start],["نهاية العينة",audit.scope_end],["وقت قراءة المصدر",audit.observed_at]] as const).map(([label,value]) =>
                <div key={label} className="flex flex-wrap gap-x-2"><dt>{label}:</dt><dd><bdi>{recordedUtcTimestamp(value) ?? "غير متاح"}</bdi></dd></div>)}
            </dl>
            <p>نافذة المحاكاة من وقت النشر: <bdi>{audit.window_hours}</bdi> ساعة، وللهدف النسبي المثبت من التعبئة الفعلية <bdi>{audit.relative_window_minutes ?? channelAuditSimulationWindows.relativeWindowMinutes}</bdi> دقيقة (16 ساعة و40 دقيقة) لا <bdi>{audit.window_hours}</bdi> ساعة.</p>
            {audit.limit_reached ? <p className="text-amber-200">بلغت القراءة حدّ العينة؛ قد توجد منشورات أقدم.</p> : null}
            <details className="text-xs text-muted-foreground"><summary className="py-1">حدود العينة وشروطها</summary>
              <p>{audit.max_posts !== null && audit.max_pages !== null
                ? `حتى ${audit.max_posts} منشورًا في ${audit.max_pages} صفحات كما سُجّلت عند إنشاء الإيصال.`
                : "حدود العينة غير معروفة؛ لم تُحفظ عند إنشاء هذا الإيصال."} لقراءة نتائج العينة: {audit.min_sample} محاكاة كاملة وتغطية {audit.min_coverage_percent}% على الأقل.</p>
            </details>
            {visibleCounts ? <AuditCoverageCounts report={report} compact/> : <p>لا مقام أو تغطية قابلة للعرض في هذه القراءة.</p>}
            <Button type="button" asChild variant="outline" className="min-h-11"><a href={savedAuditPath(audit.id)}
              onClick={event=>onOpenReceipt(event,audit.id)}>فتح دليل الإيصال <bdi>{audit.id}</bdi></a></Button>
          </article>;
        })}</div>
      </>}
  </section>;
}

// Reading a pinned receipt cannot start or unblock a new audit. All starts and
// their latest/active guard stay in the existing unpinned journey.
function SavedPublicAudit(props: {scopeKey:string;auditId:number;fromComparison:boolean;onIdentityLost:()=>void}) {
  const online = usePrivateReadOnline();
  return props.fromComparison && !online
    ? <WorkspaceReadState state="failure" message="لا اتصال لإعادة قراءة إيصال التدقيق. لم تُعرض بيانات سابقة."/>
    : <SavedPublicAuditRead {...props}/>;
}

function SavedPublicAuditRead({scopeKey,auditId,onIdentityLost,fromComparison}: {
  scopeKey:string;auditId:number;fromComparison:boolean;onIdentityLost:()=>void;
}) {
  const status = trpc.capitalguard.channelAudit.publicStatus.useQuery(fromComparison ? {scopeKey,auditId,comparisonEvidence:true} : {scopeKey,auditId}, {
    retry:false,staleTime:0,...(fromComparison ? freshComparison : {}),
    refetchInterval: query => !fromComparison && active(query.state.data?.audit?.phase) ? 4000 : false,
  });
  const denied = lostAuditIdentity(status.error?.data?.code);
  useEffect(() => {
    if (denied && !fromComparison) onIdentityLost();
  }, [denied, fromComparison, onIdentityLost]);
  const paused = status.fetchStatus === "paused";
  const audit = status.data?.audit;
  const auth = status.data?.authorization;
  const fresh = !fromComparison || (hasFreshAnalystAuthorization(true,status) && auth?.scopeKey === scopeKey && auth.auditId === auditId);
  const exact = fresh && !status.isError && !paused && audit?.id === auditId ? audit : null;
  const [hash, setHash] = useState(() => window.location.hash);
  const revealed = useRef<{ hash: string; node: HTMLElement } | undefined>(undefined);

  useEffect(() => {
    const readHash = () => setHash(window.location.hash);
    window.addEventListener("hashchange", readHash);
    return () => window.removeEventListener("hashchange", readHash);
  }, []);
  useEffect(() => {
    if (revealed.current?.hash !== hash) revealed.current = undefined;
    if (!exact) return;
    const match = /^#audit-([1-9][0-9]*)-post-([1-9][0-9]{0,18})$/.exec(hash);
    const renderedId = match?.[1] === String(auditId) ? evidenceId(auditId, match[2]) : hash === "#public-audit-result" ? hash.slice(1) : null;
    const target = renderedId ? document.getElementById(renderedId) : null;
    if (!target || revealed.current?.node === target) return;
    revealed.current = { hash, node: target };
    if (match) {
      const group = target.closest("details");
      const evidence = target.querySelector("details");
      if (group) group.open = true;
      if (evidence) evidence.open = true;
      target.focus({ preventScroll: true });
    }
    target.scrollIntoView?.({ block: "start" });
  }, [auditId, exact, hash]);

  if (exact) return <ChannelAuditResult result={exact} />;
  if (fromComparison && status.isFetching) return <WorkspaceReadState state="loading" message="جارٍ إعادة التحقق من الإيصال المأذون…"/>;
  if (status.error?.data?.code === "NOT_FOUND" || (!status.isError && !paused && status.data && !audit))
    return <p role="status">{savedAuditUnavailable}</p>;
  if (status.isError || paused || audit) return <p role="status">تعذرت قراءة نتيجة التدقيق المحددة. <button className="underline" type="button" onClick={() => void status.refetch()}>أعد التحقق</button></p>;
  return <p role="status">جارٍ قراءة نتيجة التدقيق المحددة…</p>;
}

// Never mount the audit RPC hooks when the existing Historical read does not confirm access.
function EnabledChannelAudit({ scopeKey, mode, previewUri }: { scopeKey: string; mode: AuditMode; previewUri: string | null }) {
  const [requested, setRequested] = useState<{ id: number; link: string }>();
  const [receiptId, setReceiptId] = useState(0);
  const [error, setError] = useState<{link: string; message: string} | null>(null);
  const submitting = useRef(false);
  const start = trpc.capitalguard.channelAudit.start.useMutation();
  const status = trpc.capitalguard.channelAudit.publicStatus.useQuery({ scopeKey, auditId: requested?.id }, {
    enabled: mode === "public", retry: false, staleTime: 0,
    refetchInterval: query => active(query.state.data?.audit?.phase) ? 4000 : false,
  });
  const list = trpc.capitalguard.channelAudit.forwardList.useQuery({ scopeKey }, { enabled: mode === "forward", retry: false, refetchOnWindowFocus: true });
  const forward = trpc.capitalguard.channelAudit.forwardStatus.useQuery({ scopeKey, receiptId }, {
    enabled: mode === "forward" && receiptId > 0, retry: false, refetchOnWindowFocus: true,
  });
  const rawAudit = status.isError || status.fetchStatus === "paused" ? null : status.data?.audit;
  const audit = !requested || (rawAudit?.id === requested.id && rawAudit?.link === requested.link) ? rawAudit : null;
  const ready = Boolean(previewUri && status.data && !status.isError && status.fetchStatus !== "paused"
    && !status.isPending && !status.isFetching && !start.isPending && !active(rawAudit?.phase) && (!requested || audit));
  const submit = async () => {
    if (!previewUri || !ready || submitting.current) return;
    submitting.current = true;
    setError(null);
    try {
      const saved = await start.mutateAsync({ link: previewUri, scopeLimits: channelAuditScopeLimits });
      setRequested({id: saved.id, link: previewUri});
    } catch (err) {
      const code = (err as { data?: { code?: string } } | null)?.data?.code;
      const declared = err instanceof Error && err.message.trim() ? err.message : undefined;
      const message = code === "FORBIDDEN" && declared ? declared
        : code === "TOO_MANY_REQUESTS"
        ? declared ?? "هناك تدقيق جارٍ أو بدأ تدقيق مؤخراً. تحقق من آخر نتيجة قبل المحاولة مجدداً."
        : "تعذر تأكيد بدء الطلب. تحقق من آخر نتيجة محفوظة قبل المحاولة مجدداً.";
      setError({ link: previewUri, message });
      setRequested(undefined);
      void status.refetch();
    } finally {
      submitting.current = false;
    }
  };

  return <div className="mt-4 space-y-3">
    {mode === "public" ? <>
      {previewUri && <div className="flex flex-wrap items-center gap-2" aria-label="تأكيد النطاق المعروض">
        <Button type="button" disabled={!ready} onClick={() => void submit()}>{start.isPending ? "جارٍ تسجيل الطلب…" : "ابدأ تدقيق هذه العينة"}</Button>
        {active(rawAudit?.phase) ? <p className="text-xs text-muted-foreground">هناك عينة قيد التدقيق؛ لا يمكن بدء عينة أخرى الآن.</p> : null}
      </div>}
      {error && error.link === previewUri && <p role="alert">{error.message}</p>}
      {(status.isError || status.fetchStatus === "paused") ? <p role="status">{status.error?.data?.code === "FORBIDDEN" && status.error.message.trim() ? <>تدقيق القنوات العامة غير مفعّل الآن. السبب المعلن: {status.error.message} </> : <>نتيجة عينة القناة غير متاحة حالياً. </>}<button className="underline" type="button" onClick={() => void status.refetch()}>أعد التحقق</button></p>
        : !audit && status.isPending ? <p role="status">جارٍ التحقق من تدقيق محفوظ…</p>
        : requested && !audit ? <p role="status">لم يصل بعد سجل مؤكد لهذا الطلب؛ لا تعرض الصفحة نتيجة بديلة. <button className="underline" type="button" onClick={() => void status.refetch()}>أعد التحقق</button></p>
        : null}
      {audit && <>
        {previewUri !== audit.link ? <p className="text-sm text-muted-foreground">هذه عينة محفوظة من طلب سابق{previewUri ? "، وليست نتيجة الرابط الذي تعاينه" : ""}.</p> : null}
        <ChannelAuditResult result={audit} />
      </>}
    </> : <>
      <p className="text-sm text-muted-foreground">أعد توجيه منشور القناة إلى بوت CapitalGuard من مسار الاستقبال الحالي في Telegram، ثم اختر الإيصال. النطاق رسالة مثبتة واحدة، لا طلب لسجل القناة أو قراءة لرابط خاص.</p>
      {list.isError || list.fetchStatus === "paused" ? <p role="status">تعذرت قراءة إعادات التوجيه المحفوظة.</p> : list.isPending ? <p role="status">جارٍ قراءة إعادات التوجيه…</p> : <>
        <label className="block text-sm">رسالة محفوظة
          <select className="mt-1 block w-full rounded-xl border border-white/10 bg-slate-950/70 p-2" value={receiptId} onChange={e => setReceiptId(Number(e.target.value))}>
            <option value={0}>اختر رسالة من إعادات التوجيه</option>
            {(list.data?.forwards ?? []).map(item => <option key={item.id} value={item.id}>رسالة {item.id} ({new Date(item.published_at).toLocaleDateString("en-GB", {timeZone: "Asia/Aden"})})</option>)}
          </select>
        </label>
        {!list.data?.forwards.length && <p role="status">لا توجد إعادة توجيه مثبتة محفوظة لهذا الحساب.</p>}
      </>}
      {receiptId > 0 && (forward.isError || forward.fetchStatus === "paused" ? <p role="status">تعذر تحميل نتيجة الرسالة المحددة.</p> : forward.data ? <ChannelAuditResult result={forward.data.forward} /> : <p role="status">جارٍ قراءة نتيجة الرسالة…</p>)}
    </>}
  </div>;
}
