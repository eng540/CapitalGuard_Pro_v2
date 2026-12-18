// @vitest-environment jsdom
import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AnalystCreationLevelInput, AnalystCreationTemplate, draftLevel, exitSharePresets, readCreationTemplate } from "./AnalystCreationInputs";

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

it("does not mutate fields on paste or malformed apply and copies only after an explicit valid action",()=>{
  vi.stubGlobal("React",React);
  const apply=vi.fn();
  render(<AnalystCreationTemplate market="Futures" apply={apply} duplicate={readCreationTemplate(sample,"Futures")}/>);
  fireEvent.click(screen.getByText("لصق قالب التوصية"));
  const field=screen.getByLabelText("قالب من ثلاثة أسطر للسوق المختار");
  fireEvent.change(field,{target:{value:"NOT A TEMPLATE"}});
  fireEvent.click(screen.getByRole("button",{name:"تعبئة الحقول"}));
  expect(screen.getByRole("status").textContent).toContain("لم تتغير الحقول");
  fireEvent.change(field,{target:{value:sample}});
  expect(apply).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button",{name:"تعبئة الحقول"}));
  fireEvent.click(screen.getByRole("button",{name:"تكرار مستويات آخر معاينة"}));
  expect(apply.mock.calls).toEqual([[readCreationTemplate(sample,"Futures")],[readCreationTemplate(sample,"Futures")]]);
});

it("updates the draft level only after pressing apply",()=>{
  vi.stubGlobal("React",React);
  const apply=vi.fn();
  render(<AnalystCreationLevelInput label="نسبة الوقف (%)" reference={100} kind="stop-percent" side="LONG" apply={apply}/>);
  fireEvent.change(screen.getByRole("textbox",{name:"نسبة الوقف (%)"}),{target:{value:"2.5"}});
  expect(apply).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button",{name:"تطبيق نسبة الوقف (%)"}));
  expect(apply).toHaveBeenCalledWith("97.5");
});
