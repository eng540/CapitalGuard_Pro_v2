import { describe, expect, it } from "vitest";
import { canonicalDecimalLiteral, canonicalShareLiteral, normalizeFinancialNumber, normalizeSymbol, declaredRemainderPercent, shareHundredths, shareLiteralIsStorable } from "./financial-input";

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

  it("canonicalizes signed plan literals exactly, never through a float", () => {
    expect(canonicalShareLiteral("٤٠٫٢٥")).toBe("40.25");
    expect(canonicalShareLiteral("40.250")).toBe("40.25");
    expect(canonicalDecimalLiteral("99999999999.12345678")).toBe("99999999999.12345678");
    expect(canonicalDecimalLiteral("1,23")).toBeNull();
    expect(canonicalDecimalLiteral("70K")).toBeNull();
    expect(canonicalShareLiteral("40.255")).toBeNull();
  });

  it("rejects malformed prices and normalizes symbols", () => {
    expect(Number.isNaN(normalizeFinancialNumber("seventy-seven"))).toBe(true);
    expect(normalizeSymbol(" #btc/usdt ")).toBe("BTCUSDT");
  });
});
