import { historicalIntakeCopy as intakeCopy } from "@shared/arabic-user-copy.generated";
import { historicalIntakeSubmitMessage } from "@shared/web-intake";
import { TRPCClientError } from "@trpc/client";
import { ChannelAuditEntry } from "@/components/ChannelAuditEntry";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { withWorkspaceQuery } from "@/lib/workspace-navigation";
import { Link, useLocation, useSearch } from "wouter";
import DashboardLayout from "@/components/DashboardLayout";
import React from "react";
import { SectionTitle, StatusPill } from "@/components/finance-ui";
import { IntakeBatchView } from "@/components/ForwardResultsInspector";
import { Button } from "@/components/ui/button";
import { trpc } from "@/lib/trpc";
import { historicalIntakeAttempts } from "@/lib/historical-intake-attempt";
import { ClipboardPaste, Upload } from "lucide-react";
import { toast } from "sonner";
import { historicalSessionPath, readBatchIdFromLocation } from "@/lib/historical-session";

type IntakeItem = {
  itemKey?: string;
  rawText?: string;
  sourceChatId?: number;
  sourceMessageId?: number;
  sourceMessageRevision?: number;
  sourceMessageTimestamp?: string;
  sourceReplyToMessageId?: number;
  sourceUri?: string;
  sourceOriginType?: string;
  relatedItemKey?: string;
};

export type IntakeMode = "PASTE" | "UPLOAD" | "TELEGRAM_EXPORT";
type IntakeFile = { name: string; text: string };
type Acquisition = "PASTE" | "UPLOAD";
type Recovery = { account: string; status: "clear" | "blocked"; recovered?: { id: number; ref: string }[]; error?: boolean };
type SourceKind = "TELEGRAM_EXPORT" | "MANUAL_ADMIN_IMPORT";

export function parseIntakeText(value: string, acquisition: Acquisition): { sourceKind: SourceKind; items: IntakeItem[] } {
  const text = value.trim();
  if (!text) throw new Error(intakeCopy.submit.empty);

  const manualOrigin = acquisition === "PASTE" ? "WEB_PASTE" : "WEB_UPLOAD";
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    parsed = null;
  }

  const exportMessages = (payload: Record<string, unknown>): IntakeItem[] => {
    const records = Array.isArray(payload.records) ? payload.records : Array.isArray(payload.messages) ? payload.messages : [];
    return records.filter(record => record && typeof record === "object").map((record, index) => {
      const row = record as Record<string, unknown>;
      const rawText = typeof row.raw_text === "string" ? row.raw_text : typeof row.text === "string" ? row.text : typeof row.caption === "string" ? row.caption : undefined;
      const sourceMessageId = Number(row.telegram_message_id ?? row.id);
      const sourceChatId = Number(row.telegram_channel_id ?? payload.id);
      const reply = Number(row.reply_to_message_id ?? row.reply_to);
      return {
        itemKey: String(row.item_key ?? row.id ?? `message-${index + 1}`),
        rawText,
        sourceChatId: Number.isSafeInteger(sourceChatId) ? sourceChatId : undefined,
        sourceMessageId: Number.isSafeInteger(sourceMessageId) ? sourceMessageId : undefined,
        sourceMessageTimestamp: typeof row.message_timestamp === "string" ? row.message_timestamp : typeof row.date === "string" ? row.date : undefined,
        sourceReplyToMessageId: Number.isSafeInteger(reply) ? reply : undefined,
        sourceUri: typeof row.source_uri === "string" ? row.source_uri : undefined,
        sourceOriginType: "TELEGRAM_EXPORT",
      };
    });
  };

  if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
    const items = exportMessages(parsed as Record<string, unknown>);
    if (items.length > 0) return { sourceKind: "TELEGRAM_EXPORT", items };
    const row = parsed as Record<string, unknown>;
    return { sourceKind: "MANUAL_ADMIN_IMPORT", items: [{ itemKey: "item-1", rawText: typeof row.raw_text === "string" ? row.raw_text : text, sourceOriginType: manualOrigin }] };
  }
  if (Array.isArray(parsed)) {
    const items = parsed.map((row, index) => {
      if (typeof row === "string") return { itemKey: `item-${index + 1}`, rawText: row, sourceOriginType: manualOrigin };
      if (row && typeof row === "object") {
        const item = row as Record<string, unknown>;
        return { itemKey: String(item.item_key ?? item.id ?? `item-${index + 1}`), rawText: typeof item.raw_text === "string" ? item.raw_text : typeof item.text === "string" ? item.text : undefined, sourceOriginType: manualOrigin };
      }
      return { itemKey: `item-${index + 1}`, rawText: String(row), sourceOriginType: manualOrigin };
    }).filter(item => Boolean(item.rawText));
    if (items.length > 0) return { sourceKind: "MANUAL_ADMIN_IMPORT", items };
  }

  const chunks = text.split(/\n\s*---\s*\n/g).map(item => item.trim()).filter(Boolean);
  return { sourceKind: "MANUAL_ADMIN_IMPORT", items: chunks.map((rawText, index) => ({ itemKey: `item-${index + 1}`, rawText, sourceOriginType: manualOrigin })) };
}

export function parseIntakeFiles(files: IntakeFile[]) {
  const groups = files.map(file => parseIntakeText(file.text, "UPLOAD"));
  const sourceKind: SourceKind = groups.every(group => group.sourceKind === "TELEGRAM_EXPORT") ? "TELEGRAM_EXPORT" : "MANUAL_ADMIN_IMPORT";
  const items = groups.flatMap((group, index) => group.items.map(item => ({
    ...item, itemKey: `file${index + 1}:${item.itemKey ?? "item"}`,
  })));
  return { sourceKind, items };
}

export default function Historical() {
  const historical = trpc.capitalguard.historicalWallet.useQuery(undefined, { refetchOnWindowFocus: true });
  const [acquisition, setAcquisition] = React.useState<Acquisition>("PASTE");
  const [rawInput, setRawInput] = React.useState("");
  const [sourceFiles, setSourceFiles] = React.useState<IntakeFile[]>([]);
  const [readingFiles, setReadingFiles] = React.useState(false);
  const fileRead = React.useRef<{ revision: number; pending: boolean }>({ revision: 0, pending: false });
  const supersedeFileRead = () => {
    fileRead.current = { revision: fileRead.current.revision + 1, pending: false };
    setReadingFiles(false);
  };
  const [sourceUri, setSourceUri] = React.useState("");
  const [batchLabel, setBatchLabel] = React.useState("");
  const [isPartial, setIsPartial] = React.useState(false);
  const [, navigate] = useLocation();
  const search = useSearch();
  const batchId = readBatchIdFromLocation(search);
  const latestBatches = React.useRef<HTMLDivElement>(null);
  const intakeSource = React.useRef<HTMLInputElement>(null);
  const selectBatch = (id: number, replace = false) => {
    navigate(historicalSessionPath(id, window.location.search, window.location.hash), { replace });
  };
  const batchesHref = withWorkspaceQuery("/historical", search, "#recent-batches", { batch: null });
  React.useEffect(() => {
    if (batchId === null && window.location.hash === "#recent-batches") {
      latestBatches.current?.scrollIntoView?.({ block: "start" });
      latestBatches.current?.focus({ preventScroll: true });
    }
  }, [batchId]);
  const intakeList = trpc.capitalguard.historicalIntakeList.useQuery(undefined, { refetchInterval: 10_000 });
  const api = trpc.useUtils().client;
  const identity = trpc.auth.me.useQuery(undefined, { retry: false, refetchOnWindowFocus: true });
  const account = identity.data?.openId;
  const [intakeAttempts] = React.useState(() => historicalIntakeAttempts());
  const accountNow = React.useRef(account);
  accountNow.current = account;
  const pending = React.useRef(false);
  const createIntake = trpc.capitalguard.historicalIntake.useMutation();
  const readOutcome = trpc.capitalguard.historicalIntakeOutcome.useMutation();
  const outcomeNow = React.useRef(readOutcome.mutateAsync);
  outcomeNow.current = readOutcome.mutateAsync;
  const [recovery, setRecovery] = React.useState<Recovery | null>(null);
  const [recheck, setRecheck] = React.useState(0);
  const startRecovery = () => { setRecovery(null); setRecheck(value => value + 1); };
  const recoveredState = recovery?.account === account ? recovery : null;
  React.useEffect(() => {
    if (!account) return;
    let cancelled = false;
    void (async () => {
      try {
        const attempts = await intakeAttempts.outstanding(account);
        let blocked = false;
        const recovered: NonNullable<Recovery["recovered"]> = [];
        for (const attempt of attempts) {
          if (cancelled || accountNow.current !== account) return;
          const outcome = await outcomeNow.current({ operationKey: attempt.key });
          if (cancelled || accountNow.current !== account) return;
          if (outcome.state === "SAVED") {
            intakeAttempts.confirm(attempt.slot, attempt.key);
            recovered.push({ id: outcome.batchId, ref: outcome.batchRef });
          } else blocked = true;
        }
        if (!cancelled) setRecovery({ account, status: blocked ? "blocked" : "clear", recovered });
      } catch {
        if (!cancelled) setRecovery({ account, status: "blocked", error: true });
      }
    })();
    return () => { cancelled = true; };
  }, [account, intakeAttempts, recheck]);
  const intake = trpc.capitalguard.historicalIntakeDetail.useQuery({ batchId: batchId ?? 1 }, { enabled: batchId !== null, refetchInterval: batchId !== null ? 5_000 : false });
  const intakeReport = trpc.capitalguard.historicalIntakeReport.useQuery({ batchId: batchId ?? 1 }, { enabled: batchId !== null, refetchInterval: batchId !== null ? 5_000 : false });
  const ledgerPaused = historical.fetchStatus === "paused";
  const ledgerReading = historical.isLoading || historical.isFetching;
  const ledger = !ledgerPaused && !ledgerReading && !historical.isError ? historical.data : undefined;
  const rows = ledger?.items ?? [];
  const detail = intake.data?.batch;
  const intakeBatch = !intake.isLoading && !intake.isError && intake.fetchStatus !== "paused" && detail?.id === batchId ? detail : undefined;
  const report = intakeReport.data?.report;
  const batchReport = intakeBatch && !intakeReport.isLoading && !intakeReport.isError && intakeReport.fetchStatus !== "paused"
    && report?.batch_id === intakeBatch.id && report.batch_ref === intakeBatch.ref ? report : undefined;
  const batchReadPending = intake.isLoading || intake.isFetching;
  const reportReadPending = intakeReport.isLoading || intakeReport.isFetching;

  const loadFiles = async (files: FileList | undefined | null) => {
    if (!files?.length) return;
    const revision = fileRead.current.revision + 1;
    fileRead.current = { revision, pending: true };
    setReadingFiles(true);
    try {
      if (Array.from(files).reduce((sum, file) => sum + file.size, 0) >= 4 * 1024 * 1024) {
        toast.error("حجم الملفات أكبر من حد الاستقبال. اختر ملفات أصغر.");
        return;
      }
      const values = await Promise.all(Array.from(files, async file => ({ name: file.name, text: await file.text() })));
      if (fileRead.current.revision !== revision) return;
      if (values.some(value => !value.text.trim())) throw new Error("empty file");
      setRawInput(values.length === 1 ? values[0].text : "");
      setAcquisition("UPLOAD");
      setSourceFiles(values.length === 1 ? [] : values);
    } catch {
      if (fileRead.current.revision === revision) toast.error("تعذرت قراءة الملفات أو كان أحدها فارغًا. لم يُرسل أي محتوى.");
    } finally {
      if (fileRead.current.revision === revision) {
        fileRead.current.pending = false;
        setReadingFiles(false);
      }
    }
  };

  const submitIntake = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!account || pending.current || fileRead.current.pending || !recoveredState) return;
    pending.current = true;
    let issued = false;
    try {
      const { sourceKind, items: parsed } = sourceFiles.length ? parseIntakeFiles(sourceFiles) : parseIntakeText(rawInput, acquisition);
      const link = sourceUri.trim();
      // A manually supplied source link is metadata, not evidence of verification.
      const items = link ? parsed.map(item => item.sourceUri ? item : { ...item, sourceUri: link,
        sourceOriginType: item.sourceOriginType === "WEB_PASTE" ? "WEB_LINK" : item.sourceOriginType }) : parsed;
      const observedInputMode: IntakeMode = sourceKind === "TELEGRAM_EXPORT" ? "TELEGRAM_EXPORT" : acquisition;
      const payload = { sourceKind, inputMode: observedInputMode, items, isPartial, batchLabel: batchLabel.trim() || undefined };
      const attempt = recoveredState.status === "clear"
        ? await intakeAttempts.prepare(account, payload)
        : await intakeAttempts.match(account, payload);
      if (accountNow.current !== account) return;
      if (!attempt) { toast.error("النتيجة السابقة غير مؤكدة. لا تُرسل بيانات مختلفة قبل التحقق منها."); return; }
      const { slot, key } = attempt;
      issued = true;
      const result = await createIntake.mutateAsync({ ...payload, idempotencyKey: key });
      intakeAttempts.confirm(slot, key);
      if (accountNow.current !== account) return;
      selectBatch(result.batch.id, true);
      void intakeList.refetch();
      const message = result.batch.result_status === "NO_CHANGE"
        ? `عولجت الدفعة دون تغييرات جديدة؛ كل العناصر مكررة أو مستبعدة.`
        : result.batch.result_status === "PARTIAL_CHANGE"
          ? `عولجت الدفعة: ${result.batch.changed_count} تغييرات و${result.batch.rejected_records} مكرر/مرفوض.`
          : `استُقبلت الدفعة: ${result.batch.changed_count} عنصرًا جديدًا من ${result.batch.processed_count}.`;
      toast.success(message);
    } catch (error) {
      if (accountNow.current !== account) return;
      if (issued) startRecovery();
      const message = error instanceof Error ? error.message : undefined;
      toast.error(issued ? historicalIntakeSubmitMessage(message, error instanceof TRPCClientError ? error.data?.code : undefined)
        : message === intakeCopy.submit.empty ? message : intakeCopy.submit.invalid);
    } finally {
      pending.current = false;
    }
  };

  const auditAccount = !identity.isError && identity.fetchStatus !== "paused" ? account : undefined;
  const auditFresh = Boolean(auditAccount && historical.isFetchedAfterMount && !historical.isError && historical.fetchStatus !== "paused");
  const auditFlag = auditFresh ? historical.data?.channel_audit_enabled : undefined;
  const auditRestrictionReason = auditFresh && auditFlag === false
    ? historical.data?.channel_audit_restriction_reason ?? undefined : undefined;

  return <DashboardLayout><main dir="rtl" className="mx-auto min-w-0 max-w-[1380px]">
    <div className="mb-8"><p className="mb-2 text-xs font-semibold uppercase tracking-[.2em] text-violet-300">استقبال وتحليل ومراجعة</p><h1 className="text-3xl font-semibold">التدقيق التاريخي</h1><p className="mt-2 max-w-3xl text-sm leading-6 text-muted-foreground">ألصق رسالة أو ارفع ملفًا. تعرض الصفحة ما استلمه واستخرجه وما يحتاج إلى مراجعة، دون إنشاء توصية أو صفقة حية. استقبال الصور عبر Telegram.</p></div>

    <section aria-label="تدقيق قناة" className="mt-6"><h2 className="mb-1 text-lg font-semibold">تدقيق قناة</h2><p className="mb-3 text-sm text-muted-foreground">منتج منفصل عن التدقيق التاريخي أدناه؛ لا تخلط نتائجه بنتائج دفعاتك التاريخية ولا تدخل مقامها.</p>
    <ChannelAuditEntry key={auditAccount} scopeKey={auditAccount} restrictionReason={auditRestrictionReason} availability={auditFlag === true ? "available" : auditFlag === false ? "closed" : "unknown"}
      sourceUri={sourceUri} onReadDelivery={publicRef =>
      api.capitalguard.analyst.recommendationPublication.query({ publicRef, includeLinkEvidence: true, includePostAudit: true })} onUseAsSource={uri => {
      setSourceUri(uri);
      intakeSource.current?.focus();
    }} /></section>

    <section id="intake" className="mt-6 scroll-mt-6 rounded-3xl border border-cyan-400/20 bg-cyan-400/[.035] p-5">
      <SectionTitle eyebrow="مدخل واحد" title="استقبال وتحليل المحتوى" action={<span className="text-xs text-cyan-200">لن تُنشأ توصية أو صفقة حية</span>}/>
      {recoveredState?.recovered?.map(batch => <p key={batch.id} role="status" className="mt-3 text-sm">عُثر على الدفعة السابقة في السجل: <a className="underline" href={historicalSessionPath(batch.id)}>فتح الدفعة السابقة</a></p>)}
      {account && !recoveredState && <p role="status" className="mt-3 text-sm">جارٍ التحقق من نتيجة الاستقبال السابق…</p>}
      {recoveredState?.status === "blocked" && <div className="mt-3 rounded-lg border p-3 text-sm"><p role="status">{recoveredState.error ? "تعذر التحقق من نتيجة الاستقبال السابق في السجل." : "لا تظهر نتيجة محفوظة للمحاولة السابقة بعد. لم يُسمح بإرسال مختلف."}</p><Button type="button" variant="outline" className="mt-2" onClick={startRecovery}>تحقق من النتيجة مجددًا</Button></div>}
      <form onSubmit={submitIntake} onDragOver={event => event.preventDefault()} onDrop={event => { event.preventDefault(); void loadFiles(event.dataTransfer.files); }} className="mt-4 space-y-4">
        <div className="grid gap-3 md:grid-cols-[180px_1fr_180px]">
          <p className="text-sm text-muted-foreground">طريقة الإدخال: {acquisition === "UPLOAD" ? "ملف مرفوع" : "لصق النص"}</p>
          <label className="text-sm text-muted-foreground">اسم الدفعة (اختياري)<input value={batchLabel} onChange={event => setBatchLabel(event.target.value)} placeholder="مثال: قناة يناير 2025" className="mt-2 w-full rounded-xl border border-white/10 bg-slate-950/70 px-3 py-2 text-sm text-foreground"/></label>
          <label className="flex items-end gap-2 pb-2 text-sm text-muted-foreground"><input type="checkbox" checked={isPartial} onChange={event => setIsPartial(event.target.checked)} className="h-4 w-4"/> دفعة جزئية</label>
        </div>
        <div className="flex flex-wrap gap-2"><label className="inline-flex cursor-pointer items-center gap-2 rounded-xl border border-white/10 px-3 py-2 text-xs text-muted-foreground hover:border-cyan-300/40"><Upload className="h-4 w-4"/> اختيار ملفات<input type="file" accept=".txt,.json,.csv" multiple onChange={event => { void loadFiles(event.target.files); }} className="hidden"/></label><span className="inline-flex items-center gap-2 rounded-xl border border-white/10 px-3 py-2 text-xs text-muted-foreground"><ClipboardPaste className="h-4 w-4"/> للرسائل المتعددة استخدم فاصلًا مستقلًا: ---</span></div>
        <label className="block text-sm text-muted-foreground">رابط المصدر (اختياري، لا يجلب محتوى القناة)<input ref={intakeSource} maxLength={500} value={sourceUri} onChange={event => setSourceUri(event.target.value)} placeholder="https://t.me/…" className="mt-2 w-full rounded-xl border border-white/10 bg-slate-950/70 px-3 py-2 text-sm text-foreground"/></label>
        {sourceFiles.length > 0 && <div className="rounded-xl border border-white/10 p-3 text-sm"><p>ملفات الدفعة</p><ol className="ms-5 list-decimal">{sourceFiles.map((file, index) => <li key={`${file.name}:${index}`}><bdi>{file.name}</bdi></li>)}</ol><Button type="button" variant="ghost" onClick={() => { supersedeFileRead(); setSourceFiles([]); setAcquisition("PASTE"); }}>إزالة الملفات</Button></div>}
        {sourceFiles.length === 0 && <textarea aria-label="نص المحتوى" value={rawInput} onChange={event => { supersedeFileRead(); setRawInput(event.target.value); setAcquisition("PASTE"); }} rows={9} placeholder={'ألصق رسالة واحدة، أو افصل الرسائل المتعددة بسطر --- مستقل.\n\nمثال:\n#BTCUSDT LONG\nEntry: 100\nSL: 95\nTP1: 105\n---\nUpdate: move stop to entry 100'} className="w-full rounded-2xl border border-white/10 bg-slate-950/80 p-4 font-mono text-sm leading-6 text-foreground outline-none ring-cyan-300/40 focus:ring-2"/>}
        {readingFiles ? <p role="status" className="text-sm text-muted-foreground">جارٍ قراءة الملفات المختارة…</p> : null}
        <div className="flex flex-wrap items-center gap-3">{recoveredState && <Button type="submit" disabled={createIntake.isPending || readingFiles || (!sourceFiles.length && !rawInput.trim())} className="bg-cyan-400 text-slate-950 hover:bg-cyan-300">{createIntake.isPending ? "جارٍ استقبال الدفعة…" : recoveredState.status === "blocked" ? "أعد المحاولة بنفس البيانات فقط" : "استقبال وتحليل المحتوى"}</Button>}<span className="text-xs text-muted-foreground">يمكن أن تحتوي الدفعة على عنصر واحد أو حتى 5000 عنصر.</span></div>
      </form>
      {batchId !== null ? <Link href={batchesHref} className="mt-5 inline-block text-sm text-cyan-200 underline">العودة إلى دفعاتي الأخيرة</Link> : null}
      {batchId !== null && !intakeBatch ? (batchReadPending
        ? <WorkspaceReadState state="loading" className="mt-5" message="جارٍ تحميل الدفعة…" />
        : <WorkspaceReadState state="failure" className="mt-5" message="تعذر تحميل هذه الدفعة." onRetry={() => { void intake.refetch({cancelRefetch: false}); }} />) : null}
      {intakeBatch ? <IntakeBatchView batch={intakeBatch} report={batchReport} onRefresh={() => { void intake.refetch(); void intakeReport.refetch(); }} /> : null}
      {intakeBatch && !batchReport ? (reportReadPending
        ? <WorkspaceReadState state="loading" className="mt-4" message="جارٍ تحميل نتيجة التدقيق…" />
        : <WorkspaceReadState state="failure" className="mt-4" message="تعذر تحميل نتيجة تدقيق هذه الدفعة." onRetry={() => { void intakeReport.refetch({cancelRefetch: false}); }} />) : null}
      <div id="recent-batches" ref={latestBatches} tabIndex={-1} className="mt-5 scroll-mt-6 rounded-2xl border border-white/8 bg-white/[.02] p-4"><div className="flex items-center justify-between gap-3"><h2 className="text-sm font-medium">دفعاتي الأخيرة</h2><span className="text-xs text-muted-foreground">محفوظة في حسابك</span></div>{intakeList.isLoading ? <WorkspaceReadState state="loading" className="mt-3" message="جارٍ تحميل الدفعات…" /> : intakeList.isError || intakeList.fetchStatus === "paused" || !intakeList.data ? <WorkspaceReadState state="failure" className="mt-3" message="تعذر تحميل دفعاتك السابقة. أعد القراءة للمحاولة مرة أخرى." onRetry={() => { void intakeList.refetch(); }} /> : intakeList.data.batches.length === 0 ? <WorkspaceReadState state="empty" className="mt-3" message="لا توجد دفعات مدخلة بعد." /> : <div className="mt-3 space-y-2">{intakeList.data?.batches.map(batch => <button type="button" key={batch.id} onClick={() => selectBatch(batch.id)} className="flex w-full flex-wrap items-center justify-between gap-2 rounded-xl border border-white/8 bg-white/[.025] px-3 py-2 text-right text-xs hover:border-cyan-300/35"><span>دفعة تاريخية{batch.created_at ? ` · أُنشئت ${new Date(batch.created_at).toLocaleString("en-GB", {timeZone: "Asia/Aden", hourCycle: "h23"})} بتوقيت عدن` : ""}</span><span>{batch.total_records} عنصر</span><StatusPill value={batch.status}/><span className="text-muted-foreground">{intakeModeLabel(batch.metadata?.input_mode ?? batch.source_kind)}</span></button>)}</div>}</div>
    </section>

    <section className="mt-6 rounded-3xl border border-white/8 bg-card/70 p-5"><SectionTitle eyebrow="التدقيق التاريخي" title="سجل المتابعة التاريخي" action={ledger ? <span className="text-xs text-violet-200">وقت تحديث السجل: <HistoryTime value={ledger.as_of}/></span> : undefined}/>
      {ledgerPaused ? <WorkspaceReadState state="loading" className="mt-3" message="قراءة السجل التاريخي متوقفة مؤقتاً. ستستأنف عند عودة الاتصال." />
        : ledgerReading ? <WorkspaceReadState state="loading" className="mt-3" message="جارٍ تحميل سجل المتابعة التاريخي…" />
        : !ledger ? <WorkspaceReadState state="failure" className="mt-3" message="تعذر تحميل سجل المتابعة التاريخي. أعد القراءة للمحاولة مرة أخرى." onRetry={() => { void historical.refetch({cancelRefetch: false}); }} /> : rows.length === 0 ? <WorkspaceReadState state="empty" className="mt-3" message="لا توجد إشارات تاريخية منسوبة إلى هذا الحساب حالياً." /> : <><div className="grid gap-3 md:hidden">{rows.map(record => <HistoryCard key={record.public_ref} record={record}/>)}</div><div className="hidden overflow-x-auto md:block"><table className="w-full min-w-[760px] text-right"><thead className="text-[11px] uppercase tracking-[.12em] text-muted-foreground"><tr><th className="pb-3">السجل</th><th className="pb-3">الأصل</th><th className="pb-3">الاتجاه</th><th className="pb-3">الحالة</th><th className="pb-3">الثقة</th><th className="pb-3">الترتيب</th><th className="pb-3">وقت القرار المسجّل</th></tr></thead><tbody>{rows.map(record => <tr key={record.public_ref} className="border-t border-white/6 text-sm"><td className="py-4 font-mono text-xs text-violet-200">{record.public_ref}</td><td className="py-4 font-medium">{record.asset ?? "—"}</td><td className="py-4">{historyDirection(record.side)}</td><td className="py-4"><StatusPill value={record.status}/></td><td className="py-4"><StatusPill value={record.trust_tier}/></td><td className="py-4">{record.eligible_for_ranking ? "مؤهل" : "غير مؤهل"}</td><td className="py-4 text-xs text-muted-foreground"><HistoryTime value={record.decision_timestamp}/></td></tr>)}</tbody></table></div></>}</section>
  </main></DashboardLayout>;
}

function HistoryCard({ record }: { record: { public_ref: string; asset: string | null; side: string | null; status: string; trust_tier: string; eligible_for_ranking: boolean; decision_timestamp: string | null } }) { return <article className="rounded-2xl border border-white/7 bg-white/[.025] p-4"><div className="flex items-start justify-between gap-3"><div><p className="font-mono text-[11px] text-violet-200">{record.public_ref}</p><p className="mt-1 text-sm font-medium">{record.asset ?? "—"} · {historyDirection(record.side)}</p><p className="mt-1 text-xs text-muted-foreground">وقت القرار المسجّل: <HistoryTime value={record.decision_timestamp}/></p></div><StatusPill value={record.status}/></div><div className="mt-3 flex flex-wrap gap-2"><StatusPill value={record.trust_tier}/><span className="text-xs text-muted-foreground">{record.eligible_for_ranking ? "مؤهل للترتيب" : "غير مؤهل"}</span></div></article>; }

function historyDirection(value: string | null) {
  return value === "LONG" ? "شراء" : value === "SHORT" ? "بيع" : "اتجاه غير معروف";
}

function HistoryTime({ value }: { value: string | null | undefined }) {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(value)) return "غير متاح";
  const date = new Date(value);
  const calendarDay = new Date(`${value.slice(0, 10)}T00:00:00Z`);
  if (!Number.isFinite(date.getTime()) || !Number.isFinite(calendarDay.getTime()) || calendarDay.toISOString().slice(0, 10) !== value.slice(0, 10)) return "غير متاح";
  return <time dateTime={value}>{date.toLocaleString("en-GB", {timeZone: "Asia/Aden", hourCycle: "h23"})}</time>;
}

function intakeModeLabel(value: unknown): string {
  return ({ PASTE: "لصق نص", UPLOAD: "ملف مرفوع", TELEGRAM_EXPORT: "تصدير تيليجرام",
    MANUAL_ADMIN_IMPORT: "إدخال يدوي", FORWARD: "رسالة معاد توجيهها",
    TELEGRAM_FORWARD: "رسالة معاد توجيهها من تيليجرام" } as Record<string, string>)[String(value ?? "")] ?? "طريقة إدخال محفوظة في السجل";
}
