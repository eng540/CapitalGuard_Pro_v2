import React from "react";
import { RefreshCw } from "lucide-react";
import { replayCoverageCopy as copy } from "@shared/arabic-user-copy.generated";
import { Button } from "@/components/ui/button";

function coverageLabel(status: string | null) {
  const key = status?.toUpperCase() ?? "";
  const labels: Readonly<Record<string, string>> = copy.status;
  return Object.hasOwn(labels, key) ? labels[key] : copy.unknownStatus;
}

export function ReplayCoverageReading({ status, ratio }: { status: string | null; ratio: unknown }) {
  const numericRatio =
    typeof ratio === "number"
      ? ratio
      : typeof ratio === "string" &&
          /^(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$/.test(ratio.trim())
        ? Number(ratio)
        : NaN;
  const percentage =
    Number.isFinite(numericRatio) && numericRatio >= 0 && numericRatio <= 1
      ? `${Math.round(numericRatio * 10000) / 100}%`
      : null;
  return <div className="mt-2 space-y-2">
    <dl className="grid gap-1 text-xs text-muted-foreground">
      <div><dt className="inline">{copy.statusLabel}: </dt><dd className="inline">{coverageLabel(status)}</dd></div>
      <div><dt className="inline">{copy.ratioLabel}: </dt><dd className="inline">{percentage === null ? copy.unknownRatio : <bdi>{percentage}</bdi>}</dd></div>
    </dl>
    {percentage !== null ? <meter dir="ltr" className="block h-2.5 w-full" min={0} max={1} value={numericRatio} aria-label={copy.ratioLabel} aria-valuetext={percentage} /> : null}
  </div>;
}

export function ReplayCoverageNotice({
  status,
  ratio,
  retry,
  retryPending,
}: {
  status: string | null;
  ratio: unknown;
  retry?: () => void;
  retryPending: boolean;
}) {
  return (
    <section
      aria-label={copy.heading}
      className="mt-3 rounded-lg border border-amber-300/20 bg-amber-300/[.05] p-2.5 sm:p-3"
      dir="rtl"
    >
      <h3 className="text-sm font-medium text-amber-100">{copy.heading}</h3>
      <p className="mt-1 text-xs leading-5 text-amber-50/80">
        {copy.consequence}
      </p>
      <ReplayCoverageReading status={status} ratio={ratio} />
      <p className="mt-2 text-xs text-amber-50/80">
        {retry ? copy.retryExplain : copy.noRetryExplain}
      </p>
      {retry ? (
        <Button
          type="button"
          className="mt-2 h-auto min-h-8 max-w-full whitespace-normal text-right"
          size="sm"
          variant="outline"
          disabled={retryPending}
          onClick={retry}
        >
          <RefreshCw
            aria-hidden="true"
            className={`ml-1.5 h-3.5 w-3.5 shrink-0 ${retryPending ? "animate-spin" : ""}`}
          />
          {copy.retryLabel}
        </Button>
      ) : null}
    </section>
  );
}
