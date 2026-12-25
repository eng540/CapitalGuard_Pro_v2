import { describe, expect, it } from "vitest";
import { adenTime, faceMarket, facePct, faceSide, faceStatus } from "./face";

// Outputs E one-face dictionary (2k): English financial terms, one % sign,
// Latin digits, Aden record time.
describe("face dictionary", () => {
  it("status face is the 2k set", () => {
    expect(faceStatus("PENDING")).toBe("Pending");
    expect(faceStatus("ACTIVE")).toBe("Active");
    expect(faceStatus("ACTIVE", 75)).toBe("Active · 25% Realized");
    expect(faceStatus("CLOSED")).toBe("Closed");
    expect(faceStatus("CANCELLED")).toBe("Cancelled");
    expect(faceStatus("EXPIRED")).toBe("Expired");
  });
  it("side and market are English only", () => {
    expect(faceSide("SHORT")).toBe("SHORT");
    expect(faceSide("LONG")).toBe("LONG");
    expect(faceMarket("Spot")).toBe("Spot");
    expect(faceMarket("Futures")).toBe("Futures");
  });
  it("unknown values are declared unavailable, never invented", () => {
    expect(faceStatus("WHATEVER")).toBe("غير متاح");
    expect(faceStatus(null)).toBe("غير متاح");
    expect(faceSide("")).toBe("غير متاح");
    expect(faceMarket(undefined)).toBe("غير متاح");
  });
  it("one percent sign with sign and Latin digits", () => {
    expect(facePct(1.25)).toBe("+1.25%");
    expect(facePct(-2)).toBe("-2.00%");
    expect(facePct(null)).toBeNull();
  });
  it("record time converts to Aden (UTC+3) in Latin digits", () => {
    expect(adenTime("2026-12-23T10:00:00Z")).toContain("13:00");
    expect(adenTime("not-a-time")).toBeNull();
  });
});
