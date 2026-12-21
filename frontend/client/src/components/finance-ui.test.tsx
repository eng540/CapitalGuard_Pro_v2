import React from "react";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { KpiCard, PreviewNotice, StatusPill, qualifiedDisplayRef } from "./finance-ui";

describe("CapitalGuard finance UI", () => {
  it("renders a financial KPI without hiding its numeric context", () => {
    render(<KpiCard label="PnL المحقق" value="1,240 USDT" change="آخر 30 يومًا" icon={<span>icon</span>} />);
    expect(screen.getByText("PnL المحقق")).toBeTruthy();
    expect(screen.getByText("1,240 USDT")).toBeTruthy();
    expect(screen.getByText("آخر 30 يومًا")).toBeTruthy();
  });

  it("shows a readable temporal safety state with an Arabic tooltip, never the raw code", () => {
    render(<StatusPill value="OWNER_REVIEW_REQUIRED" />);
    expect(screen.getByText("بانتظار المراجعة")).toBeTruthy();
    expect(screen.getByTitle("بانتظار المراجعة")).toBeTruthy();
    expect(screen.queryByTitle("OWNER_REVIEW_REQUIRED")).toBeNull();
  });

  it("labels replay completion and unknown states in Arabic only", () => {
    render(<><StatusPill value="REPLAYED" /><StatusPill value="FUTURE_STATE" /></>);
    expect(screen.getByText("اكتملت المحاكاة التاريخية")).toBeTruthy();
    expect(screen.getByTitle("اكتملت المحاكاة التاريخية")).toBeTruthy();
    expect(screen.getByText("حالة غير معرّفة في الواجهة")).toBeTruthy();
    expect(screen.getByTitle("حالة غير معرّفة في الواجهة")).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/Replay|FUTURE_STATE/);
  });

  it("labels every owner-approval preview state in Arabic, never the undefined fallback", () => {
    const states: Array<[string, string]> = [
      ["DRY_RUN", "فحص دون تنفيذ"], ["VALIDATED", "تم التحقق"],
      ["DUPLICATE", "مكررة"], ["REJECTED", "مرفوضة"],
      ["REJECTED_CHANNEL", "رُفضت: قناة غير مطابقة"],
      ["REJECTED_ORIGIN", "رُفضت: المنشأ غير قابل للتحقق"],
      ["REJECTED_PLAN_LIMIT", "رُفضت: بلغت حد الخطة"],
      ["REJECTED_TIMESTAMP", "رُفضت: وقت غير صالح"],
      ["INGESTED", "استُوعبت"], ["AWAITING_AI_READ", "بانتظار القراءة"],
    ];
    const { container } = render(<>{states.map(([value]) => <StatusPill key={value} value={value} />)}</>);
    for (const [value, label] of states) {
      expect(within(container).getByText(label)).toBeTruthy();
      expect(within(container).queryByTitle(value)).toBeNull();
    }
    expect(container.textContent).not.toContain("حالة غير معرّفة في الواجهة");
    expect(container.textContent).not.toMatch(/DRY_RUN|VALIDATED|DUPLICATE|REJECTED/);
  });

  it("distinguishes a live Core read model from preview data", () => {
    render(<PreviewNotice isLive />);
    expect(screen.getByText(/قراءة حية من CapitalGuard Core/)).toBeTruthy();
  });
});

describe("qualifiedDisplayRef (one presenter)", () => {
  it("rejects manufactured stored refs", () => {
    for (const value of ["REC-42", "legacy-42", "#42", "BATCH-7", "TR-42", "USR-000001", "42", "", null, undefined]) {
      expect(qualifiedDisplayRef(value)).toBeNull();
    }
  });
  it("keeps allocated and scoped refs", () => {
    expect(qualifiedDisplayRef("REC-0123456789ABCDEF0123456789")).toBe("REC-0123456789ABCDEF0123456789");
    expect(qualifiedDisplayRef("USR-000001/T-000004")).toBe("USR-000001/T-000004");
    expect(qualifiedDisplayRef("AN-000001/R-000013")).toBe("AN-000001/R-000013");
  });
});
