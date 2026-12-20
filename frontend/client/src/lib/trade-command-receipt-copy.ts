import type { TradeCommandOutcome } from "@shared/trade-command-outcome";

export function tradeCommandReceiptCopy(outcome: Extract<TradeCommandOutcome, { state: "CONFIRMED" }>): string {
  switch (outcome.action) {
    case "close": return `تم الإغلاق بسعر ${outcome.receipt.close_price}.`;
    case "cancel": return "أُلغي التتبع المعلّق. لا سعر خروج ولا ربح أو خسارة لهذا الإلغاء.";
    case "partial": return `أُغلق ${outcome.receipt.closed_percent}% من الحجم الأصلي بسعر ${outcome.receipt.partial_close_price}. سجّل الإيصال أن المتبقي بعد المحاولة ${outcome.receipt.remaining_open_size_percent}%.`;
    case "breakeven": return `نُقل وقف الخسارة إلى سعر الدخول ${outcome.receipt.stop_loss}.`;
    case "entry": return `عُدّل سعر الدخول إلى ${outcome.receipt.entry}. لم تكن الصفقة مفعّلة عند تسجيل الإيصال.`;
  }
}
