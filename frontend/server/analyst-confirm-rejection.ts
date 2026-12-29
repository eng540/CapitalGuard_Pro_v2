const messages = {
  UNSUPPORTED_VENUE_SYMBOL: "Core does not list this symbol in the selected market. Nothing was saved.",
  VENUE_SYMBOL_CATALOG_UNAVAILABLE: "Core could not verify the venue catalog. Nothing was saved.",
  MARKET_REVIEW_CHANGED: "The venue quote or reviewed terms no longer qualify. Recheck the terms and request a new preview.",
  MARKET_PREVIEW_ALREADY_USED: "This signed preview was already used. Check the prior outcome before taking any other action.",
  PREVIEW_REQUIRED: "Request a fresh signed preview before confirming the recommendation.",
  VALIDATION_ERROR: "Core declined the confirmed terms. Review the fields and request a new preview.",
  COMMAND_REJECTED: "Core declined to confirm this recommendation. Review the terms and request a new preview.",
  INVALID_TARGETS: "Enter valid targets and request a new preview before confirming.",
  LIMIT_ENTRY_WRONG_SIDE: "The LIMIT entry is on the wrong side of the current price. A LONG waits at or below it, a SHORT at or above it. Request a new preview.",
  STOP_ENTRY_ALREADY_REACHED: "The STOP_MARKET entry is already reached by the current price. Place it ahead of the live price and request a new preview.",
} as const;

type ConfirmReason = keyof typeof messages;

export class CoreAnalystConfirmRejected extends Error {
  private constructor(readonly reason: ConfirmReason, detail?: string) {
    super(detail ?? messages[reason]);
  }

  static fromResponse(raw: unknown): CoreAnalystConfirmRejected | undefined {
    if (!raw || typeof raw !== "object") return;
    const envelope = raw as { ok?: unknown; error?: { code?: unknown; message?: unknown } };
    const code = envelope.error?.code;
    // The price can cross a LIMIT/STOP entry between preview and confirm; Core
    // then refuses with the same named wrong-side texts as at preview. Name the
    // violated rule (fixed codes only, never the upstream text) instead of the
    // generic validation refusal. The LIMIT text embeds the live price, so it
    // matches by fixed prefix, as the Telegram bot does.
    if (envelope.ok === false && code === "VALIDATION_ERROR" && typeof envelope.error?.message === "string") {
      if (envelope.error.message.startsWith("سعر الدخول لأمر LIMIT في الجهة الخاطئة من السعر الحالي")) {
        return new CoreAnalystConfirmRejected("LIMIT_ENTRY_WRONG_SIDE");
      }
      if (envelope.error.message === "سعر الدخول لأمر STOP_MARKET في الجهة الخاطئة من السعر الحالي، وسيُفعَّل فوراً. استخدم MARKET.") {
        return new CoreAnalystConfirmRejected("STOP_ENTRY_ALREADY_REACHED");
      }
    }
    if (envelope.ok === false && typeof code === "string" && Object.hasOwn(messages, code)) {
      const detail = envelope.error?.message;
      const safeSlippage = code === 'MARKET_REVIEW_CHANGED' && typeof detail === 'string' &&
        /^لم تُنشأ توصية: سعر المعاينة [0-9]+(?:\.[0-9]+)?، السعر الحالي [0-9]+(?:\.[0-9]+)?، الانزلاق المسموح [0-9]+(?:\.[0-9]+)?%\. السعر خارج النطاق\. اطلب معاينة جديدة\.$/.test(detail);
      return new CoreAnalystConfirmRejected(code as ConfirmReason, safeSlippage ? detail : undefined);
    }
  }
}
