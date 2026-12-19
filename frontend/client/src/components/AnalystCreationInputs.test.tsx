// @vitest-environment jsdom
import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AnalystCreationTemplate, cleanPercentText, draftLevel, exitSharePresets, freezePendingRelativeLevel, freezeRelativeLevel, moveRelativeLevel, parsePercentAmount, rebasePercentTarget, rebaseRelativeLevel, snapshotEnteredAmounts, readCreationTemplate } from "./AnalystCreationInputs";

afterEach(() => {cleanup();vi.unstubAllGlobals();});
const sample = "ETHUSDT SHORT STOP_MARKET 100\nSTOP 104\nTARGETS 96:50,92:30,88:20";

it("reads only the explicit fill-in template and retains exact target shares", () => {
  expect(readCreationTemplate(sample,"Futures")).toEqual({asset:"ETHUSDT",side:"SHORT",orderType:"STOP_MARKET",entry:"100",stop:"104",targets:[{price:"96",percent:"50"},{price:"92",percent:"30"},{price:"88",percent:"20"}]});
  expect(readCreationTemplate("BTCUSDT LONG MARKET\nSTOP 100\nTARGETS 108:100","Spot")?.entry).toBe("");
  expect(readCreationTemplate(sample,"Spot")).toBeNull();
  expect(readCreationTemplate(sample.replace("88:20","88:21"),"Futures")).toBeNull();
  expect(readCreationTemplate(sample.replace("STOP_MARKET 100","MARKET 100"),"Futures")).toBeNull();
  expect(readCreationTemplate(sample.replace("96:50","96"),"Futures")).toBeNull();
  expect(readCreationTemplate(sample+"\nCHANNEL publish now","Futures")).toBeNull();
  for (const preset of exitSharePresets) expect(preset.reduce<number>((total,share)=>total+Number(share),0)).toBe(100);
});

it("fills side-aware editable prices from percentages or fixed-entry risk without asserting a live metric", () => {
  expect(draftLevel(100,"LONG","2.5","stop-percent")).toBe("97.5");
  expect(draftLevel(100,"SHORT","4","stop-percent")).toBe("104");
  expect(draftLevel(100,"SHORT","12","target-percent")).toBe("88");
  expect(draftLevel(100,"LONG","1.5","target-risk",92)).toBe("112");
  expect(draftLevel(100,"SHORT","2","target-risk",104)).toBe("92");
  expect(draftLevel(100,"SHORT","2","target-risk",96)).toBeNull();
  expect(draftLevel(100,"SHORT","100","target-percent")).toBeNull();
  expect(draftLevel(NaN,"LONG","2","stop-percent")).toBeNull();
});

it("reads percent input as typed: sign, Arabic digits and decimal comma", () => {
  expect(draftLevel(100,"LONG","10%","target-percent")).toBe("110");
  expect(draftLevel(100,"LONG","١٠٪","target-percent")).toBe("110");
  expect(draftLevel(100,"LONG","2,5","target-percent")).toBe("102.5");
  expect(draftLevel(100,"LONG","2،5%","stop-percent")).toBe("97.5");
  expect(parsePercentAmount("2,5")).toBe(2.5);
  expect(cleanPercentText("50٪")).toBe("50");
  expect(draftLevel(100,"LONG","%","target-percent")).toBeNull();
});

it("freezes a percent/R level at entry: snapshots and preview never move or rewrite it", () => {
  const target = freezeRelativeLevel(104, "LONG", "10", "target-percent");
  expect(target).toEqual({raw: "10", price: "114.4", basis: 104, side: "LONG"});
  // A later snapshot at 105 is not an input to the frozen level at all.
  expect(target.price).toBe("114.4");
  expect(target.raw).toBe("10");
  const stop = freezeRelativeLevel(104, "LONG", "5", "stop-percent");
  expect(stop.price).toBe("98.8");
  expect(stop.raw).toBe("5");
  const risk = freezeRelativeLevel(104, "LONG", "2", "target-risk", 98.8);
  expect(risk.price).toBe("114.4");
  expect(risk.raw).toBe("2");
});

it("keeps an invalid pending percent identical instead of recalculating it", () => {
  const zero = freezeRelativeLevel(104, "LONG", "0", "target-percent");
  expect(zero.price).toBe("");
  expect(freezePendingRelativeLevel(zero, 105, "LONG", "target-percent")).toBe(zero);
  const pending = freezeRelativeLevel(NaN, "LONG", "10", "target-percent");
  expect(freezePendingRelativeLevel(pending, 104, "LONG", "target-percent").price).toBe("114.4");
});

it("moves percent levels to the new direction side from the frozen basis", () => {
  const target = freezeRelativeLevel(104, "LONG", "10", "target-percent");
  expect(moveRelativeLevel(target, "SHORT", "target-percent"))
    .toEqual({raw: "10", price: "93.6", basis: 104, side: "SHORT"});
  const stop = freezeRelativeLevel(104, "LONG", "5", "stop-percent");
  expect(moveRelativeLevel(stop, "SHORT", "stop-percent").price).toBe("109.2");
});

it("does not mutate fields on paste or malformed apply and copies only after an explicit valid action",()=>{
  vi.stubGlobal("React",React);
  const apply=vi.fn();
  render(<AnalystCreationTemplate market="Futures" apply={apply} duplicate={readCreationTemplate(sample,"Futures")}/>);
  const field=screen.getByLabelText("قالب من ثلاثة أسطر للسوق المختار");
  expect(field.closest("details")).toBeNull();
  fireEvent.change(field,{target:{value:"NOT A TEMPLATE"}});
  fireEvent.click(screen.getByRole("button",{name:"تعبئة الحقول"}));
  expect(screen.getByRole("status").textContent).toContain("لم تتغير الحقول");
  fireEvent.change(field,{target:{value:sample}});
  expect(apply).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button",{name:"تعبئة الحقول"}));
  fireEvent.click(screen.getByRole("button",{name:"تكرار مستويات آخر معاينة"}));
  expect(apply.mock.calls).toEqual([[readCreationTemplate(sample,"Futures")],[readCreationTemplate(sample,"Futures")]]);
});

it("rebases typed-entry percent levels when the LIMIT entry is edited, keeping R and typed prices", () => {
  const stop = freezeRelativeLevel(100, "LONG", "5", "stop-percent");
  const target = freezeRelativeLevel(100, "LONG", "10", "target-percent");
  expect(stop.price).toBe("95");
  expect(target.price).toBe("110");
  // Entry edited 100 -> 105: percent prices follow the new typed entry.
  expect(rebaseRelativeLevel(stop, 105, "LONG", "stop-percent"))
    .toEqual({raw: "5", price: "99.75", basis: 105, side: "LONG"});
  expect(rebasePercentTarget({price: "", percent: "100", relative: {...target, kind: "percent" as const}}, 105, "LONG").relative?.price)
    .toBe("115.5");
  // R levels and typed prices never move on an entry edit.
  const risk = {price: "", percent: "100", relative: {...freezeRelativeLevel(100, "LONG", "2", "target-risk", 95), kind: "risk" as const}};
  expect(rebasePercentTarget(risk, 105, "LONG")).toBe(risk);
  const typed = {price: "110", percent: "100"};
  expect(rebasePercentTarget(typed, 105, "LONG")).toBe(typed);
  // Same basis is identity, so the rebase effect cannot loop.
  expect(rebaseRelativeLevel(stop, 100, "LONG", "stop-percent")).toBe(stop);
});

it("snapshots entered amounts for the signed preview, independent of later draft edits", () => {
  const stop = freezeRelativeLevel(104, "LONG", "5", "stop-percent");
  const targets = [
    {price: "", percent: "60", relative: {...freezeRelativeLevel(104, "LONG", "10", "target-percent"), kind: "percent" as const}},
    {price: "124.8", percent: "40"},
  ];
  const snapshot = snapshotEnteredAmounts(stop, targets);
  expect(snapshot).toEqual({stopPercent: "5", targets: [{kind: "percent", raw: "10"}, undefined]});
  // Draft edits after the preview request (typing the signed price, or
  // retyping 10.00%) replace draft objects; the snapshot is untouched.
  targets[0] = {price: "114.4", percent: "60"};
  expect(snapshot.targets[0]).toEqual({kind: "percent", raw: "10"});
  expect(snapshotEnteredAmounts(null, [{price: "110", percent: "100"}]))
    .toEqual({stopPercent: null, targets: [undefined]});
});
