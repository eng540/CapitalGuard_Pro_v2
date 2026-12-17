import React from "react";
import type { AnalystMarket, AnalystScopedReport } from "../../../server/core-adapter";

export type AnalystDays = 7 | 30 | 90 | 365;
export function AnalystScopePicker({ market, days, onMarket, onDays }: {
  market: AnalystMarket; days: AnalystDays; onMarket(value: AnalystMarket): void; onDays(value: AnalystDays): void;
}) {
  return <div className="mt-4 flex flex-wrap gap-4 text-sm">
    <label>السوق <select className="ms-2 rounded-md border border-white/10 bg-card px-3 py-2" value={market} onChange={e => onMarket(e.target.value as AnalystMarket)}><option value="Futures">عقود آجلة</option><option value="Spot">فوري</option></select></label>
    <label>الفترة <select className="ms-2 rounded-md border border-white/10 bg-card px-3 py-2" value={days} onChange={e => onDays(Number(e.target.value) as AnalystDays)}>{[7, 30, 90, 365].map(day => <option key={day} value={day}>{day} يومًا</option>)}</select></label>
  </div>;
}
const labels: Record<string, string> = {
  SHADOW: "السجلات الظلية", NATIVE_PAPER: "الورقي الأصلي", STRUCTURED_PLAN: "الخطط المركبة",
  UNPUBLISHED_OR_NOT_AUTHORIZED: "غير المنشور أو غير المأذون", WEIGHTED_EXITS: "خروجات موزونة",
  LEGACY_LAST_EXIT: "آخر خروج قديم", EXITS_INCOMPLETE: "خروجات غير مكتملة", NO_RESULT: "لا نتيجة مسجلة",
  INVALID_DERIVATION_INPUT: "أسعار أو اتجاه غير صالح للقياس", INVALID_VALUE: "قيمة غير صالحة", UNPARSABLE_VALUE: "قيمة غير قابلة للقراءة",
  administratively_closed: "إغلاق إداري بلا نتيجة سوق، مستبعد من الفوز والخسارة وR",
  ADMINISTRATIVELY_CLOSED: "إغلاق إداري بلا نتيجة سوق",
  active: "نشطة", pending: "معلقة", cancelled: "ملغاة", expired_before_entry: "انتهت قبل الدخول",
  ACTIVE: "نشطة", PENDING: "معلقة", CANCELLED: "ملغاة", EXPIRED_BEFORE_ENTRY: "انتهت قبل الدخول",
  CLOSE: "مغلقة", CLOSED: "مغلقة", other_unclassified: "غير مصنفة", OTHER_UNCLASSIFIED: "غير مصنفة",
};
export const analystMetricLabel = (value: string | null) => value ? labels[value] ?? "غير مصنف" : "غير متاح";

export function AnalystScopedMetrics({ report, comparison = false }: { report: AnalystScopedReport; comparison?: boolean }) {
  const { scope } = report;
  const rate = report.win_rate_pct;
  const comparisonHasRate = report.denominator > 0 && typeof rate === "number" && Number.isFinite(rate) && rate >= 0 && rate <= 100;
  const scopeDetails = <>
    {scope.days != null ? <p className="text-muted-foreground">تاريخ الإنشاء: <span className="inline-block">من <bdi>{scope.created_from_utc}</bdi></span> <span className="inline-block">حتى <bdi>{scope.created_through_utc}</bdi></span></p> : null}
    <p className="font-semibold">التوصيات المتاحة: {report.received} · حُسبت النتائج من {report.denominator} توصية مغلقة قابلة للقياس</p>
  </>;
  const exclusions = <>
    <p className="text-muted-foreground">خارج النطاق: {scope.outside_scope.map(analystMetricLabel).join("، ")}</p>
    <p className="text-muted-foreground">لم تدخل في حساب النتيجة: {Object.keys(report.denominator_exclusions).length ? Object.entries(report.denominator_exclusions).map(([why, n]) => `${analystMetricLabel(why)}: ${n}`).join(" · ") : "لا استبعادات"}</p>
    {Object.keys(report.basis_mix).length ? <p>طرق حساب النتائج: {Object.entries(report.basis_mix).map(([basis, n]) => `${analystMetricLabel(basis)}: ${n}`).join(" · ")}</p> : null}
  </>;
  return <div className="mt-4 space-y-3 text-sm">
    <p>{scope.market === "Spot" ? "فوري" : "عقود آجلة"} · {scope.days == null ? "مرجع واحد" : `${scope.days} يومًا`} · {scope.audience === "OWN_AUTHORIZED" ? "سجل المحلل الخاص" : "المنشور والمأذون للمشاهد فقط"}</p>
    {comparison ? <>
      <div role="group" aria-label="نسبة الفوز وحجم العينة" className="space-y-1 rounded-lg bg-white/[.045] p-3">
        {comparisonHasRate ? <>
          <p>نسبة الفوز <bdi className="text-xl font-semibold text-cyan-200">{rate}%</bdi></p>
          <p>رابحة <bdi>{report.wins}</bdi> من <bdi>{report.denominator}</bdi> توصيات مغلقة ذات نتيجة مقاسة.</p>
          <meter dir="ltr" min={0} max={100} value={rate} aria-label="نسبة الفوز" aria-valuetext={`${rate}%`} className="block h-3 w-full" />
          <p className="text-muted-foreground">خاسرة {report.losses} · متعادلة {report.breakeven}</p>
        </> : <p>نسبة الفوز غير متاحة: لا نتيجة مقاسة معروضة في هذا النطاق.</p>}
      </div>
      <p>{scope.method === "summary_c_v1" ? "طريقة الحساب: تغيّر السعر على التوصيات المغلقة القابلة للقياس (الإصدار الأول)." : "طريقة الحساب غير معروفة."} هذه النتيجة ليست ربحًا أو خسارة لرأس المال.</p>
      <details className="space-y-2 rounded-lg border border-white/10 p-2">
        <summary className="cursor-pointer font-medium">ما الذي دخل الحساب؟</summary>
        {scopeDetails}
        {exclusions}
      </details>
    </> : <>
      {scopeDetails}
      {rate == null ? <p>نسبة الفوز غير متاحة: لا نتيجة مقاسة في هذا النطاق.</p> : <p>نسبة الفوز <bdi>{rate}%</bdi> · رابحة {report.wins} من {report.denominator} · خاسرة {report.losses} · متعادلة {report.breakeven}</p>}
      <p>{scope.method === "summary_c_v1" ? "طريقة الحساب: تغيّر السعر على التوصيات المغلقة القابلة للقياس (الإصدار الأول)." : "طريقة الحساب غير معروفة."} هذه النتيجة ليست ربحًا أو خسارة لرأس المال.</p>
      {exclusions}
    </>}
  </div>;
}
