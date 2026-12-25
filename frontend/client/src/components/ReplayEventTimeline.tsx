import React from "react";
import { replayEventCopy as copy } from "@shared/arabic-user-copy.generated";

export type TimelinePoint = {
  event_type?: unknown;
  event_timestamp?: unknown;
  replay_status?: unknown;
  price?: unknown;
  governing?: unknown;
};

function ownLabel(labels: Readonly<Record<string, string>>, key: string) {
  return Object.hasOwn(labels, key) ? labels[key] : undefined;
}

export function replayEventLabel(value: unknown) {
  const code = typeof value === "string" ? value.trim().toUpperCase() : "";
  const target = /^TP([1-9][0-9]{0,2})(?:_HIT)?$/.exec(code)?.[1];
  if (target)
    return (
      ownLabel(copy.targets, target) ??
      copy.targetNumber.replace("{number}", target)
    );
  return (
    ownLabel(copy.names, ownLabel(copy.aliases, code) ?? code) ??
    copy.unknownEvent
  );
}

export function replayEventProofLabel(value: unknown) {
  const code = typeof value === "string" ? value.trim().toUpperCase() : "";
  return ownLabel(copy.proof, code) ?? copy.unknownProof;
}

function replayEventTime(raw: unknown) {
  if (typeof raw !== "string" || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(raw))
    return null;
  // HistoricalSignalService stores UTC. SQLite-backed lab fixtures omit its offset.
  const withZone = /(?:Z|[+-]\d{2}:\d{2})$/i.test(raw) ? raw : `${raw}Z`;
  const timestamp = new Date(withZone);
  return Number.isFinite(timestamp.getTime()) ? timestamp : null;
}

export function ReplayEventTimeline({ points, defaultOpen = false, recordsNote }: {
  points: TimelinePoint[];
  defaultOpen?: boolean;
  recordsNote?: string;
}) {
  if (!points.length) return null;
  return (
    <details
      dir="rtl"
      open={defaultOpen}
      className="mt-3 rounded-lg border border-violet-300/10 bg-violet-300/[.02] p-3"
    >
      <summary className="cursor-pointer text-sm font-medium text-violet-100">
        {copy.heading}
      </summary>
      <p className="mt-2 text-xs text-muted-foreground">{copy.explanation}</p>
      {recordsNote ? <p className="mt-1 text-xs text-muted-foreground">{recordsNote}</p> : null}
      <ol className="mt-2 space-y-2">
        {points.map((point, index) => {
          const timestamp = replayEventTime(point.event_timestamp);
          const verified = typeof point.replay_status === "string" && point.replay_status.trim().toUpperCase() === "VERIFIED";
          const proof = <div>
            <dt className="inline">{copy.proofLabel}: </dt>
            <dd className="inline">{replayEventProofLabel(point.replay_status)}</dd>
          </div>;
          return (
            <li key={index} className="border-t border-white/6 pt-2 text-xs">
              {!verified ? <dl className="mb-1 font-medium text-amber-100">{proof}</dl> : null}
              <p className="font-medium">{replayEventLabel(point.event_type)}{point.governing === false ? " · حدث أرشيفي من تشغيل سابق، خارج نتيجة التشغيل الحاكم" : ""}</p>
              <dl className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-muted-foreground">
                {verified ? proof : null}
                {timestamp ? (
                  <div>
                    <dt className="inline">{copy.timeLabel}: </dt>
                    <dd className="inline">
                      <time dateTime={timestamp.toISOString()} dir="ltr">
                        {new Date(timestamp.getTime() + 3 * 60 * 60 * 1000).toISOString().slice(0, 19).replace("T", " ")}
                      </time>
                    </dd>
                  </div>
                ) : (
                  <div>{copy.unknownTime}</div>
                )}
                {point.price != null ? (
                  <div>
                    <dt className="inline">{copy.priceLabel}: </dt>
                    <dd className="inline">
                      <bdi>{String(point.price)}</bdi>
                    </dd>
                  </div>
                ) : null}
              </dl>
            </li>
          );
        })}
      </ol>
    </details>
  );
}
