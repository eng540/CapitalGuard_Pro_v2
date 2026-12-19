import React from "react";
import { Bar, BarChart, CartesianGrid, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import type { RecommendationChartMarket, RecommendationChartPlan } from "@shared/recommendation-chart";
import { CHART_HOUR, recordedCandleWindow, recordedPrice, recordedShare } from "@/lib/recommendation-chart-values";

// Keep the renderer replaceable. It receives Core data and only maps it to pixels.
const colors = {entry: "#67e8f9", stop: "#fda4af", target: "#6ee7b7"};
const utc = new Intl.DateTimeFormat("ar", {timeZone: "UTC", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23"});
const utcDay = new Intl.DateTimeFormat("en-GB", {timeZone: "UTC", month: "2-digit", day: "2-digit"});
const axisPrice = new Intl.NumberFormat("en", { maximumSignificantDigits: 5, notation: "compact" });
const coordinate = (value: string | null) => {
  const price = recordedPrice(value);
  return price === null ? null : Number(price);
};
type LineLabelProps = { viewBox?: { x?: number; y?: number; width?: number } };
function LineLabel({ viewBox, copy, color }: LineLabelProps & { copy: string; color: string }) {
  if (viewBox?.x === undefined || viewBox.y === undefined || viewBox.width === undefined) return null;
  return <text x={viewBox.x + viewBox.width - 5} y={viewBox.y - 4} fill={color} fontSize={11} fontWeight={600}
    direction="rtl" textAnchor="start" stroke="#091221" strokeWidth={4} paintOrder="stroke" data-plot-label={copy}>{copy}</text>;
}

type Candle = RecommendationChartMarket["candles"]["rows"][number];
type Slot = { time: number | null; range: [number, number] | null; candle?: Candle };

function CandleShape({ x, y, width, height, payload }: { x?: number; y?: number; width?: number; height?: number; payload?: Slot }) {
  const candle = payload?.candle;
  if (!candle || x === undefined || y === undefined || width === undefined || height === undefined) return null;
  const lo = Number(candle.low), hi = Number(candle.high), open = Number(candle.open), close = Number(candle.close);
  const up = close >= open;
  const shade = up ? "#34d399" : "#f87171";
  const draw = (point: number) => hi === lo ? y : y + height * ((hi - point) / (hi - lo));
  const bodyTop = draw(Math.max(open, close)), bodyBottom = draw(Math.min(open, close));
  const mid = x + width / 2;
  const bodyWidth = Math.max(1, Math.min(10, width * 0.8));
  return <g data-chart-candle={candle.time}>
    <line x1={mid} x2={mid} y1={y} y2={y + height} stroke={shade} />
    <rect x={mid - bodyWidth / 2} y={bodyTop} width={bodyWidth} height={Math.max(1, bodyBottom - bodyTop)}
      stroke={shade} fill={up ? shade : "#44232d"} />
  </g>;
}

function Bubble({ active, payload }: { active?: boolean; payload?: readonly { payload?: Slot }[] }) {
  const slot = payload?.[0]?.payload;
  if (!active || !slot?.candle) return null;
  const { candle } = slot;
  return <div dir="rtl" className="rounded-lg border border-slate-700 bg-slate-950 px-2 py-1.5 text-xs text-slate-100">
    <p>{utc.format(new Date(candle.time * 1000))} UTC</p>
    <p>فتح <bdi>{candle.open}</bdi> · أعلى <bdi>{candle.high}</bdi></p>
    <p>أدنى <bdi>{candle.low}</bdi> · إغلاق <bdi>{candle.close}</bdi></p>
  </div>;
}

export default function RecommendationCandles({ snapshot, plan, freshQuotePrice }: {
  snapshot: RecommendationChartMarket | null; plan: RecommendationChartPlan; freshQuotePrice: string | null;
}) {
  const window = recordedCandleWindow(snapshot);
  const slots: Slot[] = window && snapshot ? Array.from({length: snapshot.window_hours}, (_, idx) => {
    const time = window.start + idx * CHART_HOUR;
    const candle = window.slots.get(time);
    return { time, candle, range: candle ? [Number(candle.low), Number(candle.high)] : null };
  }) : [];
  const quote = coordinate(freshQuotePrice);
  const lines = plan.levels.flatMap(level => {
    const display = coordinate(level.price);
    if (display === null) return [];
    const share = recordedShare(level.share_pct);
    const title = level.kind === "entry" ? "الدخول" : level.kind === "stop" ? "الوقف" : `الهدف ${level.number}`;
    return [{ id: `${level.kind}-${level.number}`, display, title, color: colors[level.kind],
      copy: level.kind === "target" && share !== null ? `${title} · \u2066${share}%\u2069` : title,
      dash: level.kind === "entry" ? "4 3" : level.kind === "stop" ? "8 3" : "2 3" }];
  });
  if (quote !== null) lines.unshift({ id: "current", display: quote, title: "السعر الحالي", copy: "السعر الحالي", color: "#fcd34d", dash: "5 3" });
  const prices = [...slots.flatMap(slot => slot.range ?? []), ...lines.map(line => line.display)];
  if (!prices.length) return null;
  // Padding and collision checks are pixel layout only, never a financial value.
  const low = Math.min(...prices), high = Math.max(...prices);
  const padding = Math.max((high - low) * .10, high * .00001);
  const domain: [number, number] = [Math.max(0, low - padding), high + padding];
  const labeled = new Set<string>();
  const placed: number[] = [];
  for (const line of lines) {
    if (placed.every(value => Math.abs(line.display - value) >= (domain[1] - domain[0]) * .085)) {
      labeled.add(line.id);
      placed.push(line.display);
    }
  }
  // Recharts' x categories are hourly buckets. Only events with a real timestamp and candle are placed.
  const eventSlots = window ? Array.from(new Set(plan.events.flatMap(event => {
    if (!/(?:Z|[+-]\d\d:\d\d)$/.test(event.event_timestamp)) return [];
    const stamp = Date.parse(event.event_timestamp) / 1000;
    const slot = Math.floor(stamp / CHART_HOUR) * CHART_HOUR;
    return slot >= window.start && slot < window.end && window.slots.has(slot) ? [slot] : [];
  }))) : [];
  // An invisible category gives Recharts a plot area in levels-only mode. It has
  // no time, price or mark and cannot masquerade as a market candle.
  const data = slots.length ? slots : [{time: null, range: null}];
  return <>
    <div className="h-[234px] min-w-0 rounded-xl border border-white/10 bg-slate-950/80 sm:h-[275px]" dir="ltr"
      role="group" aria-label={slots.length ? "رسم الشموع والمستويات المسجلة" : "رسم المستويات المسجلة دون محور زمني"}>
      <ResponsiveContainer width="100%" height="100%" minWidth={0}>
        <BarChart data={data} margin={{top: 14, right: 8, bottom: 0, left: 0}} barCategoryGap="12%" accessibilityLayer>
          <CartesianGrid vertical={false} stroke="#273449" strokeDasharray="3 4" />
          <XAxis dataKey="time" hide={!slots.length} tickFormatter={time => utcDay.format(new Date(Number(time) * 1000))} interval={23}
            tick={{fill: "#a7b5c9", fontSize: 10}} tickLine={false} stroke="#475569" height={25} />
          <YAxis type="number" domain={domain} allowDataOverflow tickCount={5} width={53}
            tickFormatter={number => axisPrice.format(number)} tick={{fill: "#a7b5c9", fontSize: 10}} tickLine={false} stroke="#475569" />
          {slots.length ? <Tooltip isAnimationActive={false} content={<Bubble/>} cursor={{fill: "#94a3b8", opacity: .13}} /> : null}
          <Bar dataKey="range" shape={<CandleShape/>} isAnimationActive={false} />
          {eventSlots.map(slot => <ReferenceLine key={slot} x={slot} stroke="#a78bfa" strokeWidth={1.5} strokeDasharray="3 3" />)}
          {lines.map(line => <ReferenceLine key={line.id} y={line.display} stroke={line.color} strokeDasharray={line.dash} strokeOpacity={.9}
            label={labeled.has(line.id) ? <LineLabel copy={line.copy} color={line.color}/> : undefined}/>)}
        </BarChart>
      </ResponsiveContainer>
    </div>
    {placed.length < lines.length ? <p className="text-xs text-slate-300">بعض الخطوط متقاربة أو متطابقة. راجع رقم كل مستوى وحصته وسعره في قائمة المستويات.</p> : null}
  </>;
}
