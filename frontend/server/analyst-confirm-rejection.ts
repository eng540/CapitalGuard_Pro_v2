const messages = {
  UNSUPPORTED_VENUE_SYMBOL: "Core does not list this symbol in the selected market. Nothing was saved.",
  VENUE_SYMBOL_CATALOG_UNAVAILABLE: "Core could not verify the venue catalog. Nothing was saved.",
  MARKET_REVIEW_CHANGED: "The venue quote or reviewed terms no longer qualify. Recheck the terms and request a new preview.",
  MARKET_PREVIEW_ALREADY_USED: "This signed preview was already used. Check the prior outcome before taking any other action.",
  PREVIEW_REQUIRED: "Request a fresh signed preview before confirming the recommendation.",
  VALIDATION_ERROR: "Core declined the confirmed terms. Review the fields and request a new preview.",
  COMMAND_REJECTED: "Core declined to confirm this recommendation. Review the terms and request a new preview.",
  INVALID_TARGETS: "Enter valid targets and request a new preview before confirming.",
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
    if (envelope.ok === false && typeof code === "string" && Object.hasOwn(messages, code)) {
      const detail = envelope.error?.message;
      const safeSlippage = code === 'MARKET_REVIEW_CHANGED' && typeof detail === 'string' &&
        /^لم تُنشأ توصية: سعر المعاينة [0-9]+(?:\.[0-9]+)?، السعر الحالي [0-9]+(?:\.[0-9]+)?، الانزلاق المسموح [0-9]+(?:\.[0-9]+)?%\. السعر خارج النطاق\. اطلب معاينة جديدة\.$/.test(detail);
      return new CoreAnalystConfirmRejected(code as ConfirmReason, safeSlippage ? detail : undefined);
    }
  }
}
