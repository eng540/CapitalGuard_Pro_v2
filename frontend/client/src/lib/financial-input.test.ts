import { describe, expect, it } from "vitest";
import { normalizeFinancialNumber, normalizeSymbol, shareLiteralIsStorable } from "./financial-input";

describe("financial input normalization", () => {
  it("normalizes Arabic and Eastern Arabic digits", () => {
    expect(normalizeFinancialNumber("١٢٦٨")) .toBe(1268);
    expect(normalizeFinancialNumber("۱۲۶۸")) .toBe(1268);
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
  });

  it("rejects malformed prices and normalizes symbols", () => {
    expect(Number.isNaN(normalizeFinancialNumber("seventy-seven"))).toBe(true);
    expect(normalizeSymbol(" #btc/usdt ")).toBe("BTCUSDT");
  });
});
