import React, { useEffect, useState } from "react";
import { Link, useParams, useSearch } from "wouter";
import { trpc } from "@/lib/trpc";
import { Button } from "@/components/ui/button";
import { adenTime, facePrice, ADEN_TIME_LABEL_AR, telegramBotUrl } from "@/lib/face";
import type { RecordLayer } from "../../../server/core-adapter";
import { useTelegramLaunchGate } from "@/components/TmaBridge";

const card = "min-w-0 rounded-2xl border border-white/10 bg-card/75 p-4";
const muted = "text-xs leading-relaxed text-slate-300";
const num = "text-sm font-semibold tabular-nums text-slate-100";

function Time({ value }: { value?: string | null }) {
  const text = adenTime(value);
  return text ? <time dateTime={value ?? undefined}><bdi dir="ltr" className="tabular-nums">{text}</bdi></time> : null;
}

function ResultBlock({ result }: { result?: { value_pct: string | null; basis_ar: string; remaining: string | null; costs_label_ar: string } | null }) {
  if (!result) return null;
  return <section aria-label="النتيجة" className="mt-3 rounded-xl bg-slate-950/50 p-3">
    {result.value_pct
      ? <p className="text-base font-semibold">Result <bdi dir="ltr" className="tabular-nums">{result.value_pct}</bdi>
          {result.remaining ? <> · Remaining <bdi dir="ltr" className="tabular-nums">{result.remaining}</bdi></> : null}</p>
      : <p className="text-sm font-medium">Result: Unproven</p>}
    <p className={`mt-1 ${muted}`}>{result.basis_ar}</p>
    <p className={`mt-1 ${muted}`}>{result.costs_label_ar}</p>
  </section>;
}

function formatBeforeAfter(value: unknown): string {
  if (typeof value === "string") return value;
  if (Array.isArray(value)) return value.map(target => {
    const row = target as { label?: string; price?: string | null; share?: string | null };
    return `${row.label ?? "TP"} ${row.price ?? ""}${row.share ? ` · Close ${row.share}` : ""}`.trim();
  }).join("، ") || "—";
  return "—";
}

function Targets({ targets }: { targets?: Array<{ n: number; label: string; price: string | null; share: string | null }> }) {
  if (!targets?.length) return null;
  return <ol className="mt-2 space-y-1" aria-label="الأهداف">
    {targets.map(target => <li key={target.n} className="flex flex-wrap gap-x-2 text-sm">
      <span className="font-medium">{target.label}</span>
      <bdi dir="ltr" className={num}>{facePrice(target.price) ?? target.price}</bdi>
      {target.share ? <span className={muted}>Close <bdi dir="ltr" className="tabular-nums">{target.share}</bdi></span> : null}
    </li>)}
  </ol>;
}

type EntryPlanView = {
  kind: "weighted" | "zone" | "unavailable"; label_ar: string;
  legs: Array<{ n: number; label: string; price: string | null;
    price_to: string | null; share: string | null }>;
  average_entry: string | null; planned_share: string | null;
  unfunded_share: string | null;
};

// D36: a weighted plan's scalar entry is only its first level. The
// record shows every written level with its share and the completion
// average, matching the signed preview and the channel card; a zone
// shows both edges with no average. A single entry has no plan block
// and keeps its existing face.
function EntryPlan({ plan }: { plan?: EntryPlanView | null }) {
  if (!plan) return null;
  return <section aria-label="خطة الدخول" className="mt-3 rounded-xl bg-slate-950/50 p-3">
    <h3 className="text-sm font-semibold">{plan.label_ar}</h3>
    {plan.kind === "unavailable" || !plan.legs.length
      ? <p className={`mt-1 ${muted}`}>تفاصيل خطة الدخول غير متاحة في هذا السجل؛ لا يُعرض المستوى الأول وحده كأنه الدخول كله.</p>
      : <>
        <ol className="mt-2 space-y-1" aria-label="مستويات الدخول">
          {plan.legs.map(leg => <li key={leg.n} className="flex flex-wrap gap-x-2 text-sm">
            <span className="font-medium">{leg.label}</span>
            <bdi dir="ltr" className={num}>{facePrice(leg.price) ?? leg.price}</bdi>
            {leg.price_to ? <><span className={muted}>إلى</span>
              <bdi dir="ltr" className={num}>{facePrice(leg.price_to) ?? leg.price_to}</bdi></> : null}
            {plan.kind === "weighted"
              ? leg.share
                ? <span className={muted}>الحصة <bdi dir="ltr" className="tabular-nums">{leg.share}</bdi></span>
                : <span className={muted}>حصة غير مذكورة</span>
              : null}
          </li>)}
        </ol>
        {plan.kind === "weighted" ? <p className="mt-2 text-sm">
          {plan.average_entry
            ? <>Avg Entry <bdi dir="ltr" className={num}>{facePrice(plan.average_entry) ?? plan.average_entry}</bdi></>
            : <span className={muted}>متوسط الدخول غير متاح: حصص المستويات غير مذكورة كاملة.</span>}
          {plan.planned_share ? <span className={muted}> · المخطط <bdi dir="ltr" className="tabular-nums">{plan.planned_share}</bdi>
            {plan.unfunded_share ? <> · الباقي غير الممول المعلن <bdi dir="ltr" className="tabular-nums">{plan.unfunded_share}</bdi> من رأس المال المخطط</> : null}
          </span> : null}
        </p> : <p className={`mt-2 ${muted}`}>المنطقة أمر واحد عند أول حافة ملموسة، بلا تقسيم ولا متوسط.</p>}
      </>}
  </section>;
}

const RECORD_LAYERS: RecordLayer[] = ["follower", "trader", "analyst", "admin"];
// Without an explicit layer, the authorized layers are tried in this
// order: a trader-only reader (own trade, no publication membership)
// reaches the trader layer, and an analyst reaches their own layer,
// while every refusal stays the same neutral answer. Admin is never
// probed: an admin already passes the follower layer.
const AUTO_LAYERS: RecordLayer[] = ["follower", "trader", "analyst"];

export default function Record() {
  const params = useParams<{ ref: string }>();
  const ref = params.ref ?? "";
  const search = useSearch();
  const requested = new URLSearchParams(search).get("layer");
  const explicitLayer = RECORD_LAYERS.includes(requested as RecordLayer)
    ? requested as RecordLayer : null;
  const [layer, setLayer] = useState<RecordLayer>(explicitLayer ?? "follower");
  const [explicit, setExplicit] = useState(explicitLayer !== null);
  const [invalidDismissed, setInvalidDismissed] = useState(false);
  const invalidLayer = requested !== null && explicitLayer === null && !invalidDismissed;
  const [autoIndex, setAutoIndex] = useState(0);
  // The record read is a protected procedure: firing it before the
  // Telegram launch exchange proves the session earns a 401 and leaves
  // the header alone on screen. Wait for the verified gate (as every
  // workspace route does); enabling then fetches automatically.
  const launch = useTelegramLaunchGate();
  const verified = launch.state === "verified";
  const query = trpc.capitalguard.recommendationRecord.useQuery(
    { ref, layer }, { retry: false, refetchOnWindowFocus: true,
      enabled: verified && !invalidLayer });
  const nextAutoLayer = !explicit && query.isError
    && query.error.data?.code === "NOT_FOUND"
    && layer === AUTO_LAYERS[autoIndex]
    ? AUTO_LAYERS[autoIndex + 1] : undefined;
  useEffect(() => {
    if (!nextAutoLayer) return;
    setAutoIndex(index => index + 1);
    setLayer(nextAutoLayer);
  }, [nextAutoLayer]);
  const chooseLayer = (next: RecordLayer) => { setExplicit(true); setLayer(next); };
  const openDefaultRecord = () => {
    setInvalidDismissed(true);
    setExplicit(false); setAutoIndex(0); setLayer("follower");
  };
  const read = query.data;
  const record = read?.record;
  // Layer check in the UI as well as in the read response: only layers
  // Core listed as available for this caller are offered, and the body
  // renders only when the returned layer is the requested one.
  const layerMatches = read?.layer === layer
    && read.layers_available.some(item => item.id === layer);

  return <main dir="rtl" className="mx-auto min-h-screen w-full max-w-3xl px-4 py-6">
    <p className={muted}><Link href="/portfolio" className="text-cyan-200 underline underline-offset-2">مراكزي</Link></p>
    <h1 className="mt-2 text-2xl font-semibold">سجل التوصية</h1>
    <p className={`mt-1 ${muted}`}>{ADEN_TIME_LABEL_AR}</p>

    {!verified ? <section className={`${card} mt-4`} role={launch.state === "failed" || launch.state === "missing" ? "alert" : "status"}>
        <p className="text-sm">{launch.state === "checking"
          ? "جارٍ التحقق من جلسة Telegram قبل قراءة السجل…"
          : "افتح سجل التوصية من حسابك الموثق في تيليجرام: أعد فتح التطبيق من زر CapitalGuard داخل محادثتك الخاصة مع البوت، ثم افتح رابط السجل."}</p>
        {launch.state === "missing" && launch.recheck
          ? <div className="mt-3"><Button type="button" variant="outline" onClick={launch.recheck}>تحقق من الإطلاق مجدداً</Button></div>
          : null}
      </section>
    : !invalidLayer && (query.isLoading || nextAutoLayer) ? <p role="status" className={`mt-4 ${muted}`}>جارٍ قراءة سجل التوصية…</p>
    : invalidLayer || query.isError ? <section className={`${card} mt-4`} role="alert">
        <p className="text-sm">{!invalidLayer && query.error?.data?.code === "SERVICE_UNAVAILABLE" ? "تعذرت قراءة سجل التوصية الآن. أعد المحاولة بعد قليل." : "هذا السجل غير متاح لهذا الحساب أو رابطه غير صحيح. افتحه من حسابك الموثق في تيليجرام، أو من زر «سجل التوصية» في قناته إن كنت عضواً فيها."}</p>
        <div className="mt-3 flex flex-wrap gap-2">
          {invalidLayer || explicit || layer !== "follower" ? <Button type="button" onClick={openDefaultRecord}>افتح سجل التوصية</Button> : null}
          <Button type="button" variant="outline" onClick={() => { void query.refetch(); }}>أعد القراءة</Button>
          <Link href="/" className="inline-flex min-h-11 items-center rounded-md border border-white/15 px-4 text-sm">الصفحة الرئيسية</Link>
        </div>
      </section>
    : read && record && layerMatches ? <>
      <nav aria-label="طبقات السجل" className="mt-4 flex flex-wrap gap-2">
        {read.layers_available.map(item => <Button key={item.id} type="button"
          variant={item.id === layer ? "default" : "outline"} aria-pressed={item.id === layer}
          onClick={() => chooseLayer(item.id)}>{item.label_ar}</Button>)}
      </nav>
      {query.isFetching ? <p role="status" className={`mt-2 ${muted}`}>جارٍ تحديث القراءة؛ المعروض من آخر قراءة ناجحة.</p> : null}

      <section className={`${card} mt-4`} aria-label={read.layer_label_ar}>
        {record.asset ? <>
          <h2 className="flex flex-wrap items-baseline gap-x-2 text-lg font-semibold">
            <bdi dir="ltr">{record.asset}</bdi><span>{record.side}</span>
            {record.market ? <span>{record.market}</span> : null}
            {record.leverage ? <bdi dir="ltr" className="tabular-nums">{record.leverage}</bdi> : null}
          </h2>
          {record.status_label ? <p className="mt-1 text-sm font-medium">{record.status_label}</p> : null}
          <dl className="mt-3 grid grid-cols-2 gap-2 text-sm sm:grid-cols-3">
            {record.entry && !record.entry_plan ? <div><dt className={muted}>Entry</dt><dd><bdi dir="ltr" className={num}>{facePrice(record.entry) ?? record.entry}</bdi></dd></div> : null}
            {record.stop_loss ? <div><dt className={muted}>Stop Loss</dt><dd><bdi dir="ltr" className={num}>{facePrice(record.stop_loss) ?? record.stop_loss}</bdi></dd></div> : null}
            {record.remaining ? <div><dt className={muted}>Remaining</dt><dd><bdi dir="ltr" className={num}>{record.remaining}</bdi></dd></div> : null}
            {record.exit_price ? <div><dt className={muted}>Exit</dt><dd><bdi dir="ltr" className={num}>{facePrice(record.exit_price) ?? record.exit_price}</bdi></dd></div> : null}
          </dl>
          <EntryPlan plan={record.entry_plan} />
          <Targets targets={record.targets} />
          {record.final_target_note_ar ? <p className={`mt-2 ${muted}`}>{record.final_target_note_ar}</p> : null}
          {record.margin_risk ? <p className={`mt-2 ${muted}`}>{record.margin_risk.label}: <bdi dir="ltr" className="tabular-nums">{record.margin_risk.value_pct}</bdi></p> : null}
          <ResultBlock result={record.result} />
          <dl className={`mt-3 space-y-1 ${muted}`}>
            {record.analyst_name ? <div>المحلل: {record.analyst_name}</div> : null}
            {record.channel_title ? <div>القناة: {record.channel_username
              ? <a className="text-cyan-200 underline underline-offset-2" href={`https://t.me/${record.channel_username}`}>{record.channel_title}</a>
              : record.channel_title}</div> : null}
            {record.published_at ? <div>نُشرت: <Time value={record.published_at} /></div> : null}
            {record.activated_at ? <div>تفعّلت: <Time value={record.activated_at} /></div> : null}
            {record.closed_at ? <div>أُغلقت: <Time value={record.closed_at} /></div> : null}
          </dl>
        </> : null}

        {record.notes ? <section aria-label="ملاحظات المحلل" className="mt-4">
          <h3 className="font-semibold">ملاحظات المحلل</h3>
          <p className="mt-2 whitespace-pre-wrap rounded-lg bg-slate-950/45 px-3 py-2 text-sm leading-relaxed">{record.notes}</p>
        </section> : null}

        {record.events?.length ? <section aria-label="أحداث التوصية" className="mt-4">
          <h3 className="font-semibold">الأحداث</h3>
          <ol className="mt-2 space-y-2">
            {record.events.map((event, index) => <li key={index} className="rounded-lg bg-slate-950/45 px-3 py-2">
              <p className="flex flex-wrap gap-x-2 text-sm">
                <span className="font-medium">{event.label_ar}</span>
                {event.price ? <bdi dir="ltr" className={num}>{facePrice(event.price) ?? event.price}</bdi> : null}
                {event.share ? <span className={muted}>الحصة <bdi dir="ltr" className="tabular-nums">{event.share}</bdi></span> : null}
                {event.return_pct ? <bdi dir="ltr" className="tabular-nums text-sm">{event.return_pct}</bdi> : null}
                {event.mode_label_ar ? <span className={muted}>{event.mode_label_ar}</span> : null}
                {event.event_time_basis_ar ? <span className={muted}>
                  {event.event_at ? <>وقت الحدث <Time value={event.event_at} /> ({event.event_time_basis_ar}) · </> : <>{event.event_time_basis_ar} · </>}
                  وقت الحفظ <Time value={event.recorded_at ?? event.at} />
                </span> : <span className={muted}><Time value={event.at} /></span>}
              </p>
              {event.before_after?.length ? <ul className={`mt-1 space-y-0.5 ${muted}`}>
                {event.before_after.map((pair, pairIndex) => <li key={pairIndex}>
                  {pair.field_ar}: قبل <bdi dir="ltr" className="tabular-nums">{formatBeforeAfter(pair.before)}</bdi>
                  {" "}· بعد <bdi dir="ltr" className="tabular-nums">{formatBeforeAfter(pair.after)}</bdi>
                </li>)}
              </ul> : null}
            </li>)}
          </ol>
        </section> : null}

        {record.deleted_channel_notices?.length ? <section aria-label="إشعارات القناة السابقة" className="mt-4">
          <h3 className="font-semibold">إشعارات أحداث سابقة في القناة</h3>
          <p className={`mt-1 ${muted}`}>حذفها الحدث الحي الأحدث من القناة؛ نصوصها محفوظة هنا.</p>
          <ol className="mt-2 space-y-2">
            {record.deleted_channel_notices.map((notice, index) => <li key={index} className="rounded-lg bg-slate-950/45 px-3 py-2 text-sm">
              <p>{notice.text}</p>
              <p className={muted}><Time value={notice.at} /></p>
            </li>)}
          </ol>
        </section> : null}

        {record.channels ? <section aria-label="حالة تسليم القنوات" className="mt-4">
          <h3 className="font-semibold">حالة تسليم قنواتك</h3>
          {record.channels.length ? <ul className="mt-2 space-y-2">
            {record.channels.map((channel, index) => <li key={index} className="rounded-lg bg-slate-950/45 px-3 py-2 text-sm">
              <span className="font-medium">{channel.channel_title}</span> · {channel.delivery_label_ar}
              {channel.sent_at ? <> · <Time value={channel.sent_at} /></> : null}
            </li>)}
          </ul> : <p className={`mt-1 ${muted}`}>لا تسليم قناة مسجّلاً لهذه التوصية بعد. الخطوة: انشرها من رحلة الإنشاء واختر قناة.</p>}
          {record.alarms?.length ? <div className="mt-3">
            <h4 className="text-sm font-semibold">إنذارات التسليم</h4>
            <ul className="mt-1 space-y-1 text-sm">
              {record.alarms.map((alarm, index) => <li key={index}>{alarm.text} <span className={muted}><Time value={alarm.at} /></span></li>)}
            </ul>
          </div> : null}
          {record.correction_tools_ar ? <p className={`mt-3 ${muted}`}>{record.correction_tools_ar}</p> : null}
          {record.management_tools_ar ? <>
            <p className={`mt-2 ${muted}`}>{record.management_tools_ar}</p>
            <a className="mt-2 inline-block rounded-lg border border-white/15 px-3 py-2 text-sm font-medium text-cyan-100"
              href={telegramBotUrl} target="_blank" rel="noreferrer">فتح البوت لأدوات الإدارة</a>
          </> : null}
        </section> : null}

        {record.deliveries ? <section aria-label="سجل التسليم الكامل" className="mt-4">
          <h3 className="font-semibold">سجل التسليم الكامل</h3>
          <ol className="mt-2 space-y-2">
            {record.deliveries.map((delivery, index) => <li key={index} className="rounded-lg bg-slate-950/45 px-3 py-2 text-sm">
              <p>{delivery.operation_label_ar} · {delivery.delivery_label_ar} · المحاولات <bdi dir="ltr" className="tabular-nums">{delivery.attempts}</bdi></p>
              {delivery.text ? <p className={`mt-1 ${muted}`}>{delivery.text}</p> : null}
              <p className={muted}><Time value={delivery.sent_at ?? delivery.created_at} /></p>
            </li>)}
          </ol>
        </section> : null}
      </section>
    </> : <p role="status" className={`mt-4 ${muted}`}>جارٍ قراءة سجل التوصية…</p>}
  </main>;
}
