const messages = {
  UNSUPPORTED_VENUE_SYMBOL: "Core does not list this symbol in the selected market. Nothing was saved.",
  VENUE_SYMBOL_CATALOG_UNAVAILABLE: "Core could not verify the venue catalog. Nothing was saved.",
  INVALID_TARGETS: "Enter at least one valid target before previewing.",
  VALIDATION_ERROR: "Core rejected the preview terms. Review the fields and request a new preview.",
  MARKET_PREVIEW_OUTSIDE_BAND: "The venue price is outside the approved entry band. Review the band and preview again.",
  MARKET_PREVIEW_QUOTE_STALE: "A fresh venue price is not available. Preview again after the quote refreshes.",
  MARKET_PREVIEW_INVALID_BAND: "Set a valid entry band strictly between the stop and first target before previewing.",
  LIMIT_ENTRY_WRONG_SIDE: "The LIMIT entry is on the wrong side of the current price. A LONG waits at or below it, a SHORT at or above it.",
  STOP_ENTRY_ALREADY_REACHED: "The STOP_MARKET entry is already reached by the current price. Place it ahead of the live price.",
} as const;

export class CoreAnalystPreviewRejected extends Error {
  constructor(readonly reason: keyof typeof messages) {
    super(messages[reason]);
  }
}
