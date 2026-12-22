import React, { useRef, useState, type FormEvent } from "react";
import { channelAuditCopy as copy } from "@shared/arabic-user-copy.generated";
import { channelAuditRateLimits, channelAuditScopeLimits, channelAuditSimulationWindows } from "@shared/channel-audit-limits.generated";
import { inspectTelegramAuditLink, telegramPostIDs, type TelegramAuditLink } from "@/lib/telegram-audit-link";
import { Button } from "@/components/ui/button";
import type { CoreAnalystPublicationStatus } from "../../../server/core-adapter";

export function ChannelAuditLinkCheck({ sourceUri, onUseAsSource, onReadDelivery, onPublicPreview }: {
  sourceUri: string;
  onUseAsSource: (uri: string) => void;
  onReadDelivery: (publicRef: string) => Promise<CoreAnalystPublicationStatus>;
  onPublicPreview: (uri: string | null) => void;
}) {
  const [value, setValue] = useState("");
  const [result, setResult] = useState<TelegramAuditLink | null>(null);
  const [post, setPost] = useState<ReturnType<typeof telegramPostIDs>>(null);
  const [reference, setReference] = useState("");
  const [audit, setAudit] = useState<keyof typeof copy.deliveryAuditStates | "pending" | null>(null);
  const request = useRef(0);
  const resetAudit = () => { request.current++; setAudit(null); };
  const supported = result?.kind === "public-profile" || result?.kind === "public-post";
  const sourceAdded = supported && result.uri === sourceUri;
  const feedback = result?.kind === "invalid" ? copy.invalidLink : result?.kind === "private" ? copy.privateLink : null;

  const check = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const inspected = inspectTelegramAuditLink(value);
    resetAudit();
    setResult(inspected);
    onPublicPreview(inspected.kind === "public-profile" ? inspected.uri : null);
    setPost(inspected.kind === "private" ? telegramPostIDs(value) : null);
    // Do not transfer invite tokens or private post identifiers into the intake form.
    if (inspected.kind === "private") setValue("");
  };

  const auditDelivery = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const publicRef = reference.trim();
    const attempt = ++request.current;
    if (!post || !publicRef) {
      setAudit("unavailable");
      return;
    }
    if (!/^REC-[a-z0-9-]{1,75}$/i.test(publicRef)) {
      setReference("");
      setAudit("unavailable");
      return;
    }
    setAudit("pending");
    try {
      const read = await onReadDelivery(publicRef);
      if (attempt !== request.current) return;
      const evidence = read?.publication?.link_evidence;
      const verdict = evidence?.post_audit;
      if (read?.public_ref !== publicRef || !Array.isArray(evidence?.matched) || !Array.isArray(evidence?.conflicting_channel_ids)
        || !Array.isArray(verdict?.edited) || typeof verdict?.complete !== "boolean"
        || evidence.conflicting_channel_ids.includes(post.channel_id)) {
        setAudit("unavailable");
      } else {
        const exact = (row: typeof post) => row?.channel_id === post.channel_id && row?.message_id === post.message_id;
        if (evidence.matched.some(exact)) setAudit(verdict.edited.some(exact) ? "edited" : "verified");
        else setAudit(verdict.complete ? "absent" : "unavailable");
      }
    } catch {
      if (attempt === request.current) setAudit("unavailable");
    }
  };

  return (
    <div className="mt-4">
      <form onSubmit={check} className="flex flex-col gap-3 sm:flex-row sm:items-end">
        <label className="min-w-0 flex-1 text-sm text-muted-foreground">
          {copy.inputLabel}
          <input
            type="text"
            inputMode="url"
            dir="ltr"
            autoComplete="off"
            spellCheck={false}
            aria-describedby={result ? "channel-link-result" : undefined}
            aria-invalid={result?.kind === "invalid" || undefined}
            maxLength={250}
            placeholder="https://t.me/…"
            value={value}
            onChange={event => { setValue(event.target.value); setResult(null); setPost(null); setReference(""); resetAudit(); onPublicPreview(null); }}
            className="mt-2 w-full rounded-xl border border-white/10 bg-slate-950/70 px-3 py-2 text-sm text-foreground"
          />
        </label>
        <Button type="submit" variant="outline" disabled={!value.trim()}>{copy.checkLabel}</Button>
      </form>
      <section id="channel-link-result" aria-label={result ? result.kind === "public-profile" ? "معاينة عينة القناة العامة" : "معاينة نوع الرابط" : undefined}
        className={result ? "mt-3 space-y-2 rounded-xl border border-white/10 bg-white/[.025] p-3 text-sm leading-5" : undefined} aria-live="polite">
        {feedback && <p>{feedback}</p>}
        {supported && <>
          <p className="font-medium">{copy.linkShapeOnly.title}</p>
          <p>{copy.linkShapeOnly.detail}</p>
          <p><bdi dir="ltr" className="break-all font-mono text-xs text-cyan-200">{result.uri}</bdi></p>
          {result.kind === "public-post" ? <><p>{copy.messageLink}</p><p>لا يتسع الطلب تلقائياً إلى القناة.</p></> :
            <p>إذا أُتيح التدقيق: عينة من الصفحة العامة، حتى {channelAuditScopeLimits.maxPosts} منشوراً ظاهراً عبر {channelAuditScopeLimits.maxPages} صفحات خلال مهلة قراءة {channelAuditScopeLimits.readBudgetSeconds} ثانية. نافذة المحاكاة {channelAuditSimulationWindows.windowHours} ساعة من وقت النشر الظاهر، وللهدف النسبي المثبت من التعبئة الفعلية {channelAuditSimulationWindows.relativeWindowMinutes} دقيقة (16 ساعة و40 دقيقة) لا 24 ساعة. لا وسائط أو تعديلات لاحقة أو قراءة خاصة. حدود الكلفة والمعدل المعلنة قبل البدء: {channelAuditRateLimits.maxActivePerActor} تدقيق جارٍ لكل حساب، و{channelAuditRateLimits.maxActiveGlobal} تدقيق جارٍ معاً لكل الحسابات، وانتظار {channelAuditRateLimits.cooldownMinutes} دقائق بين بدايتين، وبحد أقصى {channelAuditRateLimits.maxPerActorPerDay} تدقيقات لكل حساب خلال {channelAuditRateLimits.dayWindowHours} ساعة، وبحد أقصى {channelAuditRateLimits.maxReaderSendsPerPost} إرسالات لقارئ الذكاء للمنشور الواحد؛ وتُقاس كلفة قراءة الذكاء بعدد المنشورات المرسلة إلى القارئ من مقام العينة وتظهر في النتيجة. عند بلوغ أي حد يُرفض البدء بسبب عربي معلن دون استهلاك قراءة.</p>}
        </>}
        {result && result.kind !== "invalid" && <>
          <p className="text-xs text-muted-foreground"><span>{copy.noAuditedMessages}</span>{" "}<span>{copy.notFullChannel}</span></p>
        </>}
        {sourceAdded && <p className="text-cyan-200">{copy.sourceAdded}</p>}
      </section>
      {post && <div className="mt-4 rounded-xl border border-white/10 bg-slate-950/30 p-3 text-sm">
        <p className="mb-2 text-muted-foreground">نطاق المطابقة: رسالة واحدة في سجل تسليم توصية مملوكة، لا تدقيق لمحتوى الرسالة أو للقناة.</p>
        <form onSubmit={auditDelivery} className="flex flex-col gap-2 sm:flex-row sm:items-end">
          <label className="min-w-0 flex-1 text-muted-foreground">{copy.deliveryAuditLabel}
            <input value={reference} onChange={event => { setReference(event.target.value); resetAudit(); }}
              dir="ltr" autoComplete="off" maxLength={80} className="mt-2 w-full rounded-xl border border-white/10 bg-slate-950/70 px-3 py-2 text-foreground" />
          </label>
          <Button type="submit" size="sm" variant="outline" disabled={audit === "pending"}>{copy.deliveryAuditAction}</Button>
        </form>
        {audit && <p role="status" className="mt-2">{audit === "pending" ? copy.deliveryAuditPending : copy.deliveryAuditStates[audit]}</p>}
        {!reference.trim() && <p className="text-muted-foreground">{copy.deliveryAuditReferenceNeeded}</p>}
        <p className="mt-1 text-muted-foreground">{copy.deliveryAuditLimit}</p>
      </div>}
      {supported && <Button type="button" size="sm" variant="secondary" className="mt-3" onClick={() => onUseAsSource(result.uri)}>
        {copy.useAsSource}
      </Button>}
    </div>
  );
}
