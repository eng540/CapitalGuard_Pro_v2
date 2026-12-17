import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { replayCoverageCopy as copy } from "@shared/arabic-user-copy.generated";
import { ReplayCoverageNotice } from "./ReplayCoverageNotice";

afterEach(cleanup);

describe("Arabic coverage wording", () => {
  it("labels a supplied percentage and explains the existing retry without opening any trade", async () => {
    const retry = vi.fn();
    const { rerender } = render(
      <ReplayCoverageNotice
        status="PARTIAL_WINDOW"
        ratio={0.375}
        retry={retry}
        retryPending={false}
      />
    );
    expect(screen.getByRole("heading", { name: copy.heading })).toBeTruthy();
    expect(screen.getByText(copy.consequence)).toBeTruthy();
    expect(screen.getByText(copy.status.PARTIAL_WINDOW)).toBeTruthy();
    expect(screen.getByText(copy.ratioLabel + ":")).toBeTruthy();
    expect(screen.getByText("37.5%")).toBeTruthy();
    expect(screen.getByText(copy.retryExplain)).toBeTruthy();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: copy.retryLabel }));
    expect(retry).toHaveBeenCalledOnce();
    rerender(
      <ReplayCoverageNotice
        status="PARTIAL_WINDOW"
        ratio={0.375}
        retry={retry}
        retryPending
      />
    );
    const disabledRetry = screen.getByRole<HTMLButtonElement>("button", {
      name: copy.retryLabel,
    });
    expect(disabledRetry.disabled).toBe(true);
    await user.click(disabledRetry);
    expect(retry).toHaveBeenCalledOnce();
  });
  it.each([null, NaN, -1, 2, "", "  ", false])(
    "does not invent coverage or offer an unavailable action (%s)",
    ratio => {
      const { container } = render(
        <ReplayCoverageNotice
          status="UNKNOWN_INTERNAL"
          ratio={ratio}
          retryPending={false}
        />
      );
      expect(screen.getByText(copy.unknownStatus)).toBeTruthy();
      expect(screen.getByText(copy.unknownRatio)).toBeTruthy();
      expect(screen.getByText(copy.noRetryExplain)).toBeTruthy();
      expect(screen.queryByRole("button")).toBeNull();
      expect(container.textContent).not.toContain("UNKNOWN_INTERNAL");
    }
  );
});
