import React from "react";
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { RecommendationLevels } from "./RecommendationLevels";
import { recordedPriceLevelsCopy as copy } from "@shared/arabic-user-copy.generated";

function panel() {
  const details = screen.getByText(copy.heading).closest("details")!;
  details.open = true;
  return details;
}

function markers() {
  return Array.from(panel().querySelectorAll("div[aria-hidden=true] svg > g")).map(node => node.getAttribute("transform"));
}

describe("recorded recommendation price levels", () => {
  afterEach(cleanup);

  it("renders long levels on one linear scale and preserves exact Core target strings", () => {
    render(<RecommendationLevels entry={100} stop={90} targets={[{ price: "115.00000001" }, "130"]} />);
    expect(within(panel()).getByText(copy.disclaimer)).toBeTruthy();
    expect(within(panel()).getByText("115.00000001")).toBeTruthy();
    expect(markers()).toEqual(["translate(79 39)", "translate(10 16)", expect.stringMatching(/^translate\(182\.5\d+ 62\)$/), "translate(286 62)"]);
  });

  it("positions SHORT targets below entry and stop, preserving target order in text", () => {
    render(<RecommendationLevels entry={100} stop={105} targets={[95, { price: "90.2500" }]} />);
    expect(markers().slice(0, 2)).toEqual([expect.stringMatching(/^translate\(192\.4\d+ 39\)$/), "translate(286 16)"]);
    expect(within(panel()).getByText(copy.targetNumber.replace("{n}", "2")).closest("div")?.textContent).toContain("90.2500");
  });

  it("withholds the entire chart for invalid numeric coercions while preserving exact text and target order", () => {
    render(<RecommendationLevels entry={0} stop={Infinity} targets={[false, { price: "0x11" }, { price: "1e-8" }, "1e-8", 2e-8]} />);
    expect(panel().querySelector("div[aria-hidden=true] svg")).toBeNull();
    expect(within(panel()).getAllByText(copy.unavailable)).toHaveLength(4);
    expect(within(panel()).getByText(copy.targetNumber.replace("{n}", "4")).closest("div")?.textContent).toContain("1e-8");
  });

  it.each([
    { entry: undefined, stop: 90, targets: [120] },
    { entry: 100, stop: Infinity, targets: [120] },
    { entry: 100, stop: 90, targets: [120, { price: null }] },
    { entry: 100, stop: 90, targets: undefined },
  ])("withholds a potentially misleading chart when even one level is unavailable: %j", (levels) => {
    render(<RecommendationLevels {...levels} />);
    expect(panel().querySelector("div[aria-hidden=true] svg")).toBeNull();
    expect(within(panel()).getByText(copy.unavailable)).toBeTruthy();
  });

  it("keeps entry and stop in text without charting a recommendation with no targets", () => {
    render(<RecommendationLevels entry={100} stop={90} targets={[]} />);
    expect(panel().querySelector("div[aria-hidden=true] svg")).toBeNull();
    expect(within(panel()).getByText(copy.noTargets)).toBeTruthy();
    expect(within(panel()).getByText("100")).toBeTruthy();
    expect(within(panel()).getByText("90")).toBeTruthy();
  });

  it("keeps all valid identical values in text without inventing a scale", () => {
    render(<RecommendationLevels entry={100} stop={100} targets={[100]} />);
    expect(panel().querySelector("div[aria-hidden=true] svg")).toBeNull();
    expect(within(panel()).getByText(copy.noLevels)).toBeTruthy();
    expect(within(panel()).getAllByText("100")).toHaveLength(3);
  });
});
