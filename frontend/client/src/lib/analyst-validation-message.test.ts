import { describe, expect, it } from "vitest";
import { analystValidationMessage } from "./analyst-validation-message";

describe("analystValidationMessage", () => {
  it("maps raw entry validation without exposing the payload", () => {
    const result = analystValidationMessage('[{"origin":"number","code":"too_small","path":["entry"]}]');
    expect(result.field).toBe("entry");
    expect(result.message).toContain("Limit");
    expect(result.message).not.toContain("origin");
    expect(result.message).not.toContain("path");
  });

  it("maps service failures to a safe retry message", () => {
    const result = analystValidationMessage("CAPITALGUARD_CORE_TIMEOUT");
    expect(result.field).toBe("service");
    expect(result.message).toContain("لم يصل رد مؤكد خلال المهلة");
  });
});


it.each([
  ["MARKET_PREVIEW_OUTSIDE_BAND", "خارج نطاق"],
  ["MARKET_PREVIEW_QUOTE_STALE", "لم يتوفر سعر سوق حديث"],
  ["MARKET_PREVIEW_INVALID_BAND", "داخل الوقف وأقرب هدف"],
])("renders the specific MARKET preview rejection %s", (reason, detail) => {
  const error = analystValidationMessage(reason);
  expect(error.field).toBe("entry");
  expect(error.message).toContain(detail);
});

it("names the wrong-side LIMIT rule in Arabic instead of the generic Core refusal", () => {
  const result = analystValidationMessage("LIMIT_ENTRY_WRONG_SIDE");
  expect(result.field).toBe("entry");
  expect(result.title).toContain("LIMIT");
  expect(result.message).toContain("شراء LONG عند السعر أو دونه");
  expect(result.message).toContain("بيع SHORT عند السعر أو فوقه");
  expect(result.title).not.toContain("رفض Core الشروط");
});

it("names the already-reached STOP_MARKET rule in Arabic", () => {
  const result = analystValidationMessage("STOP_ENTRY_ALREADY_REACHED");
  expect(result.field).toBe("entry");
  expect(result.message).toContain("أمام السعر الحي");
});

it("names the creation timeout instead of a generic check state", () => {
  const result = analystValidationMessage("ANALYST_CREATION_TIMEOUT: لم يصل رد خلال المهلة");
  expect(result.field).toBe("service");
  expect(result.title).toContain("مهلة");
  expect(result.message).toContain("بنفس التأكيد");
});
