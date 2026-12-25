import { describe, expect, it } from "vitest";
import { normalizeFinancialNumber, normalizeSymbol, declaredRemainderPercent, shareHundredths, shareLiteralIsStorable } from "./financial-input";

describe("financial input normalization", () => {
  it("normalizes Arabic and Eastern Arabic digits", () => {
    expect(normalizeFinancialNumber("١٢٦٨")) .toBe(1268);
    expect(normalizeFinancialNumber("۱۲۶۸")) .toBe(1268);
    expect(normalizeFinancialNumber("۲۵٫۵")).toBe(25.5);
  });

  it("normalizes Arabic punctuation and market suffixes", () => {
    expect(normalizeFinancialNumber("٧٧،٥٠٠")) .toBe(77500);
    expect(normalizeFinancialNumber("77K")) .toBe(77000);
    expect(normalizeFinancialNumber("1.5M")) .toBe(1500000);
  });

  it("checks share precision on the literal before float conversion", () => {
    expect(shareLiteralIsStorable("99.95")).toBe(true);
    expect(shareLiteralIsStorable("50.00")).toBe(true);
    expect(shareLiteralIsStorable("99.999")).toBe(false);
    expect(shareLiteralIsStorable("50.000000000000001")).toBe(false);
    expect(shareLiteralIsStorable("٩٩٫٩٩٩")).toBe(false);
    expect(shareHundredths("٢٥")).toBe(2500);
    expect(shareHundredths("۲۵٫۵")).toBe(2550);
    expect(shareHundredths("0.01")! + shareHundredths("64.04")! + shareHundredths("35.95")!).toBe(10000);
    expect(declaredRemainderPercent(["25"])).toBe(75);
    expect(declaredRemainderPercent(["99.95"])).toBe(0.05);
    expect(declaredRemainderPercent(["25", ""])).toBeNull();
    expect(declaredRemainderPercent(["", ""])).toBeNull();
  });

  it("rejects malformed prices and normalizes symbols", () => {
    expect(Number.isNaN(normalizeFinancialNumber("seventy-seven"))).toBe(true);
    expect(normalizeSymbol(" #btc/usdt ")).toBe("BTCUSDT");
  });
});
