import React from "react";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it } from "vitest";
import { replayEventCopy as copy } from "@shared/arabic-user-copy.generated";
import { ReplayEventTimeline, replayEventLabel } from "./ReplayEventTimeline";

afterEach(cleanup);

it("shows actual historical event names, discrete confidence states and labeled figures", async () => {
  const { container } = render(
    <ReplayEventTimeline
      points={[
        {
          event_type: "ACTIVATED",
          replay_status: "VERIFIED",
          event_timestamp: "2026-12-14T12:34:56+03:00",
          price: "100.50000000",
        },
        {
          event_type: "TP2_HIT",
          replay_status: "INFERRED",
          event_timestamp: "2026-12-14T09:36:50",
          price: "108.75",
        },
        { event_type: "AMBIGUOUS", replay_status: "AMBIGUOUS" },
        {
          event_type: "SL",
          replay_status: "UNVERIFIED",
          event_timestamp: "invalid",
        },
        {
          event_type: "UNKNOWN_INTERNAL",
          replay_status: "UNKNOWN_PROOF",
          event_timestamp: "2026-12-14",
        },
      ]}
    />
  );
  await userEvent.setup().click(screen.getByText(copy.heading));
  expect(screen.getByText(copy.explanation)).toBeTruthy();
  const rows = within(screen.getByRole("list")).getAllByRole("listitem");
  expect(within(rows[0]).getByText(copy.proof.VERIFIED)).toBeTruthy();
  expect(within(rows[0]).getByText(copy.priceLabel + ":")).toBeTruthy();
  expect(within(rows[0]).getByText("100.50000000")).toBeTruthy();
  expect(rows[0].querySelector("time")?.dateTime).toBe(
    "2026-12-14T09:34:56.000Z"
  );
  expect(within(rows[1]).getByText(copy.targets["2"])).toBeTruthy();
  expect(within(rows[1]).getByText(copy.proof.INFERRED)).toBeTruthy();
  expect(rows[1].querySelector("time")?.dateTime).toBe(
    "2026-12-14T09:36:50.000Z"
  );
  expect(within(rows[2]).getByText(copy.proof.AMBIGUOUS)).toBeTruthy();
  expect(within(rows[3]).getByText(copy.proof.UNVERIFIED)).toBeTruthy();
  expect(within(rows[3]).getByText(copy.unknownTime)).toBeTruthy();
  expect(within(rows[4]).getByText(copy.unknownEvent)).toBeTruthy();
  expect(within(rows[4]).getByText(copy.unknownProof)).toBeTruthy();
  expect(within(rows[4]).getByText(copy.unknownTime)).toBeTruthy();
  expect(container.textContent).not.toMatch(
    /UNKNOWN_INTERNAL|UNKNOWN_PROOF|Replay|TP2/
  );
});

it("matches historical aliases without treating missing events as verified", () => {
  expect(replayEventLabel("ENTRY_HIT")).toBe(copy.names.ACTIVATED);
  expect(replayEventLabel("SL_HIT")).toBe(copy.names.SL);
  expect(replayEventLabel("TP4")).toBe(
    copy.targetNumber.replace("{number}", "4")
  );
  expect(replayEventLabel(null)).toBe(copy.unknownEvent);
  const { container } = render(<ReplayEventTimeline points={[]} />);
  expect(container.children.length).toBe(0);
});

it("renders event time in Aden with date rollover, not UTC", async () => {
  render(<ReplayEventTimeline points={[
    { event_type: "ACTIVATED", replay_status: "VERIFIED", event_timestamp: "2026-12-14T12:43:00Z" },
    { event_type: "TP1", replay_status: "VERIFIED", event_timestamp: "2026-12-14T22:30:00Z", governing: false },
  ]} />);
  await userEvent.setup().click(screen.getByText(copy.heading));
  expect(screen.getByText("2026-12-14 15:43:00")).toBeTruthy();
  expect(screen.getByText("2026-12-15 01:30:00")).toBeTruthy();
  expect(screen.getByText(/حدث أرشيفي من تشغيل سابق/)).toBeTruthy();
});
