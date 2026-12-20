import React, { useEffect, useRef } from "react";
import type { TradeCommandOutcome } from "@shared/trade-command-outcome";
import type { TradeCommandAttempt } from "@/lib/trade-command-attempt";
import { tradeCommandReceiptCopy } from "@/lib/trade-command-receipt-copy";
import { tradeActionLabel } from "./TradeManagement";

export function TradeCommandReceipt({ attempt, result, error, checking, onRecheck }: {
  attempt: TradeCommandAttempt;
  result: TradeCommandOutcome | null;
  error?: boolean;
  checking: boolean;
  onRecheck: () => void;
}) {
  const panel = useRef<HTMLElement>(null);
  const confirmed = result?.state === "CONFIRMED";
  const conflict = result?.state === "CONFLICT";
  const refused = result?.state === "REFUSED";
  useEffect(() => {
    if (!checking) panel.current?.focus({preventScroll: true});
  }, [checking, result?.state]);
  return <section ref={panel} tabIndex={-1} dir="rtl" aria-label="إيصال محاولة إدارة الصفقة" aria-busy={checking}
    className={`mt-3 rounded-lg border p-3 text-sm leading-relaxed [overflow-wrap:anywhere] ${confirmed ? "border-emerald-300/30 bg-emerald-300/10 text-emerald-100" : "border-amber-300/30 bg-amber-300/10 text-amber-100"}`}>
    <h4 className="font-semibold">إيصال محاولة إدارة الصفقة</h4>
    <p>الإجراء المطلوب: {tradeActionLabel(attempt.action)}</p>
    {checking ? <p role="status">جارٍ التحقق من إيصال هذه المحاولة في Core…</p> :
      confirmed ? <div role="status"><p>الحالة: مؤكد من Core</p><p>{tradeCommandReceiptCopy(result)}</p></div> :
      <div role="alert"><p>{conflict ? "الحالة: تعارض في المحاولة" : refused ? "الحالة: مرفوض من Core" : "الحالة: غير مؤكدة"}</p>
        <p>{conflict ? "الإجراء المسجّل في Core لا يطابق الطلب. لم نُعد إرسال الأمر." : refused ?
          "سجّل Core رفض هذه المحاولة دون تطبيق تغيير. حدّث السجل وراجع الشروط قبل تأكيد طلب جديد." : error ?
          "تعذرت قراءة الإيصال من Core. لا نعرف إن كان الأمر نُفّذ." :
          "لا يوجد إيصال مؤكد لهذه المحاولة حتى الآن. عدم وجوده لا يعني أن الأمر لم يُنفّذ."}</p></div>}
    {!confirmed && !refused && <button type="button" disabled={checking} onClick={onRecheck}
      className="mt-2 min-h-10 rounded-lg border border-amber-300/40 px-3 font-medium disabled:opacity-50">تحقق من إيصال المحاولة دون إعادة إرسال الأمر</button>}
  </section>;
}
