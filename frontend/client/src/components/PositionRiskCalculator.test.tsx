import React from "react";
import {cleanup,fireEvent,render,screen,within} from "@testing-library/react";
import {afterEach,expect,it,vi} from "vitest";
import PositionRiskCalculator from "./PositionRiskCalculator";
import {parseRiskInput} from "@/lib/position-risk-input";
import {calculatePositionRisk} from "@shared/position-risk";

afterEach(()=>{cleanup();vi.useRealTimers();});
function open() {
  const summary=screen.getByText("حاسبة حجم الصفقة بالمخاطرة");
  fireEvent.click(summary);
  return within(summary.closest("details")!);
}
const fields=["رأس المال","نسبة المخاطرة (%)","سعر الدخول الافتراضي","سعر وقف الخسارة"];
function set(view:ReturnType<typeof within>, name:string, value:string) {fireEvent.change(view.getByLabelText(name),{target:{value}});}
const riskOutput=()=>screen.queryByRole("region",{name:"نتيجة حساب حجم الصفقة"});

it("accepts Arabic numbers and exposes the unleveraged basis without a market price default",()=>{
  render(<PositionRiskCalculator/>);
  const view=open();
  expect(view.getByLabelText<HTMLInputElement>(fields[2]).value).toBe("");
  expect(view.getByLabelText<HTMLInputElement>(fields[3]).value).toBe("");
  ["١٠٬٠٠٠","١٫٥","٢٠٠","١٩٥"].forEach((value,i)=>set(view,fields[i],value));
  fireEvent.click(view.getByRole("button",{name:"احسب حجم الصفقة"}));
  const output=within(riskOutput()!);
  for(const value of ["150","5","2.5%","30"])expect(output.getByText(value)).toBeTruthy();
  expect(output.getByText(/الكمية = مبلغ المخاطرة/)).toBeTruthy();
  set(view,fields[0],"9999");
  expect(riskOutput()).toBeNull();
});

it("rejects malformed/range, equal stops and each direction without leaving prior results",()=>{
  render(<PositionRiskCalculator/>);
  const view=open();
  const submit=()=>fireEvent.click(view.getByRole("button",{name:"احسب حجم الصفقة"}));
  ["10,00","11","200","200"].forEach((value,i)=>set(view,fields[i],value));
  submit();
  expect(view.getByText("أدخل رأس مال موجباً بصيغة رقمية.")).toBeTruthy();
  expect(view.getByText("أدخل نسبة مخاطرة أكبر من صفر وحتى 10%.")).toBeTruthy();
  set(view,fields[0],"1000");set(view,fields[1],"1");submit();
  expect(view.getByRole("alert").textContent).toContain("الوقف يساوي");
  set(view,fields[3],"205");submit();
  expect(view.getByRole("alert").textContent).toContain("للشراء");
  set(view,"اتجاه الصفقة في الحاسبة","short");submit();
  expect(riskOutput()).toBeTruthy();
  set(view,fields[3],"190");submit();
  expect(riskOutput()).toBeNull();
  expect(view.getByRole("alert").textContent).toContain("للبيع");
});

it("copy remains opt-in and one-way; a newly expired seed cannot be copied",()=>{
  vi.useFakeTimers();vi.setSystemTime(1000);
  const seed={entry:"100",stop:"95",side:"long" as const,source:"من المعاينة الموقّعة.",expiresAt:2000};
  const ui=render(<PositionRiskCalculator seed={seed}/>);
  const view=open();const input=view.getByLabelText<HTMLInputElement>(fields[2]);
  expect(input.value).toBe("");
  vi.setSystemTime(2001);
  fireEvent.click(view.getByRole("button",{name:/انسخ الدخول/}));
  expect(input.value).toBe("");
  expect(view.getByRole("alert").textContent).toContain("انتهت معاينة السوق");
  ui.rerender(<PositionRiskCalculator seed={{...seed,expiresAt:3000}}/>);
  fireEvent.click(view.getByRole("button",{name:/انسخ الدخول/}));
  expect(input.value).toBe("100");
  ui.rerender(<PositionRiskCalculator seed={{...seed,entry:"105",expiresAt:3000}}/>);
  expect(input.value).toBe("100");
  expect(view.getByLabelText<HTMLInputElement>(fields[0]).value).toBe("");
  expect(view.getByLabelText<HTMLInputElement>(fields[1]).value).toBe("");
});

it("rejects ambiguous notation and preserves narrow decimal distances in the shared math",()=>{
  for(const invalid of ["", "0", "1e3", "-1", "12,34", "12 34", "9999999999999999", "1%", "Infinity"])expect(parseRiskInput(invalid)).toBeNull();
  expect(parseRiskInput("۰٫۲۵")).toBe(0.25);
  expect(parseRiskInput("77K",true)).toBe(77000);
  expect(calculatePositionRisk({capital:1000,riskPercent:1,side:"long",entry:1.00000000000001,stop:1})).toMatchObject({ok:true,distance:1e-14});
});
