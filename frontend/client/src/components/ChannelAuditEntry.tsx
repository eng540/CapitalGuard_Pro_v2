import React, { useState } from "react";
import { Button } from "@/components/ui/button";
import { trpc } from "@/lib/trpc";
import { inspectTelegramAuditLink } from "@/lib/telegram-audit-link";
import type { ForwardChannelAudit, PublicChannelAudit } from "../../../server/channel-audit";

const active = (phase?: string) => phase === "QUEUED" || phase === "READING" || phase === "PROCESSING";
const phaseCopy = {
  QUEUED: "تم تسجيل الطلب؛ لم تبدأ القراءة بعد.",
  READING: "جارٍ قراءة المعاينة العامة.",
  PROCESSING: "جارٍ استخراج التوصيات ومحاكاتها في Core.",
  FINISHED: "اكتملت معالجة العينة المحددة.",
  SOURCE_INCOMPLETE: "تعذّر إكمال قراءة النطاق. هذه نتيجة جزئية ولا يظهر منها حكم.",
  INTERRUPTED: "توقف التدقيق قبل اكتماله. تعرض الصفحة ما حُفظ فقط.",
} as const;
const reasons: Record<string, string> = {
  REPOST_OUTSIDE_SCOPE: "إعادة نشر خارج النطاق", DUPLICATE_TEXT: "نص مطابق مكرر",
  ANALYSIS_WITHOUT_NUMBERS: "تحليل بلا أرقام", SUCCESS_CLAIM: "منشور يروي نتيجة سابقة",
  EDIT_MARKER_VISIBLE: "تعديل ظاهر في Telegram", TEXT_OR_TIMESTAMP_UNAVAILABLE: "نص أو وقت نشر غير متاح",
  HISTORICAL_WINDOW_NOT_FINISHED: "لم تكتمل نافذة المحاكاة بعد", AUDIT_TIME_BUDGET: "انتهت مهلة التدقيق",
  EXTRACTION_RATE_LIMITED: "بلغ القارئ حد المعدل", EXTRACTION_UNAVAILABLE: "القارئ غير متاح",
  STANDALONE_LEVELS_NOT_PROVEN: "تعذر إثبات مستويات توصية مستقلة",
  REPLAY_GATE_BLOCKED: "لم يجتز شروط المحاكاة", CORE_REPLAY_UNAVAILABLE: "تعذرت محاكاة Core",
  REPLAY_NOT_FULLY_RESOLVED: "بيانات أو نتيجة المحاكاة غير مكتملة", NO_REPLAY_RECORDED: "لا توجد محاكاة مسجلة",
  CLOSED_STOP: "أُغلقت عند الوقف", CLOSED_TARGETS: "أُغلقت عند الأهداف", FINAL_CLOSE: "إغلاق نهائي مسجل",
  NOT_ACTIVATED: "لم يتفعّل الدخول",
};

function Stamp({ value }: { value: string | null }) {
  if (!value) return <>غير متاح</>;
  const date = new Date(value);
  if (!Number.isFinite(date.valueOf())) return <>غير متاح</>;
  return <time dateTime={value}>{date.toLocaleString("ar-SA-u-ca-gregory", {timeZone: "UTC", dateStyle: "medium", timeStyle: "short"})} UTC</time>;
}

export function ChannelAuditResult({ result }: { result: PublicChannelAudit | ForwardChannelAudit }) {
  const report = result.report;
  const isPublic = result.kind === "PUBLIC_CHANNEL_PREVIEW";
  const acquiring = isPublic && (result.phase === "QUEUED" || result.phase === "READING");
  const summaryPresent = report.sample_outcomes !== null;
  const tallies = (values: Record<string, number>) => Object.entries(values).map(([key, n]) => <li key={key}>{reasons[key] ?? "سبب آخر مسجل"}: {n}</li>);
  return <section aria-labelledby="channel-audit-result-title" className="mt-4 rounded-2xl border border-white/10 bg-slate-950/30 p-4 text-sm">
    <h3 id="channel-audit-result-title" className="text-base font-semibold">{acquiring ? "حالة التدقيق" : "نتيجة العينة"}</h3>
    {isPublic ? <>
      <p className="mt-1 text-muted-foreground">معاينة عامة غير موثقة؛ المحتوى كما ظهر وقت القراءة، وليس تاريخ القناة الكامل أو نص النشر الأصلي المثبت.</p>
      <p className="break-all"><bdi>{result.link}</bdi></p>
      <p role="status" className="my-2 text-cyan-100">{phaseCopy[result.phase]} شوهد {result.observed} منشوراً في {result.pages} من {result.max_pages} صفحات.{!acquiring && ` عولج ${report.observed - report.pending} من ${report.observed} عنصر مُسجّل.`}</p>
      {active(result.phase) && result.age_warning && result.age_seconds !== undefined &&
        <p className="mb-2 text-amber-200">مضى {Math.floor(result.age_seconds / 60)} دقيقة على تسجيل الطلب. قد يبقى العمل جارياً، والحجز ما زال قائماً.</p>}
      {acquiring ? <p>تظهر أعداد النطاق والمقام بعد تسجيل المنشورات.</p> : <>
        <p>من تاريخ: <Stamp value={result.scope_start} /></p>
        <p>إلى تاريخ: <Stamp value={result.scope_end} /></p>
        <p>وقت قراءة المصدر: <Stamp value={result.observed_at} /></p>
      </>}
      {result.limit_reached && <p>بلغت القراءة حدّ العينة الأولى؛ قد توجد منشورات عامة أقدم.</p>}
    </> : <p className="mt-1">إعادة توجيه مثبتة لرسالة واحدة بتاريخ <Stamp value={result.published_at} />؛ لا يشمل سجل القناة. نافذة المحاكاة المسجلة: <Stamp value={result.scope_start} /> إلى <Stamp value={result.scope_end} />.</p>}
    {!acquiring && <><dl className="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-3">
      {[["المشاهد",report.observed],["المقام بعد الاستبعادات",report.denominator],["المستبعد",report.excluded],
        ["غير قابل للتدقيق",report.non_auditable],["قيد المعالجة",report.pending],["تغطية المحاكاة",report.denominator > 0 ? `${report.coverage.numerator} / ${report.coverage.denominator}` : "لا مقام"]].map(([label, value]) =>
        <div key={label} className="rounded-lg bg-white/5 px-2 py-2"><dt className="text-muted-foreground">{label}</dt><dd className="font-medium"><bdi>{value}</bdi></dd></div>)}
    </dl>
    {report.excluded > 0 && <><h4 className="mt-3 font-medium">أسباب الاستبعاد</h4><ul>{tallies(report.exclusion_reasons)}</ul></>}
    {report.non_auditable > 0 && <><h4 className="mt-3 font-medium">لماذا تعذر التدقيق؟</h4><ul>{tallies(report.non_auditable_reasons)}</ul></>}
    {summaryPresent ? <><h4 className="mt-3 font-medium">نتائج المحاكاة المكتملة في هذه العينة فقط</h4><ul>{tallies(report.sample_outcomes ?? {})}</ul></>
      : <p className="mt-3 text-muted-foreground">لا يظهر ملخص أداء قبل اكتمال النطاق وكفاية العينة{isPublic ? `: ${result.min_sample} محاكاة كاملة على الأقل وتغطية ${result.min_coverage_percent}٪ من المقام.` : "."}</p>}
    <details className="mt-3"><summary>مصادر الأسعار من Core</summary>
      {result.price_sources.length ? <ul className="mt-1 list-inside list-disc">{result.price_sources.map((source, i) =>
        <li key={i}><bdi>{source.name ?? "غير معلن"}</bdi> · حالة المصدر: {source.status === "UNVERIFIABLE" ? "غير متحقق زمنياً" : source.status === "VERIFIED" ? "متحقق" : source.status === "UNAVAILABLE" ? "غير متاح" : <bdi>{source.status}</bdi>} · وقت الجلب: <Stamp value={source.as_of} /></li>)}</ul> : <p>لم يسجل Core مصدر أسعار لهذه النتيجة.</p>}
    </details></>}
  </section>;
}

export function ChannelAuditEntry({ scopeKey }: { scopeKey: string }) {
  const [mode, setMode] = useState<"public" | "forward">("public");
  const [link, setLink] = useState("");
  const [id, setId] = useState<number>();
  const [receiptId, setReceiptId] = useState(0);
  const [error, setError] = useState("");
  const start = trpc.capitalguard.channelAudit.start.useMutation();
  const status = trpc.capitalguard.channelAudit.publicStatus.useQuery({ scopeKey, auditId: id }, {
    enabled: mode === "public", retry: false, staleTime: 0,
    refetchInterval: query => active(query.state.data?.audit?.phase) ? 4000 : false,
  });
  const list = trpc.capitalguard.channelAudit.forwardList.useQuery({ scopeKey }, { enabled: mode === "forward", retry: false });
  const forward = trpc.capitalguard.channelAudit.forwardStatus.useQuery({ scopeKey, receiptId }, {
    enabled: mode === "forward" && receiptId > 0, retry: false,
  });
  const audit = status.isError ? null : status.data?.audit;
  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    setError("");
    if (start.isPending || active(audit?.phase) || status.isPending || status.isError) return;
    const inspected = inspectTelegramAuditLink(link);
    if (inspected.kind !== "public-profile") {setError("ألصق رابط صفحة قناة عامة، وليس رابط منشور أو دعوة خاصة."); return;}
    try {
      const saved = await start.mutateAsync({ link: inspected.uri });
      setId(saved.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : "تعذر تأكيد بدء الطلب. تحقق من آخر نتيجة محفوظة.");
      setId(undefined);
      void status.refetch();
    }
  };
  return <section aria-labelledby="channel-audit-entry-title" className="mb-5 rounded-3xl border border-cyan-400/20 bg-cyan-400/[.035] p-4 sm:p-5">
    <h2 id="channel-audit-entry-title" className="text-lg font-semibold">تدقيق عينة من قناة Telegram</h2>
    <p className="mt-1 text-sm text-muted-foreground">تدقيق تاريخي خاص بك؛ لا ينشر توصية ولا يرتب القناة ولا ينفذ صفقة.</p>
    <div className="my-3 flex flex-wrap gap-2" role="group" aria-label="مصدر التدقيق">
      <Button variant="outline" type="button" aria-pressed={mode === "public"} onClick={() => setMode("public")}>رابط قناة عامة</Button>
      <Button variant="outline" type="button" aria-pressed={mode === "forward"} onClick={() => setMode("forward")}>إعادة توجيه مثبتة</Button>
    </div>
    {mode === "public" ? <>
      <p className="text-sm text-muted-foreground">العينة الأولى: حتى {audit?.max_posts ?? 60} منشوراً ظاهراً عبر {audit?.max_pages ?? 3} صفحات. نحاكي مستويات الدخول والوقف والأهداف للتوصية المستقلة لمدة {audit?.window_hours ?? 24} ساعة من وقت النشر الظاهر. لا نقرأ ملفات الوسائط أو تعديلات الصفقة اللاحقة، ولا نفتح القنوات الخاصة.</p>
      <form onSubmit={submit} className="mt-3 flex flex-col gap-2 sm:flex-row sm:items-end">
        <label className="flex-1 text-sm">رابط صفحة القناة
          <input type="text" inputMode="url" autoComplete="off" dir="ltr" placeholder="https://t.me/…" maxLength={250}
            className="mt-1 w-full rounded-xl border border-white/10 bg-slate-950/70 px-3 py-2" value={link} onChange={e => { setLink(e.target.value); setError(""); }} />
        </label>
        <Button type="submit" disabled={!link.trim() || start.isPending || active(audit?.phase) || status.isError || status.isPending}>{start.isPending ? "جارٍ تسجيل الطلب…" : "ابدأ التدقيق"}</Button>
      </form>
      {error && <p role="alert" className="mt-2">{error}</p>}
      {status.isError && <p role="status" className="mt-2">التدقيق غير متاح حالياً. <button className="underline" type="button" onClick={() => void status.refetch()}>أعد التحقق</button></p>}
      {!audit && status.isPending && !status.isError && <p role="status" className="mt-2">جارٍ التحقق من آخر تدقيق محفوظ…</p>}
      {audit && <ChannelAuditResult result={audit} />}
    </> : <>
      <p className="text-sm text-muted-foreground">أعد توجيه منشور القناة إلى بوت CapitalGuard عبر مسار الاستقبال الحالي في Telegram، ثم اختره هنا. يعرض هذا الخيار محاكاة الرسالة إن كانت مسجلة، ولا يطلب سجل القناة أو يقرأ رابطاً خاصاً.</p>
      {list.isError ? <p role="status">تعذرت قراءة إعادات التوجيه المحفوظة.</p> : list.isPending ? <p role="status">جارٍ قراءة إعادات التوجيه…</p> : <>
        <label className="mt-3 block text-sm">رسالة محفوظة
          <select className="mt-1 block w-full rounded-xl border border-white/10 bg-slate-950/70 p-2" value={receiptId} onChange={e => setReceiptId(Number(e.target.value))}>
            <option value={0}>اختر رسالة من إعادات التوجيه</option>
            {(list.data?.forwards ?? []).map(item => <option key={item.id} value={item.id}>رسالة {item.id} ({new Date(item.published_at).toLocaleDateString("ar-SA-u-ca-gregory", {timeZone: "UTC"})})</option>)}
          </select>
        </label>
        {!list.data?.forwards.length && <p role="status">لا توجد إعادة توجيه مثبتة محفوظة لهذا الحساب.</p>}
      </>}
      {receiptId > 0 && (forward.isError ? <p role="status">تعذر تحميل نتيجة الرسالة المحددة.</p> : forward.data ? <ChannelAuditResult result={forward.data.forward} /> : <p role="status">جارٍ قراءة نتيجة الرسالة…</p>)}
    </>}
  </section>;
}
