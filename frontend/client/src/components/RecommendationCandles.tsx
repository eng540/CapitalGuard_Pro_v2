import React from "react";
import { Bar, BarChart, CartesianGrid, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import type { RecommendationChartLevel, RecommendationChartMarket, RecommendationChartPlan } from "@shared/recommendation-chart";

// Keep the renderer replaceable. It receives Core data and only maps it to pixels.
const HOUR = 3_600;
const colors = {entry: "#67e8f9", stop: "#fda4af", target: "#6ee7b7"};
const utc = new Intl.DateTimeFormat("ar", {timeZone: "UTC", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23"});
const utcDay = new Intl.DateTimeFormat("en-GB", {timeZone: "UTC", month: "2-digit", day: "2-digit"});
const axisPrice = new Intl.NumberFormat("en", { maximumSignificantDigits: 5, notation: "compact" });
const price = (value: string | null) => value !== null && Number.isFinite(Number(value)) && Number(value) > 0 ? Number(value) : null;

type Candle = RecommendationChartMarket["candles"]["rows"][number];
type Slot = { time: number; range: [number, number] | null; candle?: Candle };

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
  snapshot: RecommendationChartMarket; plan: RecommendationChartPlan; freshQuotePrice: string | null;
}) {
  const start = Date.parse(snapshot.window_start) / 1000;
  const end = Date.parse(snapshot.window_end) / 1000;
  if (end - start !== snapshot.window_hours * HOUR) return null;
  const byTime = new Map(snapshot.candles.rows.map(row => [row.time, row]));
  const slots: Slot[] = Array.from({length: snapshot.window_hours}, (_, idx) => {
    const time = start + idx * HOUR;
    const candle = byTime.get(time);
    return { time, candle, range: candle ? [Number(candle.low), Number(candle.high)] : null };
  });
  const levels = plan.levels.flatMap((level: RecommendationChartLevel) => {
    const display = price(level.price);
    return display === null ? [] : [{ ...level, display }];
  });
  const quote = price(freshQuotePrice);
  const prices = [...(quote === null ? [] : [quote]), ...slots.flatMap(slot => slot.range ?? []), ...levels.map(level => level.display)];
  if (!prices.length) return null;
  const low = Math.min(...prices), high = Math.max(...prices);
  const padding = Math.max((high - low) * .06, high * .00001);
  // Recharts' x categories are hourly buckets. Only events with a real timestamp and candle are placed.
  const eventSlots = Array.from(new Set(plan.events.flatMap(event => {
    if (!/(?:Z|[+-]\d\d:\d\d)$/.test(event.event_timestamp)) return [];
    const stamp = Date.parse(event.event_timestamp) / 1000;
    const slot = Math.floor(stamp / HOUR) * HOUR;
    return slot >= start && slot < end && byTime.has(slot) ? [slot] : [];
  })));
  return <div className="h-[220px] min-w-0 rounded-xl border border-white/10 bg-slate-950/80 sm:h-64" dir="ltr"
    aria-label="رسم الشموع والمستويات المسجلة">
    <ResponsiveContainer width="100%" height="100%" minWidth={0}>
      <BarChart data={slots} margin={{top: 12, right: 9, bottom: 0, left: 0}} barCategoryGap="12%" accessibilityLayer>
        <CartesianGrid vertical={false} stroke="#273449" strokeDasharray="3 4" />
        <XAxis dataKey="time" tickFormatter={time => utcDay.format(new Date(Number(time) * 1000))} interval={23}
          tick={{fill: "#a7b5c9", fontSize: 10}} tickLine={false} stroke="#475569" height={25} />
        <YAxis type="number" domain={[Math.max(0, low - padding), high + padding]} allowDataOverflow tickCount={5} width={53}
          tickFormatter={number => axisPrice.format(number)} tick={{fill: "#a7b5c9", fontSize: 10}} tickLine={false} stroke="#475569" />
        <Tooltip isAnimationActive={false} content={<Bubble/>} cursor={{fill: "#94a3b8", opacity: .13}} />
        <Bar dataKey="range" shape={<CandleShape/>} isAnimationActive={false} />
        {eventSlots.map(slot => <ReferenceLine key={slot} x={slot} stroke="#a78bfa" strokeWidth={1.5} strokeDasharray="3 3" />)}
        {quote !== null ? <ReferenceLine y={quote} stroke="#fcd34d" strokeDasharray="5 3"/> : null}
        {levels.map(level => <ReferenceLine key={`${level.kind}-${level.number}`} y={level.display} stroke={colors[level.kind]}
          strokeDasharray={level.kind === "entry" ? "4 3" : "2 3"} strokeOpacity={.9} />)}
      </BarChart>
    </ResponsiveContainer>
  </div>;
}
