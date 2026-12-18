import React from "react";
import { recordedPriceLevelsCopy as copy } from "@shared/arabic-user-copy.generated";

type Kind = "entry" | "stop" | "target";
type Price = { value: number; text: string };
type Level = { kind: Kind; index: number; price: Price | null };

function readPrice(raw: unknown): Price | null {
  // Core stores target decimals as strings, with number shorthand on older rows.
  const text = typeof raw === "string" ? raw.trim() : typeof raw === "number" ? String(raw) : "";
  if (!/^\+?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(text)) return null;
  const value = Number(text);
  return Number.isFinite(value) && value > 0 ? { value, text } : null;
}

const lanes = {
  stop: { y: 16, color: "text-rose-300" },
  entry: { y: 39, color: "text-cyan-300" },
  target: { y: 62, color: "text-emerald-300" },
};

function Marker({ kind, x, y }: { kind: Kind; x: number; y: number }) {
  return <g transform={`translate(${x} ${y})`} className={lanes[kind].color} fill="currentColor">
    {kind === "stop" ? <rect x={-4} y={-4} width={8} height={8} rx={1} /> :
      kind === "entry" ? <path d="M 0 -6 L 6 0 L 0 6 L -6 0 Z" /> : <circle r={4} />}
  </g>;
}

type RecordedEvent = { label: string; recordedAt: string };

export function RecommendationLevels({ entry, stop, targets, events }: {
  entry: unknown; stop: unknown; targets: unknown; events: readonly RecordedEvent[];
}) {
  const targetList = Array.isArray(targets) ? targets : null;
  const levels: Level[] = [
    { kind: "entry", index: 0, price: readPrice(entry) },
    { kind: "stop", index: 0, price: readPrice(stop) },
    ...Array.from(targetList ?? [], (target: unknown, index): Level => ({
      kind: "target", index: index + 1,
      price: readPrice(target !== null && typeof target === "object" && "price" in target ? target.price : target),
    })),
  ];
  // A subset would change the scale and could misrepresent the saved recommendation.
  const complete = Boolean(targetList?.length) && levels.every(({ price }) => price !== null);
  let min: Price | null = null;
  let max: Price | null = null;
  const plotted = new Map<string, { kind: Kind; price: Price }>();
  for (const { kind, price } of complete ? levels : []) {
    if (!price) continue;
    plotted.set(`${kind}-${price.value}`, { kind, price });
    if (!min || price.value < min.value) min = price;
    if (!max || price.value > max.value) max = price;
  }
  // Distances are on one linear price scale; time and market prices are not in this read model.
  const domain = min && max && min.value !== max.value ? { min, max } : null;

  return <details className="mt-4 min-w-0 rounded-2xl border border-white/10 bg-slate-900/80 p-3 sm:p-4">
    <summary className="cursor-pointer rounded text-sm font-semibold text-cyan-100 focus-visible:outline-2 focus-visible:outline-cyan-300">{copy.heading}</summary>
    <p className="mt-2 text-xs leading-relaxed text-muted-foreground">{copy.disclaimer}</p>
    {domain ? <div aria-hidden="true" dir="ltr" className="mt-3 rounded-xl border border-white/8 bg-slate-950/80 px-3 py-2">
      <div className="mx-auto max-w-sm">
        <svg viewBox="0 0 296 78" className="block w-full">
          {[10, 79, 148, 217, 286].map(x => <path key={x} d={`M ${x} 5 V 73`} stroke="currentColor" className="text-white/10" />)}
          {(Object.keys(lanes) as Kind[]).map(kind => <path key={kind} d={`M 10 ${lanes[kind].y} H 286`} stroke="currentColor" className="text-white/20" />)}
          {Array.from(plotted).map(([key, { kind, price }]) => {
            const x = 10 + 276 * ((price.value - domain.min.value) / (domain.max.value - domain.min.value));
            return <Marker key={key} kind={kind} x={x} y={lanes[kind].y} />;
          })}
        </svg>
        <div className="flex flex-wrap justify-between gap-x-3 px-[3.4%] font-mono text-[10px] text-muted-foreground tabular-nums">
          <bdi className="break-all">{domain.min.text}</bdi><bdi className="break-all">{domain.max.text}</bdi>
        </div>
      </div>
    </div> : complete ? <p className="mt-3 text-xs text-muted-foreground">{copy.noLevels}</p> : null}
    <dl className="mt-3 space-y-1.5 text-xs">
      {levels.map(({ kind, index, price }) => <div key={`${kind}-${index}`} className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-3 gap-y-1 border-b border-white/7 pb-1.5">
        <dt className="flex items-center gap-1.5 text-slate-200">
          <svg aria-hidden="true" viewBox="0 0 16 16" className="size-4 shrink-0"><Marker kind={kind} x={8} y={8} /></svg>
          {kind === "target" ? copy.targetNumber.replace("{n}", String(index)) : copy[kind]}
        </dt>
        <dd className="min-w-0 text-slate-100">
          {price ? <bdi dir="ltr" className="break-all font-mono tabular-nums">{price.text}</bdi> : <span className="text-muted-foreground">{copy.unavailable}</span>}
        </dd>
      </div>)}
    </dl>
    {!targetList?.length ? <p className="mt-2 text-xs text-muted-foreground">{targetList ? copy.noTargets : copy.unavailable}</p> : null}
    <section className="mt-4 border-t border-white/10 pt-3 text-xs" aria-label={copy.eventsHeading}>
      <h3 className="font-medium text-slate-200">{copy.eventsHeading}</h3>
      <p className="mt-1 leading-relaxed text-muted-foreground">{copy.eventsBasis}</p>
      {events.length ? <ul className="mt-2 space-y-1.5">
        {events.map((event, index) => <li key={index} className="flex flex-wrap justify-between gap-x-2 border-b border-white/7 pb-1.5">
          <span>{event.label}</span><bdi className="text-muted-foreground">{event.recordedAt}</bdi>
        </li>)}
      </ul> : <p className="mt-2 text-muted-foreground">{copy.noEvents}</p>}
    </section>
  </details>;
}
