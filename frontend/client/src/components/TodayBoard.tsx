import React from "react";
import { Link } from "wouter";
import { ArrowUpLeft, Bell, ClipboardList, Layers3 } from "lucide-react";
import { trpc } from "@/lib/trpc";
import { Button } from "@/components/ui/button";
import { adenTime, faceMarket, facePct, facePrice, faceSide, faceStatus, COSTS_LABEL_AR, telegramBotUrl } from "@/lib/face";
import { isObservedPriceFresh, observedPriceStamp, useObservedPriceFreshnessTick } from "@/lib/position-snapshot";
import { qualifiedDisplayRef } from "@/lib/qualified-display-ref";
import { localizedUserTradeEventLabel } from "@/lib/user-trade-event-copy";
import type { CoreTraderReadModel, CoreTraderRecommendation } from "../../../server/core-adapter";

const card = "min-w-0 rounded-2xl border border-white/10 bg-card/75 p-3 sm:p-4";
const muted = "text-xs leading-relaxed text-slate-300";
const focus = "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-cyan-300";

/** Last-update stamp in user language; Aden time, declared once per surface. */
export function CoreReadStamp({ source, time, refreshing }: { source: string; time: unknown; refreshing?: boolean }) {
  const text = adenTime(time);
  return <p className="flex flex-wrap gap-x-1.5 gap-y-0.5 text-xs leading-relaxed text-slate-300">
    <span>{source}</span><span>· {refreshing ? "آخر قراءة ناجحة" : "آخر تحديث"}:</span>
    {text ? <time dateTime={typeof time === "string" ? time : undefined}><bdi className="inline-block whitespace-nowrap tabular-nums" dir="ltr">{text}</bdi></time>
      : <span>وقت القراءة غير مسجّل</span>}
  </p>;
}

function Note({ children }: { children: React.ReactNode }) {
  return <p className="mt-3 rounded-lg border border-dashed border-white/12 p-2.5 text-xs leading-relaxed text-slate-300">{children}</p>;
}

type Position = CoreTraderReadModel["portfolio"]["positions"][number];
const activeStates = new Set(["ACTIVATED", "PENDING_ACTIVATION", "WATCHLIST", "ACTIVE", "PENDING"]);

function proximity(position: Position | undefined): string | null {
  // Age guard: a proximity claim is only as good as its own price's
  // observed stamp. A fresh account wrapper never rebases an old or
  // unstamped price into a "near stop/target" announcement.
  if (!position || !isObservedPriceFresh(position.live_price_as_of)
      || typeof position.live_price !== "number" || !(position.live_price > 0)) return null;
  const price = position.live_price;
  const distances: Array<{ label: string; pct: number }> = [];
  if (position.stop_loss > 0) distances.push({ label: "Stop Loss", pct: Math.abs(price - position.stop_loss) / price * 100 });
  const nextTarget = (position.targets ?? []).find(target => target && !target.hit && target.price > 0);
  if (nextTarget) distances.push({ label: "TP", pct: Math.abs(nextTarget.price - price) / price * 100 });
  if (!distances.length) return null;
  distances.sort((a, b) => a.pct - b.pct);
  const nearest = distances[0];
  return nearest.pct <= 2 ? `قريب من ${nearest.label} (${nearest.pct.toFixed(2)}%)` : null;
}

function latestEvent(item: CoreTraderRecommendation) {
  const events = Array.isArray(item.timeline) ? item.timeline.filter(e => e && typeof e.event_type === "string" && e.event_type.trim()) : [];
  return events.sort((a, b) => String(b.event_timestamp).localeCompare(String(a.event_timestamp)))[0];
}

export function DecisionBoard({ items, positions, canCreate, readNote }: {
  items: CoreTraderRecommendation[] | undefined; positions: Position[];
  canCreate: boolean; readNote: string | null; priceAsOf?: unknown;
}) {
  useObservedPriceFreshnessTick(positions.map(position => position.live_price_as_of));
  const anyPriceFresh = positions.some(position => isObservedPriceFresh(position.live_price_as_of));
  const anyPriceStale = positions.some(position => !isObservedPriceFresh(position.live_price_as_of));
  const safe = (items ?? []).filter(row => row && typeof row.asset === "string" && row.asset.trim());
  const changed = safe.flatMap(item => {
    const event = latestEvent(item);
    return event ? [{ item, event }] : [];
  }).sort((a, b) => String(b.event.event_timestamp).localeCompare(String(a.event.event_timestamp))).slice(0, 3);
  const near = positions.map(position => ({ position, near: proximity(position) })).filter(row => row.near);
  const nextAction = near.length
    ? { label: "راجع المركز القريب من وقف أو هدف", href: "#tracked" }
    : canCreate
      ? { label: "ابدأ إنشاء توصية", href: "/analyst/workspace" }
      : safe.length
        ? { label: "راجع توصياتك المتتبعة", href: "#tracked" }
        : { label: "تابع توصية من قناتها في تيليجرام", href: "#my-alerts" };
  return <section aria-labelledby="decision-heading" className={`${card} border-cyan-300/25`}>
    <h2 id="decision-heading" className="font-semibold text-cyan-100">قرار اليوم</h2>
    {readNote ? <Note>{readNote}</Note> : <div className="mt-3 grid gap-3 md:grid-cols-3">
      <div>
        <h3 className="text-sm font-semibold">ما تغيّر</h3>
        {changed.length ? <ul className="mt-1 space-y-1 text-sm">
          {changed.map(({ item, event }, index) => <li key={index}>
            <bdi dir="ltr">{item.asset}</bdi> · {localizedUserTradeEventLabel(event.event_type)}
            <span className={`block ${muted}`}><bdi dir="ltr" className="tabular-nums">{adenTime(event.event_timestamp) ?? ""}</bdi></span>
          </li>)}
        </ul> : <p className={`mt-1 ${muted}`}>لا أحداث جديدة في آخر قراءة. تابع توصية وستظهر أحداثها هنا أولاً.</p>}
      </div>
      <div>
        <h3 className="text-sm font-semibold">قرب وقف أو هدف</h3>
        {near.length ? <ul className="mt-1 space-y-1 text-sm">
          {near.map(({ position, near: label }) => <li key={position.id}>
            <bdi dir="ltr">{position.asset}</bdi> · {label}
            <span className={`block ${muted}`}>Price <bdi dir="ltr" className="tabular-nums">{facePrice(position.live_price)}</bdi> · {observedPriceStamp(position.live_price_as_of)}</span>
          </li>)}
        </ul> : <p className={`mt-1 ${muted}`}>{anyPriceFresh
          ? anyPriceStale
            ? "لا مركز قريباً من وقفه أو هدفه التالي في الأسعار الطازجة؛ الصفوف ذات الأسعار البالية لم تُقيَّم."
            : "لا مركز قريباً من وقفه أو هدفه التالي في آخر قراءة سعرية."
          : "آخر قراءة سعرية قديمة أو بلا ختم وقت؛ لا نعلن قرباً من وقف أو هدف حتى تتجدد."}</p>}
      </div>
      <div>
        <h3 className="text-sm font-semibold">الفعل التالي</h3>
        <Button asChild className="mt-2 min-h-11"><a href={nextAction.href}>{nextAction.label}</a></Button>
      </div>
    </div>}
  </section>;
}

export function TodayTracked({ items, positions, asOf, refreshing, readNote }: {
  items: CoreTraderRecommendation[] | undefined; positions: Position[];
  asOf: unknown; refreshing: boolean; readNote: string | null; priceAsOf?: unknown;
}) {
  useObservedPriceFreshnessTick(positions.map(position => position.live_price_as_of));
  const safe = (items ?? []).filter(row => row && typeof row.asset === "string" && row.asset.trim());
  const attention = safe.filter(item => activeStates.has(item.status)).slice(0, 6);
  const positionByRef = new Map<string, Position>();
  for (const position of positions) {
    if (position.public_ref) positionByRef.set(position.public_ref, position);
  }
  return <section id="tracked" className={`${card} scroll-mt-6`} aria-labelledby="today-attention-heading">
    <h2 id="today-attention-heading" className="flex items-center gap-2 font-semibold text-cyan-100"><Layers3 className="size-4" aria-hidden="true"/>توصياتك المتتبعة</h2>
    <div className="mt-1"><CoreReadStamp source="سجل التوصيات الشخصية" time={asOf} refreshing={refreshing}/></div>
    {readNote ? <Note>{readNote}</Note> : attention.length ? <ul className="mt-3 grid gap-2 md:grid-cols-2">
      {attention.map(item => {
        const position = item.public_ref ? positionByRef.get(item.public_ref) : undefined;
        const event = latestEvent(item);
        const remaining = typeof item.open_size_percent === "number" ? item.open_size_percent : null;
        const result = item.recorded_result?.closed?.value ?? item.recorded_result?.partial_exit?.value ?? null;
        const near = proximity(position);
        const ref = qualifiedDisplayRef(item.public_ref) ? item.public_ref : null;
        const body = <>
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <span className="font-semibold"><bdi dir="ltr">{item.asset}</bdi> · {faceSide(item.side)} · {faceMarket(item.market)}</span>
            <span className="text-sm font-medium">{faceStatus(item.status, remaining)}</span>
          </div>
          <dl className="mt-2 grid grid-cols-2 gap-x-3 gap-y-1 text-sm">
            {position?.live_price && isObservedPriceFresh(position.live_price_as_of) ? <div><dt className={muted}>Price</dt><dd><bdi dir="ltr" className="tabular-nums font-semibold">{facePrice(position.live_price)}</bdi><span className={`block ${muted}`}>{observedPriceStamp(position.live_price_as_of)}</span></dd></div> : null}
            {result !== null && result !== undefined ? <div><dt className={muted}>Result</dt><dd><bdi dir="ltr" className="tabular-nums font-semibold">{facePct(result)}</bdi></dd></div> : null}
            {remaining !== null ? <div><dt className={muted}>Remaining</dt><dd><bdi dir="ltr" className="tabular-nums font-semibold">{remaining}%</bdi></dd></div> : null}
            <div><dt className={muted}>Entry</dt><dd><bdi dir="ltr" className="tabular-nums">{facePrice(item.entry)}</bdi></dd></div>
            <div><dt className={muted}>Stop Loss</dt><dd><bdi dir="ltr" className="tabular-nums">{facePrice(item.stop_loss)}</bdi></dd></div>
          </dl>
          {event ? <p className={`mt-1 ${muted}`}>ما تغيّر: {localizedUserTradeEventLabel(event.event_type)} · <bdi dir="ltr" className="tabular-nums">{adenTime(event.event_timestamp) ?? ""}</bdi></p> : null}
          {near ? <p className="mt-1 text-xs font-medium text-amber-200">{near}</p> : null}
          {result !== null && result !== undefined ? <p className={`mt-1 ${muted}`}>{COSTS_LABEL_AR}</p> : null}
          {ref ? <span className="mt-1 inline-flex min-h-11 items-center gap-1 text-sm text-cyan-200">سجل التوصية والتفاصيل <ArrowUpLeft className="size-4" aria-hidden="true"/></span> : null}
        </>;
        return <li key={ref ?? `row-${item.id}`}>{ref
          ? <Link href={`/record/${encodeURIComponent(ref)}?layer=trader`} className={`block min-w-0 rounded-xl border border-white/12 bg-slate-950/45 px-3 py-2.5 hover:border-cyan-300/40 ${focus}`}>{body}</Link>
          : <div className="block min-w-0 rounded-xl border border-white/12 bg-slate-950/45 px-3 py-2.5">{body}</div>}</li>;
      })}
    </ul> : <Note>لا توصيات متتبعة نشطة بعد. افتح بطاقة توصية في قناتها واضغط «متابعة التوصية» لتصلك أحداثها وتظهر هنا.</Note>}
  </section>;
}

/** The analyst's first face: drafts/reviews and individual publications. */
export function AnalystFace() {
  const query = trpc.capitalguard.analystWorkspace.useQuery(undefined, { retry: false, refetchOnWindowFocus: true });
  const read = query.data;
  return <section className={card} aria-labelledby="analyst-face-heading">
    <h2 id="analyst-face-heading" className="flex items-center gap-2 font-semibold text-cyan-100">
      <ClipboardList className="size-4" aria-hidden="true"/>مسوداتي ومنشوراتي</h2>
    {read ? <p className={`mt-1 ${muted}`}>آخر تحديث: <bdi dir="ltr" className="tabular-nums">{adenTime(read.as_of)}</bdi></p> : null}
    {query.isLoading ? <p role="status" className={`mt-2 ${muted}`}>جارٍ قراءة مسوداتك ومنشوراتك…</p>
    : query.isError ? <div className="mt-2 flex flex-wrap items-center gap-2">
        <p role="status" className={muted}>{query.error.message}</p>
        <Button type="button" variant="outline" onClick={() => { void query.refetch(); }}>أعد القراءة</Button>
      </div>
    : read ? <>
      {query.isFetching ? <p role="status" className={`mt-1 ${muted}`}>جارٍ التحديث؛ المعروض من آخر قراءة ناجحة.</p> : null}
      <h3 className="mt-3 text-sm font-semibold">مسودات بانتظار مراجعتك</h3>
      {read.drafts.length ? <ul className="mt-2 grid gap-2 md:grid-cols-2">
        {read.drafts.map(draft => <li key={draft.draft_id} className="rounded-xl bg-slate-950/45 px-3 py-2.5">
          <p className="font-medium">{draft.asset ? <bdi dir="ltr">{draft.asset}</bdi> : "مسودة توصية"}{draft.side ? <> · {draft.side}</> : null}{draft.market ? <> · {draft.market}</> : null}</p>
          <p className={muted}>{draft.state_label_ar}</p>
          <p className="mt-1 text-sm">
            {draft.entry ? <>Entry <bdi dir="ltr" className="tabular-nums">{facePrice(draft.entry) ?? draft.entry}</bdi> · </> : null}
            {draft.stop_loss ? <>Stop Loss <bdi dir="ltr" className="tabular-nums">{facePrice(draft.stop_loss) ?? draft.stop_loss}</bdi></> : null}
          </p>
          <p className={muted}><bdi dir="ltr" className="tabular-nums">{adenTime(draft.created_at) ?? ""}</bdi></p>
          <a href={telegramBotUrl} className="inline-flex min-h-11 items-center text-sm text-cyan-200 underline underline-offset-2">استئناف مراجعة المسودة في البوت</a>
          <p className={muted}>في محادثتك الخاصة مع البوت أرسل <bdi dir="ltr">/tvdrafts</bdi> واضغط زر مراجعة هذه المسودة؛ لا تُنشر إلا بعد معاينتك واعتمادك هناك.</p>
        </li>)}
      </ul> : <p className={`mt-1 ${muted}`}>لا مسودات بانتظار مراجعتك. مسودة TradingView تظهر هنا ولا تُنشر إلا بعد معاينتك واعتمادك.</p>}
      <h3 className="mt-4 text-sm font-semibold">منشوراتي</h3>
      {read.publications.length ? <ul className="mt-2 grid gap-2 md:grid-cols-2">
        {read.publications.map((pub, index) => <li key={pub.public_ref ?? index} className="rounded-xl bg-slate-950/45 px-3 py-2.5">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <span className="font-semibold"><bdi dir="ltr">{pub.asset}</bdi> · {pub.side} · {pub.market}{pub.leverage ? <> · <bdi dir="ltr" className="tabular-nums">{pub.leverage}</bdi></> : null}</span>
            <span className="text-sm font-medium">{pub.status_label}</span>
          </div>
          <p className="mt-1 text-sm">
            {pub.entry ? <>Entry <bdi dir="ltr" className="tabular-nums">{facePrice(pub.entry) ?? pub.entry}</bdi> · </> : null}
            {pub.stop_loss ? <>Stop Loss <bdi dir="ltr" className="tabular-nums">{facePrice(pub.stop_loss) ?? pub.stop_loss}</bdi> · </> : null}
            {pub.remaining ? <>Remaining <bdi dir="ltr" className="tabular-nums font-semibold">{pub.remaining}</bdi></> : null}
          </p>
          {pub.latest_events.length ? (() => { const event = pub.latest_events[0]; return <p className={muted}>آخر حدث: {event.label_ar} · {event.event_time_basis_ar
            ? <>{event.event_at
                ? <>وقت الحدث <bdi dir="ltr" className="tabular-nums">{adenTime(event.event_at) ?? ""}</bdi> ({event.event_time_basis_ar}) · </>
                : <>{event.event_time_basis_ar} · </>}
              وقت الحفظ <bdi dir="ltr" className="tabular-nums">{adenTime(event.recorded_at ?? event.at) ?? ""}</bdi></>
            : <bdi dir="ltr" className="tabular-nums">{adenTime(event.at) ?? ""}</bdi>}</p>; })() : null}
          {pub.public_ref ? <Link href={`/record/${encodeURIComponent(pub.public_ref)}?layer=analyst`}
            className="inline-flex min-h-11 items-center text-sm text-cyan-200 underline underline-offset-2">سجل التوصية</Link> : null}
        </li>)}
      </ul> : <p className={`mt-1 ${muted}`}>لا منشورات بعد. أنشئ توصيتك الأولى من «إنشاء توصية» وستظهر هنا بحجمها وأحداثها.</p>}
    </> : null}
  </section>;
}

export { Bell };
