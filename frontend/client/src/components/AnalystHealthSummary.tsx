import React from "react";
import { analystDashboardCopy as copy } from "@shared/arabic-user-copy.generated";
import type { CoreAnalystDashboard } from "../../../server/core-adapter";

type Timing = CoreAnalystDashboard["health"]["signal_health"];

export function AnalystHealthSummary({ report }: { report: Timing | undefined }) {
  if (!report) return null;
  const { avg_minutes_to_first_target: minutes, target_observation_count: sample } = report;
  const measured = typeof minutes === "number" && Number.isFinite(minutes) && minutes >= 0
    && typeof sample === "number" && Number.isSafeInteger(sample) && sample > 0;
  return <section aria-labelledby="analyst-health-first-target" className="mt-3 rounded-xl border border-violet-300/15 bg-violet-300/[.045] p-3 sm:p-4" dir="rtl">
    <p className="mt-1 text-xs text-muted-foreground">{copy.scope}</p>
    <dl className="mt-2 rounded-lg bg-white/[.04] p-2.5">
      <dt id="analyst-health-first-target" className="text-sm font-medium">{copy.firstTargetAverage}</dt>
      <dd className="mt-1 space-y-1">
        {measured ? <>
          <bdi className="block text-lg font-semibold text-violet-100">{copy.firstTargetMinutes.replace("{minutes}", String(minutes))}</bdi>
          <span className="block text-sm text-muted-foreground">{copy.firstTargetSample.replace("{n}", String(sample))}</span>
        </> : <p className="text-sm text-muted-foreground">{copy.noFirstTargetSample}</p>}
      </dd>
    </dl>
    <p className="mt-2 text-xs text-muted-foreground">{copy.priceNotCapital}</p>
  </section>;
}
