import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { analystDashboardCopy as copy } from "@shared/arabic-user-copy.generated";
import { AnalystHealthSummary } from "./AnalystHealthSummary";

const record = { avg_minutes_to_first_target: 24.9, target_observation_count: 3, reversed_before_entry_count: 2, most_profitable_pairs: [] };
afterEach(cleanup);

describe("analyst outcome timing", () => {
  it("pairs the supplied time with its measured closed-record count", () => {
    render(<AnalystHealthSummary report={record}/>);
    expect(screen.getByRole("region", {name:copy.firstTargetAverage})).toBeTruthy();
    expect(screen.getByText(copy.firstTargetMinutes.replace("{minutes}","24.9"))).toBeTruthy();
    expect(screen.getByText(copy.firstTargetSample.replace("{n}","3"))).toBeTruthy();
    expect(screen.getByText(copy.scope)).toBeTruthy();
    expect(screen.getByText(copy.priceNotCapital)).toBeTruthy();
  });
  it("preserves a measured zero only with a nonempty sample", () => {
    const view = render(<AnalystHealthSummary report={{...record,avg_minutes_to_first_target:0}}/>);
    expect(screen.getByText(copy.firstTargetMinutes.replace("{minutes}","0"))).toBeTruthy();
    view.rerender(<AnalystHealthSummary report={{...record,avg_minutes_to_first_target:0,target_observation_count:0}}/>);
    expect(screen.queryByText(copy.firstTargetMinutes.replace("{minutes}","0"))).toBeNull();
    expect(screen.getByText(copy.noFirstTargetSample)).toBeTruthy();
  });
  it.each([null, NaN, Infinity, -1])("does not report a missing or impossible average (%s)", minutes => {
    render(<AnalystHealthSummary report={{...record,avg_minutes_to_first_target:minutes}}/>);
    expect(screen.getByText(copy.noFirstTargetSample)).toBeTruthy();
    expect(screen.queryByText(copy.firstTargetSample.replace("{n}","3"))).toBeNull();
  });
});
